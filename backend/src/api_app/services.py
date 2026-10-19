import hashlib
import json
import os
import sqlite3
import threading
from contextlib import closing
from copy import deepcopy
from json import JSONDecodeError
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from openai import OpenAI

from AI_agent.confidence import assess
from AI_agent.llm_adapter import (
    MockExplanationProvider,
    OpenAIExplanationProvider,
    deterministic_fallback,
    validate_explanation,
)
from audit.chain import verify_chain
from audit.logger import AuditLogger, AuditWriteError
from audit.store import AuditStore, AuditStoreProtocol
from normalisation.csv_to_jsonl import convert_files
from normalisation.fhir_adapter import (
    FhirError,
    check_bundle,
    claim_and_findings,
    claim_to_bundle,
    parse_bundles_text,
)
from normalisation.schema_subset import validate as validate_claim_schema
from rule_engine.engine_core import baseline, reload_generated_rules, validate_transport
from rule_engine.ruleset_hash import ruleset_hash


BACKEND_ROOT = Path(__file__).resolve().parents[2]
DATASET_SPLITS = {
    "development": "Development Suite",
    "validation": "Validation Suite",
    "stress": "Stress Test Suite",
}


class ApiProblem(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


class IngestionStore:
    """SQLite-backed accumulated read model for imported claims."""

    def __init__(self, storage_path: Path | None = None):
        self._lock = threading.Lock()
        self.storage_path = Path(storage_path or BACKEND_ROOT / "outputs" / "ingestion.sqlite3")
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.storage_path)) as connection:
            with connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS ingestion_state "
                    "(id INTEGER PRIMARY KEY CHECK (id = 1), response TEXT NOT NULL)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS ingestion_fingerprints "
                    "(fingerprint TEXT PRIMARY KEY, response TEXT NOT NULL)"
                )

    def _read_response(self, value: str) -> dict[str, Any]:
        return json.loads(value)

    def _write_state(self, connection: sqlite3.Connection, response: dict[str, Any]) -> None:
        connection.execute(
            "INSERT INTO ingestion_state (id, response) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET response = excluded.response",
            (json.dumps(response, ensure_ascii=False),),
        )

    def _load_latest(self, connection: sqlite3.Connection) -> dict[str, Any] | None:
        row = connection.execute("SELECT response FROM ingestion_state WHERE id = 1").fetchone()
        return self._read_response(row[0]) if row else None

    def get_cached(self, fingerprint: str) -> dict[str, Any] | None:
        with self._lock:
            with closing(sqlite3.connect(self.storage_path)) as connection:
                row = connection.execute(
                    "SELECT response FROM ingestion_fingerprints WHERE fingerprint = ?",
                    (fingerprint,),
                ).fetchone()
            return deepcopy(self._read_response(row[0])) if row else None

    def save(self, fingerprint: str, response: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            with closing(sqlite3.connect(self.storage_path)) as connection:
                with connection:
                    cached = connection.execute(
                        "SELECT response FROM ingestion_fingerprints WHERE fingerprint = ?",
                        (fingerprint,),
                    ).fetchone()
                    if cached:
                        return deepcopy(self._read_response(cached[0]))

                    stored = deepcopy(response)
                    stored.pop("_evaluation_ids", None)
                    stored.pop("_ruleset_hash", None)
                    stored["batch_id"] = uuid4().hex
                    latest = self._load_latest(connection)
                    if latest is None:
                        accumulated = stored
                    else:
                        existing_ids = {claim["claim_id"] for claim in latest["claims"]}
                        new_claims = [claim for claim in stored["claims"] if claim["claim_id"] not in existing_ids]
                        latest["claims"].extend(new_claims)
                        latest["evaluations"].update({
                            claim_id: results
                            for claim_id, results in stored["evaluations"].items()
                            if claim_id not in existing_ids
                        })
                        latest["rejected"].extend(stored.get("rejected", []))
                        if "fhir_findings" in stored:
                            latest.setdefault("fhir_findings", []).extend(stored["fhir_findings"])
                        if stored.get("authorization_warning"):
                            latest["authorization_warning"] = stored["authorization_warning"]
                        latest["batch_id"] = stored["batch_id"]
                        accumulated = latest

                    self._write_state(connection, accumulated)
                    connection.execute(
                        "INSERT INTO ingestion_fingerprints (fingerprint, response) VALUES (?, ?)",
                        (fingerprint, json.dumps(stored, ensure_ascii=False)),
                    )
                    return deepcopy(stored)

    def latest(self, limit: int | None = None) -> dict[str, Any]:
        with self._lock:
            with closing(sqlite3.connect(self.storage_path)) as connection:
                latest = self._load_latest(connection)
            if latest is None:
                raise ApiProblem(404, "claims_not_found", "No ingested claims are available")
            result = deepcopy(latest)
        if limit is not None:
            result["claims"] = result["claims"][:limit]
            result["evaluations"] = {
                claim["claim_id"]: result["evaluations"][claim["claim_id"]]
                for claim in result["claims"]
            }
        return result

    def runs(self) -> list[dict[str, Any]]:
        with self._lock:
            with closing(sqlite3.connect(self.storage_path)) as connection:
                rows = connection.execute(
                    "SELECT fingerprint, response FROM ingestion_fingerprints ORDER BY rowid DESC"
                ).fetchall()
        runs = []
        for fingerprint, raw_response in rows:
            response = self._read_response(raw_response)
            source = fingerprint.split(":", 1)[0].upper()
            accepted = len(response.get("claims", []))
            rejected = len(response.get("rejected", []))
            status_counts = {"PASS": 0, "FAIL": 0, "UNABLE_TO_ASSESS": 0, "NOT_APPLICABLE": 0, "NOT_IMPLEMENTED": 0}
            rule_counts: dict[str, dict[str, int]] = {}
            for results in response.get("evaluations", {}).values():
                for result in results:
                    status = result.get("status", "NOT_IMPLEMENTED")
                    status_counts[status] = status_counts.get(status, 0) + 1
                    rule_id = result.get("rule_id", "UNKNOWN")
                    counts = rule_counts.setdefault(rule_id, {"PASS": 0, "FAIL": 0, "UNABLE_TO_ASSESS": 0, "NOT_APPLICABLE": 0, "NOT_IMPLEMENTED": 0})
                    counts[status] = counts.get(status, 0) + 1
            runs.append({
                "run_id": response["batch_id"],
                "source": source,
                "accepted_claims": accepted,
                "rejected_records": rejected,
                "total_records": accepted + rejected,
                "status": "completed",
                "status_counts": status_counts,
                "rule_counts": rule_counts,
            })
        return runs

    def claim(self, claim_id: str) -> dict[str, Any]:
        result = self.latest()
        for claim in result["claims"]:
            if claim.get("claim_id") == claim_id:
                return {
                    "batch_id": result["batch_id"],
                    "claim": claim,
                    "evaluation": result["evaluations"].get(claim_id, []),
                }
        raise ApiProblem(404, "claim_not_found", "Claim not found in accumulated ingested claims")


class DualIngestionStore:
    """Write to PostgreSQL and the legacy store while keeping legacy reads."""

    def __init__(self, legacy_store: Any, postgres_store: Any):
        self.legacy_store = legacy_store
        self.postgres_store = postgres_store

    @staticmethod
    def _comparable(response: dict[str, Any]) -> dict[str, Any]:
        comparable = deepcopy(response)
        comparable.pop("batch_id", None)
        return comparable

    def get_cached(self, fingerprint: str) -> dict[str, Any] | None:
        from db.pg_ingestion_store import IngestionStoreError

        try:
            legacy_response = self.legacy_store.get_cached(fingerprint)
        except (OSError, sqlite3.Error) as error:
            raise IngestionStoreError("Could not read the legacy ingestion cache") from error
        if legacy_response is None:
            return None
        postgres_response = self.postgres_store.get_cached(fingerprint)
        if postgres_response is not None and self._comparable(
            legacy_response
        ) != self._comparable(postgres_response):
            raise IngestionStoreError(
                f"Ingestion response parity check failed for {fingerprint}"
            )
        return legacy_response

    def save(self, fingerprint: str, response: dict[str, Any]) -> dict[str, Any]:
        from db.pg_ingestion_store import IngestionStoreError

        postgres_response = self.postgres_store.save(fingerprint, response)
        try:
            legacy_response = self.legacy_store.save(fingerprint, response)
        except (OSError, sqlite3.Error) as error:
            raise IngestionStoreError(
                "PostgreSQL write succeeded but the legacy cache write failed"
            ) from error
        if self._comparable(legacy_response) != self._comparable(postgres_response):
            raise IngestionStoreError(
                f"Ingestion response parity check failed for {fingerprint}"
            )
        return legacy_response

    def latest(self, limit: int | None = None) -> dict[str, Any]:
        return self.legacy_store.latest(limit)

    def runs(self) -> list[dict[str, Any]]:
        return self.legacy_store.runs()

    def claim(self, claim_id: str) -> dict[str, Any]:
        return self.legacy_store.claim(claim_id)

    def save_explanation(self, **kwargs: Any) -> None:
        self.postgres_store.save_explanation(**kwargs)

    def get_active_ruleset_snapshot(self) -> dict[str, Any]:
        return self.postgres_store.get_active_ruleset_snapshot()

    def get_active_engine_rules(self) -> dict[str, Any]:
        return self.postgres_store.get_active_engine_rules()

    def activate_ruleset(self, snapshot: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.postgres_store.activate_ruleset(snapshot, **kwargs)

    def validate_review(self, decision: dict[str, Any]) -> None:
        self.postgres_store.validate_review(decision)

    def record_review(self, decision: dict[str, Any], audit_idx: int) -> None:
        self.postgres_store.record_review(decision, audit_idx)

    def reconcile_reviews(self) -> dict[str, list[dict[str, Any]]]:
        return self.postgres_store.reconcile_reviews()


class ClaimService:
    def __init__(
        self,
        rules_config: dict[str, Any],
        claim_schema: dict[str, Any],
        audit_logger: AuditLogger,
        ruleset_loader=None,
    ):
        self.rules_config = rules_config
        self.ruleset_hash = ruleset_hash(rules_config)
        self.claim_schema = claim_schema
        self.audit_logger = audit_logger
        self.ruleset_loader = ruleset_loader

    def install_ruleset(self, rules_config: dict[str, Any]) -> None:
        self.rules_config = deepcopy(rules_config)
        self.ruleset_hash = ruleset_hash(self.rules_config)

    def refresh_ruleset(self) -> None:
        if self.ruleset_loader is None:
            return
        loaded = self.ruleset_loader()
        if ruleset_hash(loaded) != self.ruleset_hash:
            self.install_ruleset(loaded)
            reload_generated_rules()

    def validate_claim(self, claim: dict[str, Any]) -> None:
        try:
            validate_claim_schema(claim, self.claim_schema)
            validate_transport(claim)
        except (ValueError, KeyError, TypeError) as error:
            raise ApiProblem(422, "invalid_claim", str(error)) from error

    def evaluate(self, claim: dict[str, Any], *, record_audit: bool = True) -> dict[str, Any]:
        return self.evaluate_many([claim], record_audit=record_audit)[0]

    def evaluate_many(
        self,
        claims: list[dict[str, Any]],
        *,
        record_audit: bool = True,
        run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        self.refresh_ruleset()
        for claim in claims:
            self.validate_claim(claim)

        evaluations = [
            {
                "evaluation_id": uuid4().hex,
                "claim_id": claim["claim_id"],
                "results": baseline(claim, self.rules_config),
            }
            for claim in claims
        ]
        if record_audit:
            events = []
            for evaluation in evaluations:
                for result in evaluation["results"]:
                    result_hash = hashlib.sha256(
                        json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                    ).hexdigest()
                    payload = {
                        "evaluation_id": evaluation["evaluation_id"],
                        "rule_id": result["rule_id"],
                        "rule_version": result["rule_version"],
                        "ruleset_hash": self.ruleset_hash,
                        "result_hash": result_hash,
                        "evidence_paths": [
                            item["path"]
                            for item in result.get("evidence", [])
                            if (
                                isinstance(item, dict)
                                and isinstance(item.get("path"), str)
                                and not {"invoice_number", "patient_id"}.intersection(
                                    item["path"].strip("/").split("/")
                                )
                            )
                        ],
                        "affected_line_ids": result.get("affected_line_ids", []),
                        "status": result["status"],
                        "severity": result["severity"],
                        "requires_human_review": result["requires_human_review"],
                        "confidence": result.get("confidence"),
                        "confidence_kind": result.get("confidence_kind"),
                        "method": result.get("method"),
                    }
                    if run_id is not None:
                        payload["run_id"] = run_id
                    events.append(("rule_execution", evaluation["claim_id"], "system", payload))
            try:
                self.audit_logger.log_batch(events)
            except AuditWriteError as error:
                raise ApiProblem(503, "audit_unavailable", "Could not safely record the evaluation") from error
        return evaluations


class DatasetService:
    def __init__(
        self,
        claims_service: ClaimService,
        backend_root: Path = BACKEND_ROOT,
        claims_loader: Callable[
            [str, int | None], list[dict[str, Any]]
        ] | None = None,
    ):
        self.claims_service = claims_service
        self.backend_root = Path(backend_root)
        self.claims_loader = claims_loader

    def get_dataset(self, split: str, limit: int | None = None) -> dict[str, Any]:
        if split not in DATASET_SPLITS:
            raise ApiProblem(404, "dataset_not_found", "Unknown dataset")
        if limit is not None and not 1 <= limit <= 500:
            raise ApiProblem(422, "invalid_limit", "limit must be between 1 and 500")

        name = DATASET_SPLITS[split]
        if self.claims_loader is None:
            raise ApiProblem(
                503,
                "dataset_store_unavailable",
                "Dataset claims are not available from PostgreSQL",
            )
        claims = self.claims_loader(split, limit)
        if limit is not None:
            claims = claims[:limit]
        evaluations = self.claims_service.evaluate_many(claims, record_audit=False)
        return {
            "dataset": split,
            "name": f"{name} ({len(claims)} Claims)",
            "claims": claims,
            "evaluations": {row["claim_id"]: row["results"] for row in evaluations},
        }

    def get_stored_claim(self, split: str, claim_id: str) -> dict[str, Any]:
        if split not in DATASET_SPLITS:
            raise ApiProblem(404, "dataset_not_found", "Unknown dataset")
        if self.claims_loader is None:
            raise ApiProblem(
                503,
                "dataset_store_unavailable",
                "Dataset claims are not available from PostgreSQL",
            )
        claim = next(
            (
                row
                for row in self.claims_loader(split, None)
                if row.get("claim_id") == claim_id
            ),
            None,
        )
        if claim is None:
            raise ApiProblem(404, "claim_not_found", "Claim not found in stored dataset")
        return claim


def _decode_records(text: str) -> tuple[list[Any], list[dict[str, Any]]]:
    try:
        payload = json.loads(text)
        if isinstance(payload, list):
            return payload, []
        return [payload], []
    except JSONDecodeError:
        records = []
        errors = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except JSONDecodeError:
                errors.append({
                    "index": None,
                    "reason": "PARSE_ERROR",
                    "findings": [{
                        "severity": "error",
                        "code": "PARSE_ERROR",
                        "message": f"Invalid JSON on line {line_number}.",
                        "path": "",
                    }],
                })
        return records, errors


class IngestionService:
    def __init__(
        self,
        claims_service: ClaimService,
        backend_root: Path = BACKEND_ROOT,
        store: IngestionStore | None = None,
        dataset_claims_loader: Callable[
            [str, int | None], list[dict[str, Any]]
        ] | None = None,
    ):
        self.claims_service = claims_service
        self.backend_root = Path(backend_root)
        self.store = store or IngestionStore()
        self.dataset_claims_loader = dataset_claims_loader

    def _cached_or_store(self, fingerprint: str, build_response):
        cached = self.store.get_cached(fingerprint)
        if cached is not None:
            return cached
        response = self.store.save(fingerprint, build_response())
        response.pop("_evaluation_ids", None)
        response.pop("_ruleset_hash", None)
        return response

    def _evaluate_imports(
        self,
        records: list[Any],
        rejected: list[dict[str, Any]] | None = None,
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, list[dict[str, Any]]],
        list[dict[str, Any]],
        dict[str, str],
    ]:
        self.claims_service.refresh_ruleset()
        rejected = list(rejected or [])
        accepted = []
        seen_ids = set()
        for index, claim in enumerate(records):
            if not isinstance(claim, dict):
                rejected.append({"index": index, "reason": "INVALID_RECORD", "findings": []})
                continue
            try:
                self.claims_service.validate_claim(claim)
            except ApiProblem as error:
                rejected.append({
                    "index": index,
                    "reason": "ENVELOPE_INVALID",
                    "findings": [{"severity": "error", "code": error.code, "message": error.message, "path": ""}],
                })
                continue
            if claim["claim_id"] in seen_ids:
                rejected.append({"index": index, "reason": "DUPLICATE_CLAIM_ID", "findings": []})
                continue
            seen_ids.add(claim["claim_id"])
            accepted.append(claim)

        evaluated = self.claims_service.evaluate_many(accepted) if accepted else []
        results = {row["claim_id"]: row["results"] for row in evaluated}
        evaluation_ids = {
            row["claim_id"]: row["evaluation_id"]
            for row in evaluated
        }
        return accepted, results, rejected, evaluation_ids

    def ingest_jsonl(self, text: str) -> dict[str, Any]:
        fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return self._cached_or_store(f"jsonl:{fingerprint}", lambda: self._ingest_jsonl(text))

    def _ingest_jsonl(self, text: str) -> dict[str, Any]:
        records, rejected = _decode_records(text)
        claims, evaluations, rejected, evaluation_ids = self._evaluate_imports(records, rejected)
        return {
            "claims": claims,
            "evaluations": evaluations,
            "rejected": rejected,
            "_evaluation_ids": evaluation_ids,
            "_ruleset_hash": self.claims_service.ruleset_hash,
        }

    def ingest_csv(self, files: dict[str, str]) -> dict[str, Any]:
        fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()
        return self._cached_or_store(f"csv:{fingerprint}", lambda: self._ingest_csv(files))

    def _ingest_csv(self, files: dict[str, str]) -> dict[str, Any]:
        try:
            claims = convert_files(files)
        except (ValueError, KeyError, TypeError) as error:
            raise ApiProblem(422, "invalid_csv_pack", str(error)) from error
        claims, evaluations, rejected, evaluation_ids = self._evaluate_imports(claims)
        return {
            "claims": claims,
            "evaluations": evaluations,
            "rejected": rejected,
            "_evaluation_ids": evaluation_ids,
            "_ruleset_hash": self.claims_service.ruleset_hash,
        }

    def validate_fhir(self, text: str) -> dict[str, Any]:
        bundles, parse_errors = parse_bundles_text(text)
        def safe(bundle):
            try:
                return check_bundle(bundle)
            except Exception:
                return [{"severity": "error", "code": "FHIR_MALFORMED",
                         "message": "Bundle structure could not be processed.", "path": ""}]
        return {"results": [{"index": i, "findings": safe(b)} for i, b in enumerate(bundles)],
                "parse_errors": parse_errors}

    def ingest_fhir(self, text: str, sidecar_split: str | None = None) -> dict[str, Any]:
        fingerprint = hashlib.sha256(f"{sidecar_split or ''}:{text}".encode("utf-8")).hexdigest()
        return self._cached_or_store(
            f"fhir:{fingerprint}", lambda: self._ingest_fhir(text, sidecar_split)
        )

    def _ingest_fhir(self, text: str, sidecar_split: str | None = None) -> dict[str, Any]:
        bundles, parse_errors = parse_bundles_text(text)
        claims = []
        findings_by_claim = []
        rejected = []
        sidecars = {}
        if sidecar_split:
            if sidecar_split not in DATASET_SPLITS:
                raise ApiProblem(422, "invalid_sidecar", "Unknown dataset sidecar")
            if self.dataset_claims_loader is None:
                raise ApiProblem(
                    503,
                    "dataset_store_unavailable",
                    "Dataset sidecars are not available from PostgreSQL",
                )
            sidecars = {
                claim["claim_id"]: claim
                for claim in self.dataset_claims_loader(sidecar_split, None)
            }

        for index, bundle in enumerate(bundles):
            try:
                claim, findings = claim_and_findings(bundle, None)
                if claim["claim_id"] in sidecars:
                    claim, findings = claim_and_findings(bundle, sidecars[claim["claim_id"]])
                self.claims_service.validate_claim(claim)
            except FhirError as error:
                rejected.append({"index": index, "reason": "FHIR_INVALID", "findings": error.findings})
                continue
            except ApiProblem as error:
                rejected.append({
                    "index": index,
                    "reason": "ENVELOPE_INVALID",
                    "findings": [{"severity": "error", "code": error.code, "message": error.message, "path": ""}],
                })
                continue
            except Exception:  # malformed structure rejects this bundle, not the whole upload
                rejected.append({"index": index, "reason": "FHIR_MALFORMED", "findings": [{
                    "severity": "error", "code": "FHIR_MALFORMED",
                    "message": "Bundle structure could not be processed.", "path": ""}]})
                continue
            claims.append(claim)
            findings_by_claim.append({"claim_id": claim["claim_id"], "findings": findings})

        for error in parse_errors:
            rejected.append({
                "index": None,
                "reason": "PARSE_ERROR",
                "findings": [{
                    "severity": "error",
                    "code": "PARSE_ERROR",
                    "message": f"line {error['line']}: {error['message']}",
                    "path": "",
                }],
            })

        claims, evaluations, rejected, evaluation_ids = self._evaluate_imports(claims, rejected)
        accepted_ids = set(evaluations)
        return {
            "claims": claims,
            "evaluations": evaluations,
            "fhir_findings": [item for item in findings_by_claim if item["claim_id"] in accepted_ids],
            "rejected": rejected,
            "authorization_warning": None if sidecar_split else "FHIR authorization registry details are carried in the bundle extension when present; without them, R009 may be UNABLE_TO_ASSESS.",
            "_evaluation_ids": evaluation_ids,
            "_ruleset_hash": self.claims_service.ruleset_hash,
        }

    def export_fhir(self, claim: dict[str, Any]) -> dict[str, Any]:
        self.claims_service.validate_claim(claim)
        return claim_to_bundle(claim)


class ExplanationService:
    def __init__(
        self,
        rules_config: dict[str, Any],
        claims_service: ClaimService,
        audit_logger: AuditLogger,
        explanation_store: Any | None = None,
    ):
        self.rules = {rule["rule_id"]: rule for rule in rules_config["rules"]}
        self.claims_service = claims_service
        self.audit_logger = audit_logger
        self.explanation_store = explanation_store

    def explain(self, claim: dict[str, Any], rule_id: str, provider_name: str) -> dict[str, Any]:
        self.claims_service.refresh_ruleset()
        self.rules = {
            rule["rule_id"]: rule for rule in self.claims_service.rules_config["rules"]
        }
        self.claims_service.validate_claim(claim)
        rule = self.rules.get(rule_id)
        if rule is None:
            raise ApiProblem(404, "rule_not_found", "Unknown rule ID")
        finding = next(result for result in baseline(claim, self.claims_service.rules_config) if result["rule_id"] == rule_id)

        fallback_used = False
        if provider_name == "mock":
            provider = MockExplanationProvider()
            provider_label = "mock"
        elif os.environ.get("OPENAI_API_KEY"):
            model_name = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
            base_url = os.environ.get("OPENAI_BASE_URL") or None
            provider = OpenAIExplanationProvider(
                OpenAI(base_url=base_url), model_name=model_name
            )
            provider_label = model_name
        else:
            provider = MockExplanationProvider()
            provider_label = "mock"
            fallback_used = True

        source = "skipped" if finding["status"] not in {"FAIL", "UNABLE_TO_ASSESS"} else "llm"
        try:
            explanation = validate_explanation(provider.explain(finding, rule), finding)
        except Exception:
            explanation = deterministic_fallback(finding)
            fallback_used = True
            source = "fallback"

        finding_hash = hashlib.sha256(
            json.dumps(finding, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        quality = assess(finding, explanation, source)
        try:
            audit_entry = self.audit_logger.log_ai_decision(
                claim["claim_id"], rule_id, provider_label, finding_hash, fallback_used,
                explanation=explanation.get("explanation"),
                recommendation=explanation.get("recommendation"),
                assessment=quality,
            )
        except AuditWriteError as error:
            raise ApiProblem(503, "audit_unavailable", "Could not safely record the explanation") from error
        if self.explanation_store is not None:
            save_explanation = getattr(self.explanation_store, "save_explanation", None)
            if save_explanation is not None:
                save_explanation(
                    claim_id=claim["claim_id"],
                    rule_id=rule_id,
                    input_hash=finding_hash,
                    provider=provider_label,
                    claim=claim,
                    finding_data=finding,
                    ruleset_hash=self.claims_service.ruleset_hash,
                    explanation={
                        **explanation,
                        "fallback_used": fallback_used,
                        "assessment": quality,
                    },
                    audit_idx=audit_entry.index,
                )
        return {**explanation, "provider": provider_label, "fallback_used": fallback_used, "assessment": quality}


class AuditService:
    def __init__(
        self,
        audit_path: Path,
        audit_logger: AuditLogger | None = None,
        audit_store: AuditStoreProtocol | None = None,
        review_store: Any | None = None,
    ):
        self.store = audit_store or (audit_logger.store if audit_logger else AuditStore(audit_path))
        self.logger = audit_logger or AuditLogger(self.store)
        self.review_store = review_store

    def verify(self) -> dict[str, Any]:
        try:
            valid, first_broken_index = verify_chain(self.store.all_entries())
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ApiProblem(503, "audit_integrity_error", "Audit history could not be read") from error
        return {"valid": valid, "first_broken_index": first_broken_index}

    def record_review(self, decision: dict[str, Any]) -> dict[str, Any]:
        validate_review = getattr(self.review_store, "validate_review", None)
        if validate_review is not None:
            validate_review(decision)
        try:
            entry = self.logger.log_human_decision(decision)
        except AuditWriteError as error:
            raise ApiProblem(503, "audit_unavailable", "Could not safely record the review decision") from error
        persist_review = getattr(self.review_store, "record_review", None)
        if persist_review is not None:
            persist_review(decision, entry.index)
        return {"audit_index": entry.index, "entry_hash": entry.entry_hash}

    def reconcile_reviews(self) -> dict[str, list[dict[str, Any]]]:
        reconcile = getattr(self.review_store, "reconcile_reviews", None)
        if reconcile is None:
            raise ApiProblem(
                503,
                "reviews_not_persisted",
                "Review reconciliation requires PostgreSQL review persistence",
            )
        return reconcile()

    def record_review_open(self, visit: dict[str, Any]) -> dict[str, Any]:
        try:
            entry = self.logger.log(
                "review_opened",
                visit["claim_id"],
                visit["actor"],
                {
                    "visit_id": visit["visit_id"],
                    "opened_at": visit["opened_at"].isoformat(),
                },
            )
        except AuditWriteError as error:
            raise ApiProblem(503, "audit_unavailable", "Could not safely record the review visit") from error
        return {"audit_index": entry.index, "entry_hash": entry.entry_hash}

    def recent_events(self, limit: int, offset: int = 0) -> dict[str, Any]:
        try:
            entries = self.store.all_entries()
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ApiProblem(503, "audit_integrity_error", "Audit history could not be read") from error
        allowed_fields = {
            "rule_execution": ("evaluation_id", "run_id", "rule_id", "rule_version", "ruleset_hash", "result_hash", "evidence_paths", "affected_line_ids", "status", "severity", "requires_human_review", "confidence", "confidence_kind", "method"),
            "ai_decision": ("rule_id", "provider", "fallback_used", "finding_hash", "explanation", "recommendation", "confidence", "confidence_kind", "assessment"),
            "human_decision": ("rule_id", "action", "original_status", "decision_timestamp"),
            "review_opened": ("visit_id", "opened_at"),
        }
        recent = []
        page_end = max(len(entries) - offset, 0)
        page_start = max(page_end - limit, 0)
        for entry in reversed(entries[page_start:page_end]):
            fields = allowed_fields.get(entry.event_type, ())
            payload = {key: entry.payload[key] for key in fields if key in entry.payload}
            if entry.event_type == "human_decision":
                payload["reason_recorded"] = bool(entry.payload.get("reason_hash"))
            recent.append({
                "index": entry.index,
                "timestamp": entry.timestamp,
                "event_type": entry.event_type,
                "claim_id": entry.claim_id,
                "actor": entry.actor,
                "payload": payload,
                "prev_hash": entry.prev_hash,
                "entry_hash": entry.entry_hash,
            })
        return {"total_count": len(entries), "offset": offset, "events": recent}

    def export_chain(self) -> dict[str, Any]:
        try:
            entries = self.store.all_entries()
            valid, first_broken_index = verify_chain(entries)
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ApiProblem(503, "audit_integrity_error", "Audit history could not be read") from error
        return {
            "format": "claimguard-audit-chain-v1",
            "entry_count": len(entries),
            "integrity": {"valid": valid, "first_broken_index": first_broken_index},
            "entries": [entry.as_dict() for entry in entries],
        }