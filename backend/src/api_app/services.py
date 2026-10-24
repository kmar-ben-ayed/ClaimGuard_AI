import hashlib
import json
import os
import sys
import threading
from datetime import datetime, timezone
from functools import wraps
from copy import deepcopy
from json import JSONDecoder, JSONDecodeError
from pathlib import Path
from typing import Any
from uuid import uuid4

from openai import OpenAI

from AI_agent.confidence import assess
from AI_agent.llm_adapter import (
    MockExplanationProvider,
    OpenAIExplanationProvider,
    deterministic_fallback,
    validate_explanation,
)
from api_app.quality import score_quality
from audit.chain import verify_chain
from audit.logger import AuditLogger, AuditWriteError
from audit.store import AuditStore
from normalisation.csv_to_jsonl import convert_files
from normalisation.fhir_adapter import (
    FhirError,
    check_bundle,
    claim_and_findings,
    claim_to_bundle,
    parse_bundles_text,
)
from normalisation.schema_subset import validate as validate_claim_schema
from rule_engine.engine_core import baseline, deciding_paths, load_jsonl, rules_version, validate_transport
from db.connection import DatabaseUnavailable
from db.sql import Sql


BACKEND_ROOT = Path(__file__).resolve().parents[2]
# How long one explanation request to the language model may take before the engine's text is used.
EXPLANATION_TIMEOUT_SECONDS = 40.0
DATASET_SPLITS = {
    "development": ("Development Suite", BACKEND_ROOT / "data" / "development" / "claims.jsonl"),
    "validation": ("Validation Suite", BACKEND_ROOT / "data" / "validation" / "claims.jsonl"),
    "stress": ("Stress Test Suite", BACKEND_ROOT / "data" / "stress" / "claims.jsonl"),
}


class ApiProblem(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


INGESTION_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingestion_state (id INTEGER PRIMARY KEY CHECK (id = 1), response TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ingestion_fingerprints (fingerprint TEXT PRIMARY KEY, seq INTEGER NOT NULL UNIQUE, response TEXT NOT NULL);
"""


class IngestionStore:
    """Accumulated read model for imported claims: PostgreSQL, or the SQLite read cache."""

    def __init__(self, target: Path | str | None = None):
        self.sql = Sql(target or BACKEND_ROOT / "outputs" / "ingestion.sqlite3")
        self.sql.create_sqlite_tables(INGESTION_SQLITE_SCHEMA)

    def delete_claim(self, claim_id: str) -> bool:
        with self.sql.transaction() as db:
            db.advisory_lock("ingestion")
            latest = self._load_latest(db)
            if latest is None or not any(
                claim.get("claim_id") == claim_id for claim in latest.get("claims", [])
            ):
                return False
            latest["claims"] = [
                claim for claim in latest["claims"] if claim.get("claim_id") != claim_id
            ]
            latest.get("evaluations", {}).pop(claim_id, None)
            latest["fhir_findings"] = [
                item for item in latest.get("fhir_findings", [])
                if item.get("claim_id") != claim_id
            ]
            self._write_state(db, latest)
            rows = db.execute("SELECT fingerprint, response FROM ingestion_fingerprints")
            for fingerprint, raw_response in rows:
                response = self._read_response(raw_response)
                response["claims"] = [
                    claim for claim in response.get("claims", [])
                    if claim.get("claim_id") != claim_id
                ]
                response.get("evaluations", {}).pop(claim_id, None)
                response["fhir_findings"] = [
                    item for item in response.get("fhir_findings", [])
                    if item.get("claim_id") != claim_id
                ]
                db.execute(
                    "UPDATE ingestion_fingerprints SET response = ? WHERE fingerprint = ?",
                    (json.dumps(response, ensure_ascii=False), fingerprint),
                )
            return True

    def _read_response(self, value: str) -> dict[str, Any]:
        return json.loads(value)

    def _write_state(self, db, response: dict[str, Any]) -> None:
        db.execute(
            "INSERT INTO ingestion_state (id, response) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET response = excluded.response",
            (json.dumps(response, ensure_ascii=False),),
        )

    def _load_latest(self, db) -> dict[str, Any] | None:
        row = db.one("SELECT response FROM ingestion_state WHERE id = 1")
        return self._read_response(row[0]) if row else None

    def get_cached(self, fingerprint: str) -> dict[str, Any] | None:
        row = self.sql.query_one(
            "SELECT response FROM ingestion_fingerprints WHERE fingerprint = ?", (fingerprint,)
        )
        return deepcopy(self._read_response(row[0])) if row else None

    def save(self, fingerprint: str, response: dict[str, Any]) -> dict[str, Any]:
        with self.sql.transaction() as db:
            # One upload at a time merges into the accumulated state, across every API process.
            db.advisory_lock("ingestion")
            cached = db.one(
                "SELECT response FROM ingestion_fingerprints WHERE fingerprint = ?", (fingerprint,)
            )
            if cached:
                return deepcopy(self._read_response(cached[0]))

            stored = deepcopy(response)
            stored["batch_id"] = uuid4().hex
            stored["replaced_claims"] = []
            latest = self._load_latest(db)
            if latest is None:
                accumulated = stored
            else:
                # A claim uploaded again replaces the stored one (a corrected resubmission,
                # or the same claim evaluated under changed rules), with its new results.
                position = {claim["claim_id"]: index for index, claim in enumerate(latest["claims"])}
                replaced = []
                for claim in stored["claims"]:
                    if claim["claim_id"] in position:
                        if latest["claims"][position[claim["claim_id"]]] != claim:
                            replaced.append(claim["claim_id"])
                        latest["claims"][position[claim["claim_id"]]] = claim
                    else:
                        latest["claims"].append(claim)
                latest["evaluations"].update(stored["evaluations"])
                stored["replaced_claims"] = replaced
                latest["rejected"].extend(stored.get("rejected", []))
                if "fhir_findings" in stored:
                    latest.setdefault("fhir_findings", []).extend(stored["fhir_findings"])
                if stored.get("authorization_warning"):
                    latest["authorization_warning"] = stored["authorization_warning"]
                latest["batch_id"] = stored["batch_id"]
                accumulated = latest

            self._write_state(db, accumulated)
            encoded = json.dumps(stored, ensure_ascii=False)
            if self.sql.postgres:
                db.execute(
                    "INSERT INTO ingestion_fingerprints (fingerprint, response) VALUES (?, ?)",
                    (fingerprint, encoded),
                )
            else:
                db.execute(
                    "INSERT INTO ingestion_fingerprints (fingerprint, seq, response) VALUES "
                    "(?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM ingestion_fingerprints), ?)",
                    (fingerprint, encoded),
                )
            return deepcopy(stored)

    def latest(self, limit: int | None = None) -> dict[str, Any]:
        latest = self._load_latest_once()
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

    def _load_latest_once(self) -> dict[str, Any] | None:
        with self.sql.transaction() as db:
            return self._load_latest(db)

    def runs(self) -> list[dict[str, Any]]:
        rows = self.sql.query(
            "SELECT fingerprint, response FROM ingestion_fingerprints ORDER BY seq DESC"
        )
        runs = []
        known = {"PASS", "FAIL", "UNABLE_TO_ASSESS", "NOT_APPLICABLE", "NOT_IMPLEMENTED"}
        # Rows come newest first; sequence numbers runs in the order they happened (1 = first).
        for position, (fingerprint, raw_response) in enumerate(rows):
            response = self._read_response(raw_response)
            source = fingerprint.split(":", 1)[0].upper()
            accepted = len(response.get("claims", []))
            rejected = len(response.get("rejected", []))
            status_counts = {"PASS": 0, "FAIL": 0, "UNABLE_TO_ASSESS": 0, "NOT_APPLICABLE": 0, "NOT_IMPLEMENTED": 0}
            rule_counts: dict[str, dict[str, int]] = {}
            rejected_reasons: dict[str, int] = {}
            for record in response.get("rejected", []):
                reason = str(record.get("reason") or "UNKNOWN")
                rejected_reasons[reason] = rejected_reasons.get(reason, 0) + 1
            invalid_results: dict[str, int] = {}
            for results in response.get("evaluations", {}).values():
                for result in results:
                    status = result.get("status", "NOT_IMPLEMENTED")
                    if status not in known:
                        # A rule returned a status outside the contract (e.g. lowercase "fail").
                        rule_id = result.get("rule_id", "UNKNOWN")
                        invalid_results[rule_id] = invalid_results.get(rule_id, 0) + 1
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
                "sequence": len(rows) - position,
                "status_counts": status_counts,
                "rule_counts": rule_counts,
                "rejected_reasons": rejected_reasons,
                "invalid_results": invalid_results,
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


def load_claim_file(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            return [parsed]
    except JSONDecodeError:
        pass

    decoder = JSONDecoder()
    claims = []
    position = 0
    while position < len(text):
        while position < len(text) and text[position].isspace():
            position += 1
        if position >= len(text):
            break
        claim, position = decoder.raw_decode(text, position)
        if not isinstance(claim, dict):
            raise ValueError("Dataset records must be JSON objects")
        claims.append(claim)
    return claims


class ClaimService:
    def __init__(self, rules_config: dict[str, Any] | None, claim_schema: dict[str, Any], audit_logger: AuditLogger,
                 rules_loader=None):
        self._rules_config = rules_config
        self._rules_loader = rules_loader
        self.claim_schema = claim_schema
        self.audit_logger = audit_logger

    @property
    def rules_config(self) -> dict[str, Any]:
        """The rules in force. After a start during an outage they are loaded on first use,
        and DatabaseUnavailable (503) is raised while PostgreSQL is still down."""
        if self._rules_config is None:
            if self._rules_loader is None:
                raise DatabaseUnavailable("The rules have not been loaded")
            self._rules_config = self._rules_loader()
        return self._rules_config

    @rules_config.setter
    def rules_config(self, value: dict[str, Any]) -> None:
        self._rules_config = value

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
    ) -> list[dict[str, Any]]:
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
                    payload = {
                        "evaluation_id": evaluation["evaluation_id"],
                        "rule_id": result["rule_id"],
                        "rule_version": result["rule_version"],
                        "status": result["status"],
                        "severity": result["severity"],
                        "requires_human_review": result["requires_human_review"],
                        "confidence": result.get("confidence"),
                        "confidence_kind": result.get("confidence_kind"),
                        "method": result.get("method"),
                    }
                    events.append(("rule_execution", evaluation["claim_id"], "system", payload))
            try:
                self.audit_logger.log_batch(events)
            except AuditWriteError as error:
                raise ApiProblem(503, "audit_unavailable", "Could not safely record the evaluation") from error
        return evaluations


WORKFLOW_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS claim_workflow (claim_id TEXT PRIMARY KEY, state TEXT NOT NULL, record TEXT NOT NULL);
"""


class WorkflowLock:
    """Serializes workflow updates: within this process (reentrant, like an RLock) and, on
    PostgreSQL, across every API process through a session advisory lock held on a
    dedicated connection (never a pooled one, so waiting cannot starve the pool) for as
    long as the outermost holder keeps it."""

    KEY = 7_416_391_301

    def __init__(self, sql: Sql):
        self._sql = sql
        self._local = threading.RLock()
        self._depth = 0
        self._held = None

    def __enter__(self):
        self._local.acquire()
        try:
            if self._depth == 0 and self._sql.postgres:
                context = self._sql.database.dedicated()
                connection = context.__enter__()
                try:
                    connection.execute("SELECT pg_advisory_lock(%s)", (self.KEY,))
                except BaseException:
                    context.__exit__(*sys.exc_info())
                    raise
                self._held = (context, connection)
            self._depth += 1
        except BaseException:
            self._local.release()
            raise
        return self

    def __exit__(self, *exc_info):
        try:
            self._depth -= 1
            if self._depth == 0 and self._held is not None:
                context, connection = self._held
                self._held = None
                try:
                    connection.execute("SELECT pg_advisory_unlock(%s)", (self.KEY,))
                finally:
                    context.__exit__(None, None, None)  # closing the session releases the lock regardless
        finally:
            self._local.release()
        return False


class ReviewWorkflowStore:
    """Durable claim workflow state and request/response records."""
    STATES = {"PENDING_REVIEW", "WAITING_FOR_INFORMATION", "INFORMATION_RECEIVED", "READY_TO_SUBMIT", "REJECTED"}
    LEGACY_STATES = {"REVALIDATION_REQUIRED": "PENDING_REVIEW"}

    def __init__(self, target: Path | str):
        self.sql = Sql(target)
        self.sql.create_sqlite_tables(WORKFLOW_SQLITE_SCHEMA)
        self.lock = WorkflowLock(self.sql)

    def get(self, claim_id: str) -> dict[str, Any]:
        row = self.sql.query_one("SELECT state, record FROM claim_workflow WHERE claim_id = ?", (claim_id,))
        if not row:
            return {"claim_id": claim_id, "workflow_state": "PENDING_REVIEW", "history": [], "requests": [], "responses": [], "evaluation_history": []}
        record = json.loads(row[1])
        state = self.LEGACY_STATES.get(row[0], row[0])
        record.setdefault("history", [])
        record.setdefault("requests", [])
        record.setdefault("responses", [])
        record.setdefault("evaluation_history", [])
        return {**record, "claim_id": claim_id, "workflow_state": state}

    def save(self, claim_id: str, state: str, record: dict[str, Any]) -> None:
        with self.sql.transaction() as db:
            db.execute(
                "INSERT INTO claim_workflow (claim_id, state, record) VALUES (?, ?, ?) "
                "ON CONFLICT (claim_id) DO UPDATE SET state = excluded.state, record = excluded.record",
                (claim_id, state, json.dumps(record, ensure_ascii=False)),
            )


def _serialize_workflow_update(method):
    @wraps(method)
    def serialized(self, *args, **kwargs):
        with self.store.lock:
            return method(self, *args, **kwargs)
    return serialized


class ReviewWorkflowService:
    """Claim level state machine. Identity comes from a server configured bearer token."""
    def __init__(self, store, audit_logger: AuditLogger, get_claim, evaluate_claim=None):
        # A ready store (the app passes PostgreSQL with its read cache), or where to keep one.
        self.store = ReviewWorkflowStore(store) if isinstance(store, (str, Path)) else store
        self.audit_logger = audit_logger
        self.get_claim = get_claim
        self.evaluate_claim = evaluate_claim

    def state(self, claim_id: str) -> dict[str, Any]:
        self.get_claim(claim_id)
        return self.store.get(claim_id)

    def _commit(self, claim_id: str, state: str, actor: str, event: str, payload: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
        before = record.get("workflow_state", "PENDING_REVIEW")
        audit_payload = dict(payload)
        if audit_payload.get("reason"):
            audit_payload["reason_hash"] = hashlib.sha256(str(audit_payload.pop("reason")).encode("utf-8")).hexdigest()
        if audit_payload.get("justification"):
            audit_payload["justification_hash"] = hashlib.sha256(str(audit_payload.pop("justification")).encode("utf-8")).hexdigest()
        if audit_payload.get("notes"):
            audit_payload["notes_hash"] = hashlib.sha256(str(audit_payload.pop("notes")).encode("utf-8")).hexdigest()
        timestamp_entry = self.audit_logger.log(event, claim_id, actor, {**audit_payload, "previous_state": before, "new_state": state})
        record["workflow_state"] = state
        record.setdefault("history", []).append({"event_type": event, "actor": actor, "timestamp": timestamp_entry.timestamp, "previous_state": before, "new_state": state, **payload})
        self.store.save(claim_id, state, record)
        return {**record, "claim_id": claim_id, "workflow_state": state, "audit_index": timestamp_entry.index, "entry_hash": timestamp_entry.entry_hash}

    @_serialize_workflow_update
    def decide(self, claim_id: str, decision: str, actor: str, reason: str, notes: str = "") -> dict[str, Any]:
        self.get_claim(claim_id)
        record = self.store.get(claim_id)
        before = record["workflow_state"]
        if before in {"READY_TO_SUBMIT", "REJECTED"}:
            raise ApiProblem(409, "invalid_transition", f"A claim in {before} cannot receive another decision. Reopen it through an authorized workflow first.")
        if decision == "approve":
            if before != "PENDING_REVIEW":
                raise ApiProblem(409, "invalid_transition", "Only claims pending review or revalidation can be approved.")
            claim_pack = self.get_claim(claim_id)
            # Blockers come from the rules running now: a stored result may predate a rule change.
            # A check only, so it is not recorded as an evaluation in the audit log.
            current_claim = record.get("modified_claim", claim_pack.get("claim"))
            results = (self.evaluate_claim(current_claim, record_audit=False) if self.evaluate_claim and current_claim
                       else record.get("latest_evaluation", claim_pack.get("evaluation", [])))
            blockers = [r.get("rule_id", "finding") for r in results if r.get("severity") == "high" and r.get("status") == "FAIL"]
            if blockers:
                raise ApiProblem(409, "blocking_findings", "Approval is blocked by mandatory high severity findings: " + ", ".join(blockers))
            state, event = "READY_TO_SUBMIT", "reviewer_approval"
        elif decision == "reject":
            if before not in {"PENDING_REVIEW", "WAITING_FOR_INFORMATION", "INFORMATION_RECEIVED"}:
                raise ApiProblem(409, "invalid_transition", "This claim cannot be rejected from its current state.")
            state, event = "REJECTED", "claim_rejection"
        else:
            raise ApiProblem(422, "invalid_decision", "Decision must be approve or reject.")
        if decision == "reject":
            record["rejection"] = {
                "reason": reason,
                "notes": notes,
                "reviewer": actor,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        else:
            record.pop("rejection", None)
        return self._commit(claim_id, state, actor, event, {"decision": decision, "reason": reason, "notes": notes}, record)

    @_serialize_workflow_update
    def undo_last_action(self, claim_id: str, actor: str) -> dict[str, Any]:
        claim_pack = self.get_claim(claim_id)
        record = self.store.get(claim_id)
        history = record.get("history", [])
        if not history:
            raise ApiProblem(409, "nothing_to_undo", "There is no workflow action to undo.")
        action = history[-1]
        event = action.get("event_type")
        undoable = {"reviewer_approval", "claim_rejection", "information_request_created", "claim_override"}
        if event not in undoable:
            raise ApiProblem(409, "nothing_to_undo", "The latest workflow action cannot be undone.")
        event_state = {
            "reviewer_approval": "READY_TO_SUBMIT",
            "claim_rejection": "REJECTED",
            "information_request_created": "WAITING_FOR_INFORMATION",
            "claim_override": "PENDING_REVIEW",
        }[event]
        if action.get("new_state", event_state) != record["workflow_state"]:
            raise ApiProblem(409, "stale_undo", "The workflow changed after this decision, so it can no longer be undone.")

        prior_event = history[-2].get("event_type") if len(history) > 1 else None
        prior_states = {
            "reviewer_approval": "READY_TO_SUBMIT",
            "claim_rejection": "REJECTED",
            "information_request_created": "WAITING_FOR_INFORMATION",
            "physician_response_recorded": "INFORMATION_RECEIVED",
            "claim_override": "PENDING_REVIEW",
            "claim_revalidated": "PENDING_REVIEW",
        }
        inferred_previous = prior_states.get(prior_event, "PENDING_REVIEW")
        previous_state = action.get("previous_state", inferred_previous)
        if event == "reviewer_approval":
            record.pop("rejection", None)
        elif event == "claim_rejection":
            record.pop("rejection", None)
        elif event == "information_request_created":
            request_id = action.get("request_id")
            record["requests"] = [item for item in record.get("requests", []) if item.get("request_id") != request_id]
            if record.get("latest_request", {}).get("request_id") == request_id:
                if record["requests"]:
                    record["latest_request"] = record["requests"][-1]
                else:
                    record.pop("latest_request", None)
        elif event == "claim_override":
            overrides = record.get("overrides", [])
            override = overrides[-1] if overrides else {}
            if override.get("had_modified_claim"):
                record["modified_claim"] = override.get("previous_modified_claim")
            else:
                record.pop("modified_claim", None)
            if override.get("had_latest_evaluation"):
                record["latest_evaluation"] = override.get("previous_latest_evaluation")
            else:
                record.pop("latest_evaluation", None)
            record["evaluation_history"] = record.get("evaluation_history", [])[:override.get("previous_evaluation_history_count", 0)]
            override["undone"] = True
        outcome = self._commit(claim_id, previous_state, actor, "workflow_action_undone", {"undone_event": event, "undone_timestamp": action.get("timestamp")}, record)
        if event == "claim_override":
            outcome["modified_claim"] = record.get("modified_claim", claim_pack.get("claim"))
            outcome["latest_evaluation"] = record.get("latest_evaluation", claim_pack.get("evaluation", []))
        return outcome

    def undo_approval(self, claim_id: str, actor: str) -> dict[str, Any]:
        """Compatibility alias for clients using the earlier approval undo route."""
        return self.undo_last_action(claim_id, actor)

    @_serialize_workflow_update
    def request_information(self, claim_id: str, actor: str, request: dict[str, Any]) -> dict[str, Any]:
        self.get_claim(claim_id)
        record = self.store.get(claim_id)
        if record["workflow_state"] not in {"PENDING_REVIEW", "INFORMATION_RECEIVED"}:
            raise ApiProblem(409, "invalid_transition", "Information can only be requested while a claim is under review.")
        item = {**request, "created_at": datetime.now(timezone.utc).isoformat(), "sender": actor, "delivery_status": "recorded_not_sent"}
        record.setdefault("requests", []).append(item)
        record["latest_request"] = item
        # The request is durably recorded for the reviewer; no delivery integration is configured.
        return self._commit(claim_id, "WAITING_FOR_INFORMATION", actor, "information_request_created", {"request_id": item["request_id"], "recipient_reference_hash": hashlib.sha256(item["recipient_reference"].encode()).hexdigest(), "message_hash": hashlib.sha256(item["message"].encode()).hexdigest(), "delivery_status": item["delivery_status"]}, record)

    @_serialize_workflow_update
    def receive_response(self, claim_id: str, actor: str, response: dict[str, Any]) -> dict[str, Any]:
        self.get_claim(claim_id)
        record = self.store.get(claim_id)
        if record["workflow_state"] != "WAITING_FOR_INFORMATION" or not record.get("latest_request"):
            raise ApiProblem(409, "request_not_found", "A response must reference an existing information request.")
        response["created_at"] = datetime.now(timezone.utc).isoformat()
        response["intake_actor"] = actor
        response["sender"] = response.pop("sender_reference", "") or None
        response["intake_channel"] = "reviewer_recorded"
        response["request_id"] = record["latest_request"]["request_id"]
        record.setdefault("responses", []).append(response)
        return self._commit(claim_id, "INFORMATION_RECEIVED", actor, "physician_response_recorded", {"request_id": response["request_id"], "sender_reference_hash": hashlib.sha256((response["sender"] or "").encode()).hexdigest(), "response_hash": hashlib.sha256(response["response"].encode()).hexdigest()}, record)

    @_serialize_workflow_update
    def override(self, claim_id: str, actor: str, modified_claim: dict[str, Any], justification: str) -> dict[str, Any]:
        source = self.get_claim(claim_id)["claim"]
        if modified_claim.get("claim_id") != claim_id:
            raise ApiProblem(422, "claim_id_immutable", "An override cannot change the claim ID.")
        record = self.store.get(claim_id)
        if record["workflow_state"] == "WAITING_FOR_INFORMATION":
            # The open request would be stranded: its response can only be recorded while waiting.
            raise ApiProblem(409, "information_pending",
                             "An information request is open. Record the physician response before editing the claim.")
        before_claim = record.get("modified_claim", source)
        changes = {
            key: {"before": before_claim.get(key), "after": value}
            for key, value in modified_claim.items()
            if before_claim.get(key) != value
        }
        if not changes:
            raise ApiProblem(422, "no_changes", "The claim has no modified values to record.")
        if self.evaluate_claim is None:
            raise ApiProblem(503, "revalidation_unavailable", "Rule revalidation is not configured.")
        results = self.evaluate_claim(modified_claim)
        record["overrides"] = [*record.get("overrides", []), {
            "before_after": changes,
            "justification": justification,
            "actor": actor,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "had_modified_claim": "modified_claim" in record,
            "previous_modified_claim": deepcopy(record.get("modified_claim")),
            "had_latest_evaluation": "latest_evaluation" in record,
            "previous_latest_evaluation": deepcopy(record.get("latest_evaluation")),
            "previous_evaluation_history_count": len(record.get("evaluation_history", [])),
        }]
        record["modified_claim"] = modified_claim
        record["latest_evaluation"] = results
        record.pop("rejection", None)
        record.setdefault("evaluation_history", []).append({"created_at": datetime.now(timezone.utc).isoformat(), "actor": actor, "source": "override", "results": results})
        outcome = self._commit(claim_id, "PENDING_REVIEW", actor, "claim_override", {"changed_fields": sorted(changes), "justification": justification, "before_after_hash": hashlib.sha256(json.dumps(changes, sort_keys=True, default=str).encode()).hexdigest(), "finding_count": len(results)}, record)
        outcome["modified_claim"] = modified_claim
        outcome["evaluation"] = results
        return outcome

    @_serialize_workflow_update
    def revalidate(self, claim_id: str, actor: str, claim: dict[str, Any]) -> dict[str, Any]:
        source = self.get_claim(claim_id)["claim"]
        record = self.store.get(claim_id)
        before = record["workflow_state"]
        if before not in {"PENDING_REVIEW", "INFORMATION_RECEIVED"}:
            raise ApiProblem(409, "invalid_transition", "Only pending or revalidation claims can be rerun.")
        expected = record.get("modified_claim", source)
        if claim != expected or claim.get("claim_id") != claim_id:
            raise ApiProblem(409, "override_required", "Save claim edits with a justification before running the rule engine.")
        results = self.evaluate_claim(claim)
        record["latest_evaluation"] = results
        record.setdefault("evaluation_history", []).append({"created_at": datetime.now(timezone.utc).isoformat(), "actor": actor, "source": "reviewer_revalidation", "results": results})
        state = "PENDING_REVIEW"
        outcome = self._commit(claim_id, state, actor, "claim_revalidated", {"finding_count": len(results), "results_hash": hashlib.sha256(json.dumps(results, sort_keys=True, default=str).encode()).hexdigest()}, record)
        outcome["evaluation"] = results
        outcome["modified_claim"] = expected
        return outcome


class DatasetService:
    def __init__(self, claims_service: ClaimService, backend_root: Path = BACKEND_ROOT):
        self.claims_service = claims_service
        self.backend_root = Path(backend_root)

    def get_dataset(self, split: str, limit: int | None = None) -> dict[str, Any]:
        if split not in DATASET_SPLITS:
            raise ApiProblem(404, "dataset_not_found", "Unknown dataset")
        if limit is not None and not 1 <= limit <= 500:
            raise ApiProblem(422, "invalid_limit", "limit must be between 1 and 500")

        name, path = DATASET_SPLITS[split]
        path = self.backend_root / "data" / split / "claims.jsonl"
        claims = load_claim_file(path)
        if limit is not None:
            claims = claims[:limit]
        evaluations = self.claims_service.evaluate_many(claims, record_audit=False)
        return {
            "dataset": split,
            "name": f"{name} ({len(claims)} Claims)",
            "claims": claims,
            "evaluations": {row["claim_id"]: row["results"] for row in evaluations},
        }

    def quality(self, split: str) -> dict[str, Any]:
        """The current engine scored against the split's ground truth."""
        if split not in DATASET_SPLITS:
            raise ApiProblem(404, "dataset_not_found", "Unknown dataset")
        folder = self.backend_root / "data" / split
        gold_path = folder / "expected_results.jsonl"
        if not gold_path.exists():
            raise ApiProblem(404, "ground_truth_not_found", "This dataset has no expected results to score against")
        claims = load_claim_file(folder / "claims.jsonl")
        try:
            gold = load_jsonl(gold_path)
        except (OSError, ValueError) as error:
            raise ApiProblem(503, "ground_truth_unreadable", "The expected results could not be read") from error
        labeled = {row["claim_id"] for row in gold}
        claims = [claim for claim in claims if claim["claim_id"] in labeled]
        evaluations = self.claims_service.evaluate_many(claims, record_audit=False)
        predictions = [result for row in evaluations for result in row["results"]]
        return {"dataset": split, **score_quality(gold, predictions)}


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
    def __init__(self, claims_service: ClaimService, backend_root: Path = BACKEND_ROOT, store: IngestionStore | None = None):
        self.claims_service = claims_service
        self.backend_root = Path(backend_root)
        self.store = store or IngestionStore()

    def _cached_or_store(self, fingerprint: str, build_response):
        # An identical upload is answered from the cache only under the same rules: after a rule
        # or reference-data change it is evaluated again. "source:" stays first (runs() reads it).
        source, _, content = fingerprint.partition(":")
        fingerprint = f"{source}:{rules_version(self.claims_service.rules_config)}:{content}"
        cached = self.store.get_cached(fingerprint)
        if cached is not None:
            return cached
        return self.store.save(fingerprint, build_response())

    def _evaluate_imports(
        self,
        records: list[Any],
        rejected: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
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
        return accepted, results, rejected

    def ingest_jsonl(self, text: str) -> dict[str, Any]:
        fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return self._cached_or_store(f"jsonl:{fingerprint}", lambda: self._ingest_jsonl(text))

    def _ingest_jsonl(self, text: str) -> dict[str, Any]:
        records, rejected = _decode_records(text)
        claims, evaluations, rejected = self._evaluate_imports(records, rejected)
        return {"claims": claims, "evaluations": evaluations, "rejected": rejected}

    def ingest_csv(self, files: dict[str, str]) -> dict[str, Any]:
        fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()
        return self._cached_or_store(f"csv:{fingerprint}", lambda: self._ingest_csv(files))

    def _ingest_csv(self, files: dict[str, str]) -> dict[str, Any]:
        try:
            claims = convert_files(files)
        except (ValueError, KeyError, TypeError) as error:
            raise ApiProblem(422, "invalid_csv_pack", str(error)) from error
        claims, evaluations, rejected = self._evaluate_imports(claims)
        return {"claims": claims, "evaluations": evaluations, "rejected": rejected}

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
        sidecars = {}
        if sidecar_split:
            if sidecar_split not in DATASET_SPLITS:
                raise ApiProblem(422, "invalid_sidecar", "Unknown dataset sidecar")
            sidecars = {
                claim["claim_id"]: claim
                for claim in load_claim_file(self.backend_root / "data" / sidecar_split / "claims.jsonl")
            }

        claims = []
        findings_by_claim = []
        rejected = []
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

        claims, evaluations, rejected = self._evaluate_imports(claims, rejected)
        accepted_ids = set(evaluations)
        return {
            "claims": claims,
            "evaluations": evaluations,
            "fhir_findings": [item for item in findings_by_claim if item["claim_id"] in accepted_ids],
            "rejected": rejected,
            "authorization_warning": None if sidecar_split else "FHIR authorization registry details are carried in the bundle extension when present; without them, R009 may be UNABLE_TO_ASSESS.",
        }

    def export_fhir(self, claim: dict[str, Any]) -> dict[str, Any]:
        self.claims_service.validate_claim(claim)
        return claim_to_bundle(claim)

    def delete_claim(self, claim_id: str) -> bool:
        return self.store.delete_claim(claim_id)


class ExplanationService:
    def __init__(self, rules_config: dict[str, Any], claims_service: ClaimService, audit_logger: AuditLogger):
        self.rules = {rule["rule_id"]: rule for rule in rules_config["rules"]}
        self.claims_service = claims_service
        self.audit_logger = audit_logger

    def explain(self, claim: dict[str, Any], rule_id: str, provider_name: str) -> dict[str, Any]:
        self.claims_service.validate_claim(claim)
        rule = self.rules.get(rule_id)
        if rule is None:
            raise ApiProblem(404, "rule_not_found", "Unknown rule ID")
        finding = next(
            (result for result in baseline(claim, self.claims_service.rules_config) if result["rule_id"] == rule_id),
            None,
        )
        if finding is None:
            raise ApiProblem(404, "rule_not_active", "This rule is not active, so it has no finding to explain")

        # Where the text comes from, as assess() reads it: "llm" a model explained a finding that
        # needs review, "skipped" a PASS or NOT_APPLICABLE (nothing to review), "mock" the scripted
        # provider was asked for, "fallback" the engine's own text replaced a model explanation
        # that was needed (no model configured, or its reply was refused).
        needs_review = finding["status"] in {"FAIL", "UNABLE_TO_ASSESS"}
        fallback_used = False
        provider = None
        if provider_name == "mock":
            provider = MockExplanationProvider()
            provider_label = "mock"
            source = "mock"
        elif os.environ.get("OPENAI_API_KEY"):
            model_name = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
            base_url = os.environ.get("OPENAI_BASE_URL") or None
            # One attempt, no retries. Hosted models can queue a request for half a minute before
            # answering (measured 3 s to over 60 s), so the attempt gets 40 s before the engine's
            # text is used instead; the page shows the engine's text meanwhile once it is slow.
            provider = OpenAIExplanationProvider(
                OpenAI(base_url=base_url, timeout=EXPLANATION_TIMEOUT_SECONDS, max_retries=0),
                model_name=model_name,
                timeout_seconds=EXPLANATION_TIMEOUT_SECONDS,
            )
            provider_label = model_name
            source = "llm" if needs_review else "skipped"
        else:
            provider_label = "engine"  # no model configured: the engine's own text
            source = "fallback" if needs_review else "skipped"

        explanation = None
        if provider is not None:
            try:
                explanation = validate_explanation(provider.explain(finding, rule), finding)
            except Exception:
                if needs_review:
                    source = "fallback"
        if explanation is None:
            explanation = deterministic_fallback(finding, rule)
            fallback_used = True

        finding_hash = hashlib.sha256(
            json.dumps(finding, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        # Grounding is measured on the values that decided the result, when the engine read any.
        deciding = deciding_paths(claim, rule_id, self.claims_service.rules_config)
        quality = assess({**finding, "decisive_evidence_paths": deciding} if deciding else finding, explanation, source)
        try:
            self.audit_logger.log_ai_decision(
                claim["claim_id"], rule_id, provider_label, finding_hash, fallback_used,
                explanation=explanation.get("explanation"), assessment=quality
            )
        except AuditWriteError as error:
            raise ApiProblem(503, "audit_unavailable", "Could not safely record the explanation") from error
        # The result this explanation is about, from the rules running now: a page showing an
        # older stored result can tell that the rules changed since the claim was checked.
        explained = {"status": finding["status"], "evidence": finding["evidence"]}
        return {**explanation, "provider": provider_label, "fallback_used": fallback_used, "assessment": quality,
                "finding": explained}


class AuditService:
    def __init__(self, audit_path: Path | None, audit_logger: AuditLogger | None = None):
        # Reads go to the logger's own store (PostgreSQL in the app); a path is only for a
        # standalone JSONL ledger.
        self.logger = audit_logger or AuditLogger(AuditStore(audit_path))
        self.store = self.logger.store

    def verify(self) -> dict[str, Any]:
        try:
            entries = self.store.all_entries()
        except (OSError, DatabaseUnavailable):
            return {"status": "unavailable", "valid": None, "chain_valid": None, "first_broken_index": None}
        except (ValueError, TypeError, KeyError):
            return {"status": "invalid", "valid": False, "chain_valid": False, "first_broken_index": None}
        valid, first_broken_index = verify_chain(entries)
        if not valid:
            return {"status": "invalid", "valid": False, "chain_valid": False, "first_broken_index": first_broken_index}
        if self.logger is None or not self.logger.checkpoint.enabled:
            return {"status": "unavailable", "valid": None, "chain_valid": True, "first_broken_index": None}
        head_hash = entries[-1].entry_hash if entries else "0" * 64
        anchored = self.logger.checkpoint.check(len(entries), head_hash)
        if anchored == "invalid":
            return {"status": "invalid", "valid": False, "chain_valid": True, "first_broken_index": None}
        if anchored != "verified":
            return {"status": "unavailable", "valid": None, "chain_valid": True, "first_broken_index": None}
        return {"status": "verified", "valid": True, "chain_valid": True, "first_broken_index": None}

    def record_review(self, decision: dict[str, Any]) -> dict[str, Any]:
        try:
            entry = self.logger.log_human_decision(decision)
        except AuditWriteError as error:
            raise ApiProblem(503, "audit_unavailable", "Could not safely record the review decision") from error
        return {"audit_index": entry.index, "entry_hash": entry.entry_hash}

    def record_claim_decision(self, claim_id: str, decision: dict[str, Any]) -> dict[str, Any]:
        try:
            entry = self.logger.log_claim_decision(claim_id, decision)
        except AuditWriteError as error:
            raise ApiProblem(503, "audit_unavailable", "Could not safely record the claim decision") from error
        return {"audit_index": entry.index, "entry_hash": entry.entry_hash}

    def recent_events(self, limit: int) -> dict[str, Any]:
        try:
            entries = self.store.last_entries(limit)
            # Indexes run 0, 1, 2... (checked when the log is opened): the newest index gives the total.
            total = entries[-1].index + 1 if entries else 0
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ApiProblem(503, "audit_integrity_error", "Audit history could not be read") from error
        allowed_fields = {
            "rule_execution": ("evaluation_id", "rule_id", "rule_version", "status", "severity", "requires_human_review", "confidence", "confidence_kind", "method"),
            "ai_decision": ("rule_id", "provider", "fallback_used", "explanation_recorded", "finding_hash", "assessment"),
            "human_decision": ("rule_id", "action", "original_status", "decision_timestamp"),
            "claim_decision": ("decision", "decision_timestamp"),
            "reviewer_approval": ("decision", "reason_hash", "notes_hash", "previous_state", "new_state"),
            "claim_rejection": ("decision", "reason_hash", "notes_hash", "previous_state", "new_state"),
            "information_request_created": ("request_id", "recipient_reference_hash", "message_hash", "delivery_status", "previous_state", "new_state"),
            "physician_response_recorded": ("request_id", "sender_reference_hash", "response_hash", "previous_state", "new_state"),
            "claim_override": ("changed_fields", "justification_hash", "before_after_hash", "finding_count", "previous_state", "new_state"),
            "claim_revalidated": ("finding_count", "results_hash", "previous_state", "new_state"),
            # Rule authoring (claim_id is "rule:<RULE_ID>" for these events)
            "rule_draft_submitted": ("draft_id", "kind", "logic_sha256"),
            "rule_draft_question": ("draft_id", "question_id", "question_kind"),
            "rule_draft_answered": ("draft_id", "question_id", "question_kind", "answer_sha256"),
            "rule_draft_checked": ("draft_id", "passed", "spec_sha256", "report_sha256", "disagreements"),
            "rule_draft_rejected": ("draft_id",),
            "rule_draft_cancelled": ("draft_id",),
            "rule_activated": ("draft_id", "spec_sha256", "logic_sha256", "version", "drafter_model", "oracle_model"),
            "rule_deactivated": (),
            # Supporting-evidence retrieval: ids and hashes only, never document text
            "evidence_document_added": ("document_id", "attachment_id", "document_sha256", "page_count", "method"),
            "evidence_document_removed": ("document_id", "attachment_id", "document_sha256", "page_count", "method"),
            "evidence_retrieval": ("rule_id", "query_sha256", "retriever", "result_count", "passage_ids", "document_ids", "advisory"),
        }
        recent = []
        for entry in reversed(entries):
            fields = allowed_fields.get(entry.event_type, ())
            payload = {key: entry.payload[key] for key in fields if key in entry.payload}
            if entry.event_type in ("human_decision", "claim_decision"):
                payload["reason_recorded"] = bool(entry.payload.get("reason_hash"))
            recent.append({
                "index": entry.index,
                "timestamp": entry.timestamp,
                "event_type": entry.event_type,
                "claim_id": entry.claim_id,
                "actor": entry.actor,
                "payload": payload,
                "entry_hash": entry.entry_hash,  
            })
        return {"total_count": total, "events": recent}
