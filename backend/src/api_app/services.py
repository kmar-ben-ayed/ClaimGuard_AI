import contextvars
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
from typing import Any, Callable
from uuid import uuid4

from openai import OpenAI

from AI_agent.confidence import assess
from AI_agent.endpoint_policy import EndpointNotAllowed, check_base_url
from AI_agent.llm_adapter import (
    MockExplanationProvider,
    OpenAIExplanationProvider,
    deterministic_fallback,
    validate_explanation,
)
from api_app.quality import score_quality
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
from keys import seal_json, unseal_json
from keys.hashing import keyed_hash


BACKEND_ROOT = Path(__file__).resolve().parents[2]
# Set by a background job while it runs an upload (api_app/jobs.py): called with ("total", None, n)
# first, then ("rejected", index, reason) and ("accepted", claim_id, results) as each record is decided, so
# the job can report progress claim by claim. Unset (the synchronous endpoints), nothing changes.
ingest_progress: contextvars.ContextVar[Callable[..., None] | None] = contextvars.ContextVar("ingest_progress", default=None)
PROGRESS_CHUNK = 25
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
CREATE TABLE IF NOT EXISTS claims (
  claim_id TEXT PRIMARY KEY, seq INTEGER NOT NULL UNIQUE, payer_id TEXT, provider_id TEXT, policy_id TEXT,
  claim TEXT NOT NULL, evaluation TEXT NOT NULL, fhir_findings TEXT, version INTEGER NOT NULL, batch_id TEXT NOT NULL
);
"""

# One upload's claims are evaluated and stored in one request: bounded so a single upload cannot
# tie up the API or the database (finding 3 of the security review).
MAX_CLAIMS_PER_UPLOAD = 1_000
# The newest rejected records kept for the claims page; each upload's own response keeps all of its own.
MAX_KEPT_REJECTIONS = 1_000
CLAIM_COLUMNS = "claim_id, seq, claim, evaluation, fhir_findings"


class IngestionStore:
    """Imported claims, one row each (app.claims), plus the latest upload's batch id, recent
    rejections and warning (app.ingestion_state): PostgreSQL, or the SQLite read cache."""

    def __init__(self, target: Path | str | None = None,
                 on_saved: Callable[[Any, dict[str, Any]], None] | None = None):
        self.sql = Sql(target or BACKEND_ROOT / "outputs" / "ingestion.sqlite3")
        self.sql.create_sqlite_tables(INGESTION_SQLITE_SCHEMA)
        # Called with (db, stored upload) in the upload's own transaction, on PostgreSQL: the
        # queue's live events (api_app/realtime/queue.py) commit with the claims or not at all.
        self.on_saved = on_saved

    def delete_claim(self, claim_id: str) -> bool:
        with self.sql.transaction() as db:
            db.advisory_lock("ingestion")
            db.execute("DELETE FROM claims WHERE claim_id = ?", (claim_id,))
            if not db.rowcount:
                return False
            rows = db.execute("SELECT fingerprint, response FROM ingestion_fingerprints")
            for fingerprint, raw_response in rows:
                response = unseal_json(raw_response, f"fingerprints/{fingerprint}")
                if not any(claim.get("claim_id") == claim_id for claim in response.get("claims", [])):
                    continue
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
                    (seal_json(response, f"fingerprints/{fingerprint}"), fingerprint),
                )
            return True

    # Every JSON column below is sealed (keys.vault) when a master key is configured: a database
    # copy holds no claim content. aad names the row and column, so values cannot be swapped.

    def _write_state(self, db, state: dict[str, Any]) -> None:
        db.execute(
            "INSERT INTO ingestion_state (id, response) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET response = excluded.response",
            (seal_json(state, "ingestion_state"),),
        )

    def _load_state(self, db) -> dict[str, Any] | None:
        row = db.one("SELECT response FROM ingestion_state WHERE id = 1")
        return unseal_json(row[0], "ingestion_state") if row else None

    def get_cached(self, fingerprint: str) -> dict[str, Any] | None:
        row = self.sql.query_one(
            "SELECT response FROM ingestion_fingerprints WHERE fingerprint = ?", (fingerprint,)
        )
        return unseal_json(row[0], f"fingerprints/{fingerprint}") if row else None

    def save(self, fingerprint: str, response: dict[str, Any]) -> dict[str, Any]:
        with self.sql.transaction() as db:
            # One upload at a time, across every API process.
            db.advisory_lock("ingestion")
            cached = db.one(
                "SELECT response FROM ingestion_fingerprints WHERE fingerprint = ?", (fingerprint,)
            )
            if cached:
                return unseal_json(cached[0], f"fingerprints/{fingerprint}")

            stored = deepcopy(response)
            stored["batch_id"] = uuid4().hex
            findings = {item["claim_id"]: item.get("findings", []) for item in stored.get("fhir_findings", [])}
            ids = [claim["claim_id"] for claim in stored["claims"]]
            existing = self._claims_by_id(db, ids)
            next_seq = (db.one("SELECT COALESCE(MAX(seq), 0) FROM claims")[0] or 0) + 1
            replaced = []
            for claim in stored["claims"]:
                claim_id = claim["claim_id"]
                values = (
                    claim.get("payer_id"), claim.get("provider_id"), claim.get("policy_id"),
                    seal_json(claim, f"claims/{claim_id}/claim"),
                    seal_json(stored["evaluations"].get(claim_id, []), f"claims/{claim_id}/evaluation"),
                    seal_json(findings[claim_id], f"claims/{claim_id}/fhir") if claim_id in findings else None,
                    stored["batch_id"],
                )
                if claim_id in existing:
                    # Uploaded again: a corrected resubmission, or the same claim evaluated under
                    # changed rules. It keeps its place in the list and gets the new results.
                    if existing[claim_id] != claim:
                        replaced.append(claim_id)
                    db.execute(
                        "UPDATE claims SET payer_id = ?, provider_id = ?, policy_id = ?, claim = ?, evaluation = ?, "
                        "fhir_findings = ?, batch_id = ?, version = version + 1 WHERE claim_id = ?",
                        (*values, claim_id),
                    )
                else:
                    db.execute(
                        "INSERT INTO claims (claim_id, seq, payer_id, provider_id, policy_id, claim, evaluation, "
                        "fhir_findings, batch_id, version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                        (claim_id, next_seq, *values),
                    )
                    next_seq += 1
            stored["replaced_claims"] = replaced

            state = self._load_state(db) or {}
            state["batch_id"] = stored["batch_id"]
            state["rejected"] = (state.get("rejected", []) + stored.get("rejected", []))[-MAX_KEPT_REJECTIONS:]
            if stored.get("authorization_warning"):
                state["authorization_warning"] = stored["authorization_warning"]
            self._write_state(db, state)

            encoded = seal_json(stored, f"fingerprints/{fingerprint}")
            if self.sql.postgres:
                db.execute(
                    "INSERT INTO ingestion_fingerprints (fingerprint, response) VALUES (?, ?)",
                    (fingerprint, encoded),
                )
                if self.on_saved is not None:
                    self.on_saved(db, stored)
            else:
                db.execute(
                    "INSERT INTO ingestion_fingerprints (fingerprint, seq, response) VALUES "
                    "(?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM ingestion_fingerprints), ?)",
                    (fingerprint, encoded),
                )
        return stored

    def _claims_by_id(self, db, claim_ids: list[str]) -> dict[str, dict[str, Any]]:
        found = {}
        for start in range(0, len(claim_ids), 500):
            chunk = claim_ids[start:start + 500]
            rows = db.execute(
                f"SELECT claim_id, claim FROM claims WHERE claim_id IN ({', '.join('?' for _ in chunk)})", chunk
            )
            found.update({claim_id: unseal_json(claim, f"claims/{claim_id}/claim") for claim_id, claim in rows})
        return found

    def stored_claims(self, claim_ids: list[str]) -> dict[str, dict[str, Any]]:
        """The stored version of each of these claims that exists."""
        with self.sql.transaction() as db:
            return self._claims_by_id(db, claim_ids)

    def latest(self, limit: int | None = None, cursor: str | None = None) -> dict[str, Any]:
        """Stored claims in upload order with their results: one page of `limit` after `cursor`
        (next_cursor names the following page), or all of them when no limit is given."""
        after = 0
        if cursor:
            try:
                after = int(cursor)
            except ValueError:
                raise ApiProblem(422, "invalid_cursor", "cursor must come from a previous page's next_cursor") from None
        with self.sql.transaction() as db:
            state = self._load_state(db)
            query = f"SELECT {CLAIM_COLUMNS} FROM claims WHERE seq > ? ORDER BY seq"
            rows = db.execute(query + (" LIMIT ?" if limit is not None else ""),
                              (after, limit + 1) if limit is not None else (after,))
            total = db.one("SELECT COUNT(*) FROM claims")[0]
        if state is None and not total:
            raise ApiProblem(404, "claims_not_found", "No ingested claims are available")
        more = limit is not None and len(rows) > limit
        rows = rows[:limit] if limit is not None else rows
        result = {key: value for key, value in (state or {}).items() if key not in {"claims", "evaluations", "fhir_findings"}}
        result.setdefault("batch_id", "")
        result.setdefault("rejected", [])
        result["claims"] = [unseal_json(row[2], f"claims/{row[0]}/claim") for row in rows]
        result["evaluations"] = {row[0]: unseal_json(row[3], f"claims/{row[0]}/evaluation") for row in rows}
        fhir = [{"claim_id": row[0], "findings": unseal_json(row[4], f"claims/{row[0]}/fhir")} for row in rows if row[4] is not None]
        if fhir:
            result["fhir_findings"] = fhir
        result["total_count"] = total
        result["next_cursor"] = str(rows[-1][1]) if more else None
        return result

    def runs(self) -> list[dict[str, Any]]:
        rows = self.sql.query(
            "SELECT fingerprint, response FROM ingestion_fingerprints ORDER BY seq DESC"
        )
        runs = []
        known = {"PASS", "FAIL", "UNABLE_TO_ASSESS", "NOT_APPLICABLE", "NOT_IMPLEMENTED"}
        # Rows come newest first; sequence numbers runs in the order they happened (1 = first).
        for position, (fingerprint, raw_response) in enumerate(rows):
            response = unseal_json(raw_response, f"fingerprints/{fingerprint}")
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
        with self.sql.transaction() as db:
            row = db.one("SELECT claim, evaluation, batch_id FROM claims WHERE claim_id = ?", (claim_id,))
        if row is None:
            raise ApiProblem(404, "claim_not_found", "Claim not found in accumulated ingested claims")
        return {"batch_id": row[2], "claim": unseal_json(row[0], f"claims/{claim_id}/claim"),
                "evaluation": unseal_json(row[1], f"claims/{claim_id}/evaluation")}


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
    # Claims a reviewer can act on now: not decided, not waiting for the clinic.
    REVIEWABLE_STATES = frozenset({"PENDING_REVIEW", "INFORMATION_RECEIVED"})
    LEGACY_STATES = {"REVALIDATION_REQUIRED": "PENDING_REVIEW"}

    def __init__(self, target: Path | str,
                 on_saved: Callable[[Any, str, str | None, str, dict[str, Any]], None] | None = None):
        self.sql = Sql(target)
        self.sql.create_sqlite_tables(WORKFLOW_SQLITE_SCHEMA)
        self.lock = WorkflowLock(self.sql)
        # Called with (db, claim_id, previous state, state, record) in the save's own transaction,
        # on PostgreSQL: the workflow's live events (api_app/realtime/queue.py).
        self.on_saved = on_saved

    def get(self, claim_id: str) -> dict[str, Any]:
        row = self.sql.query_one("SELECT state, record FROM claim_workflow WHERE claim_id = ?", (claim_id,))
        if not row:
            return {"claim_id": claim_id, "workflow_state": "PENDING_REVIEW", "history": [], "requests": [], "responses": [], "evaluation_history": []}
        # Sealed like the claims (keys.vault): reasons, notes, messages and edited claims are encrypted at rest.
        record = unseal_json(row[1], f"workflow/{claim_id}")
        state = self.LEGACY_STATES.get(row[0], row[0])
        record.setdefault("history", [])
        record.setdefault("requests", [])
        record.setdefault("responses", [])
        record.setdefault("evaluation_history", [])
        return {**record, "claim_id": claim_id, "workflow_state": state}

    def save(self, claim_id: str, state: str, record: dict[str, Any]) -> None:
        with self.sql.transaction() as db:
            publishing = self.on_saved is not None and self.sql.postgres
            before = db.one("SELECT state FROM claim_workflow WHERE claim_id = ?", (claim_id,)) if publishing else None
            db.execute(
                "INSERT INTO claim_workflow (claim_id, state, record) VALUES (?, ?, ?) "
                "ON CONFLICT (claim_id) DO UPDATE SET state = excluded.state, record = excluded.record",
                (claim_id, state, seal_json(record, f"workflow/{claim_id}")),
            )
            if publishing:
                previous = self.LEGACY_STATES.get(before[0], before[0]) if before else "PENDING_REVIEW"
                self.on_saved(db, claim_id, previous, state, record)


def _serialize_workflow_update(method):
    @wraps(method)
    def serialized(self, *args, **kwargs):
        with self.store.lock:
            return method(self, *args, **kwargs)
    return serialized


class ReviewWorkflowService:
    """Claim level state machine. Identity comes from a server configured bearer token."""
    def __init__(self, store, audit_logger: AuditLogger, get_claim, evaluate_claim=None, current_rules_version=None):
        # A ready store (the app passes PostgreSQL with its read cache), or where to keep one.
        self.store = ReviewWorkflowStore(store) if isinstance(store, (str, Path)) else store
        self.audit_logger = audit_logger
        self.get_claim = get_claim
        self.evaluate_claim = evaluate_claim
        self.current_rules_version = current_rules_version
        # Counts edits that made a finding pass, and approvals of them (learning.service); set by the app.
        self.learning = None

    @staticmethod
    def claim_sha256(claim: dict[str, Any]) -> str:
        canonical = json.dumps(claim, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def state(self, claim_id: str) -> dict[str, Any]:
        claim_pack = self.get_claim(claim_id)
        record = self.store.get(claim_id)
        approval = record.get("approval")
        if record["workflow_state"] == "READY_TO_SUBMIT" and approval:
            # An approval covers the exact claim and rules it was given under; say whether both still hold.
            claim = record.get("modified_claim", claim_pack.get("claim"))
            record["approval"] = {
                **approval,
                "claim_unchanged": claim is not None and self.claim_sha256(claim) == approval.get("claim_sha256"),
                "rules_unchanged": self.current_rules_version is None
                or self.current_rules_version() == approval.get("rules_version"),
            }
        return record

    def _approval_stale_reason(self, claim_id: str, record: dict[str, Any]) -> str | None:
        """Why an approval no longer covers this claim (review E1), or None while it still does."""
        approval = record.get("approval")
        if record["workflow_state"] != "READY_TO_SUBMIT" or not approval:
            return None
        claim = record.get("modified_claim")
        if claim is None:
            try:
                claim = self.get_claim(claim_id).get("claim")
            except ApiProblem as error:
                if error.status_code != 404:
                    raise
        if claim is None or self.claim_sha256(claim) != approval.get("claim_sha256"):
            return "claim_changed"
        if self.current_rules_version is not None and self.current_rules_version() != approval.get("rules_version"):
            return "rules_changed"
        return None

    def _refuse_stale_approval(self, claim_id: str, actor: str, record: dict[str, Any], reason: str):
        """Move the claim back to review, audited, then refuse what was asked (409 approval_stale)."""
        self._commit(claim_id, "PENDING_REVIEW", actor, "approval_stale", {"stale_because": reason}, record)
        message = ("The claim changed after it was approved" if reason == "claim_changed"
                   else "The rules changed after this claim was approved")
        raise ApiProblem(409, "approval_stale", message + ". It is back in review: check it and approve it again.")

    @_serialize_workflow_update
    def submission_check(self, claim_id: str, actor: str) -> dict[str, Any]:
        """The step before any submission or export: the claim must be approved, and the approval must
        still cover this exact claim under these exact rules (review E1)."""
        self.get_claim(claim_id)
        record = self.store.get(claim_id)
        if record["workflow_state"] != "READY_TO_SUBMIT":
            raise ApiProblem(409, "not_approved", "Only an approved claim can be submitted.")
        reason = self._approval_stale_reason(claim_id, record)
        if reason:
            self._refuse_stale_approval(claim_id, actor, record, reason)
        return {"claim_id": claim_id, "ready": True, **{k: record["approval"].get(k) for k in ("claim_sha256", "rules_version")}}

    def guard_upload(self, claims: list[dict[str, Any]], stored_claims: dict[str, dict[str, Any]], save, actor: str):
        """Store an upload (save()) unless it changes a claim a reviewer has already acted on.

        A changed claim is accepted only while it is pending review with no reviewer edits; its
        stale re-evaluation is dropped and the replacement is audited under the uploader's name.
        Runs under the workflow lock, so an approval and an upload cannot interleave."""
        with self.store.lock:
            changed, locked = [], []
            for claim in claims:
                claim_id = claim["claim_id"]
                record = self.store.get(claim_id)
                stored = stored_claims.get(claim_id)
                if stored is None and record.get("history"):
                    try:  # a workflow on a claim that was never uploaded (the development set)
                        stored = self.get_claim(claim_id).get("claim")
                    except ApiProblem as error:
                        if error.status_code != 404:
                            raise
                if stored == claim or (stored is None and not record.get("history")):
                    continue
                if record["workflow_state"] != "PENDING_REVIEW" or "modified_claim" in record:
                    locked.append(claim_id)
                else:
                    changed.append((claim_id, stored, claim, record))
            if locked:
                shown = ", ".join(locked[:20]) + (f" and {len(locked) - 20} more" if len(locked) > 20 else "")
                raise ApiProblem(409, "claim_under_review",
                                 "These claims were already reviewed or edited, so an upload cannot replace them: " + shown)
            if changed:
                entries = self.audit_logger.log_batch([
                    ("claim_replaced", claim_id, actor, {
                        "previous_state": record["workflow_state"],
                        "before_sha256": self.claim_sha256(stored) if stored is not None else None,
                        "after_sha256": self.claim_sha256(claim),
                    })
                    for claim_id, stored, claim, record in changed
                ])
            response = save()
            for (claim_id, _stored, _claim, record), entry in zip(changed, entries if changed else []):
                if not record.get("history") and "latest_evaluation" not in record:
                    continue  # no workflow yet: nothing stale to clear
                record.pop("latest_evaluation", None)
                record.setdefault("history", []).append({
                    "event_type": "claim_replaced", "actor": actor, "timestamp": entry.timestamp,
                    "previous_state": record["workflow_state"], "new_state": "PENDING_REVIEW",
                })
                self.store.save(claim_id, "PENDING_REVIEW", record)
            return response

    def _commit(self, claim_id: str, state: str, actor: str, event: str, payload: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
        before = record.get("workflow_state", "PENDING_REVIEW")
        withdrawn_fixes = []
        if state != "READY_TO_SUBMIT":
            record.pop("approval", None)
            withdrawn_fixes = record.pop("approval_fixes", None) or []
        audit_payload = dict(payload)
        if audit_payload.get("reason"):
            audit_payload["reason_hash"] = keyed_hash("reason", str(audit_payload.pop("reason")))
        if audit_payload.get("justification"):
            audit_payload["justification_hash"] = keyed_hash("justification", str(audit_payload.pop("justification")))
        if audit_payload.get("notes"):
            audit_payload["notes_hash"] = keyed_hash("notes", str(audit_payload.pop("notes")))
        timestamp_entry = self.audit_logger.log(event, claim_id, actor, {**audit_payload, "previous_state": before, "new_state": state})
        record["workflow_state"] = state
        record.setdefault("history", []).append({"event_type": event, "actor": actor, "timestamp": timestamp_entry.timestamp, "previous_state": before, "new_state": state, **payload})
        self.store.save(claim_id, state, record)
        if withdrawn_fixes and self.learning is not None:  # the approval that confirmed these fixes is gone
            self.learning.count_fixes(withdrawn_fixes, approved=-1)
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
            # What this approval covers: this exact claim, under these rules.
            approval = {"claim_sha256": self.claim_sha256(current_claim) if current_claim else None,
                        "rules_version": self.current_rules_version() if self.current_rules_version else None}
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
            record["approval"] = approval
            # Edits still in force that made a finding pass: this approval confirms them as fixes.
            fixes = [fix for override in record.get("overrides", []) if not override.get("undone")
                     for fix in override.get("fixes", [])]
            if fixes:
                record["approval_fixes"] = fixes
            outcome = self._commit(claim_id, state, actor, event,
                                   {"decision": decision, "reason": reason, "notes": notes, **approval}, record)
            if fixes and self.learning is not None:
                self.learning.count_fixes(fixes, approved=1)
            return outcome
        return self._commit(claim_id, state, actor, event, {"decision": decision, "reason": reason, "notes": notes}, record)

    @_serialize_workflow_update
    def undo_last_action(self, claim_id: str, actor: str) -> dict[str, Any]:
        claim_pack = self.get_claim(claim_id)
        record = self.store.get(claim_id)
        stale = self._approval_stale_reason(claim_id, record)
        if stale:  # a later transition on an approval that no longer holds (E1)
            self._refuse_stale_approval(claim_id, actor, record, stale)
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
        if event == "claim_override" and self.learning is not None:
            self.learning.count_fixes(override.get("fixes", []), fixed=-1)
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
        return self._commit(claim_id, "WAITING_FOR_INFORMATION", actor, "information_request_created", {"request_id": item["request_id"], "recipient_reference_hash": keyed_hash("recipient", item["recipient_reference"]), "message_hash": keyed_hash("message", item["message"]), "delivery_status": item["delivery_status"]}, record)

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
        return self._commit(claim_id, "INFORMATION_RECEIVED", actor, "physician_response_recorded", {"request_id": response["request_id"], "sender_reference_hash": keyed_hash("sender", response["sender"] or ""), "response_hash": keyed_hash("response", response["response"])}, record)

    @_serialize_workflow_update
    def override(self, claim_id: str, actor: str, modified_claim: dict[str, Any], justification: str) -> dict[str, Any]:
        claim_pack = self.get_claim(claim_id)
        source = claim_pack["claim"]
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
        # Which findings this edit made pass, with the field paths it changed (paths only, no values).
        fixes = self.learning.fixes_from_edit(
            before_claim, modified_claim, record.get("latest_evaluation", claim_pack.get("evaluation", [])), results,
        ) if self.learning is not None else []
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
            "fixes": fixes,
        }]
        record["modified_claim"] = modified_claim
        record["latest_evaluation"] = results
        record.pop("rejection", None)
        record.setdefault("evaluation_history", []).append({"created_at": datetime.now(timezone.utc).isoformat(), "actor": actor, "source": "override", "results": results})
        outcome = self._commit(claim_id, "PENDING_REVIEW", actor, "claim_override", {"changed_fields": sorted(changes), "justification": justification, "before_after_hash": keyed_hash("override", json.dumps(changes, sort_keys=True, default=str)), "finding_count": len(results)}, record)
        if fixes:
            self.learning.count_fixes(fixes, fixed=1)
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
        outcome = self._commit(claim_id, state, actor, "claim_revalidated", {"finding_count": len(results), "results_hash": keyed_hash("results", json.dumps(results, sort_keys=True, default=str))}, record)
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
        # The review workflow, when the app has one: it refuses uploads that would change a
        # claim a reviewer already acted on, and audits every replacement.
        self.workflow: "ReviewWorkflowService | None" = None

    def cache_key(self, fingerprint: str) -> str:
        """The ingestion cache's key for an upload: its source, the rules version and its content hash."""
        source, _, content = fingerprint.partition(":")
        return f"{source}:{rules_version(self.claims_service.rules_config)}:{content}"

    @staticmethod
    def upload_fingerprint(kind: str, request: dict[str, Any]) -> str:
        """The same content hash as the synchronous endpoints use, as "<kind>:<sha256>"."""
        if kind == "csv":
            content = json.dumps(request["files"], sort_keys=True)
        elif kind == "fhir":
            content = f"{request.get('sidecar_split') or ''}:{request['text']}"
        else:
            content = request["text"]
        return f"{kind}:{hashlib.sha256(content.encode('utf-8')).hexdigest()}"

    def _cached_or_store(self, fingerprint: str, build_response, actor: str = "system"):
        # An identical upload is answered from the cache only under the same rules: after a rule
        # or reference-data change it is evaluated again. "source:" stays first (runs() reads it).
        fingerprint = self.cache_key(fingerprint)
        cached = self.store.get_cached(fingerprint)
        if cached is not None:
            return cached
        response = build_response()
        if self.workflow is None:
            return self.store.save(fingerprint, response)
        return self.workflow.guard_upload(
            response["claims"], self.store.stored_claims([claim["claim_id"] for claim in response["claims"]]),
            lambda: self.store.save(fingerprint, response), actor
        )

    def _evaluate_imports(
        self,
        records: list[Any],
        rejected: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
        if len(records) > MAX_CLAIMS_PER_UPLOAD:
            raise ApiProblem(413, "too_many_claims",
                             f"One upload may hold at most {MAX_CLAIMS_PER_UPLOAD} claims; this one holds {len(records)}. Split it.")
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

        progress = ingest_progress.get()
        if progress is None:
            evaluated = self.claims_service.evaluate_many(accepted) if accepted else []
        else:
            # A background job reports each record as it is decided: the same evaluation (each claim
            # is evaluated on its own), audited chunk by chunk instead of in one batch.
            progress("total", None, len(accepted) + len(rejected))
            for item in rejected:
                progress("rejected", item.get("index"), item.get("reason"))
            evaluated = []
            for start in range(0, len(accepted), PROGRESS_CHUNK):
                chunk = self.claims_service.evaluate_many(accepted[start:start + PROGRESS_CHUNK])
                evaluated.extend(chunk)
                for row in chunk:
                    progress("accepted", row["claim_id"], row["results"])
        results = {row["claim_id"]: row["results"] for row in evaluated}
        return accepted, results, rejected

    def ingest(self, kind: str, request: dict[str, Any], actor: str = "system") -> dict[str, Any]:
        """One upload of any kind, as its synchronous endpoint runs it (used by background jobs)."""
        if kind == "csv":
            return self.ingest_csv(request["files"], actor)
        if kind == "fhir":
            return self.ingest_fhir(request["text"], request.get("sidecar_split"), actor)
        return self.ingest_jsonl(request["text"], actor)

    def ingest_jsonl(self, text: str, actor: str = "system") -> dict[str, Any]:
        fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return self._cached_or_store(f"jsonl:{fingerprint}", lambda: self._ingest_jsonl(text), actor)

    def _ingest_jsonl(self, text: str) -> dict[str, Any]:
        records, rejected = _decode_records(text)
        claims, evaluations, rejected = self._evaluate_imports(records, rejected)
        return {"claims": claims, "evaluations": evaluations, "rejected": rejected}

    def ingest_csv(self, files: dict[str, str], actor: str = "system") -> dict[str, Any]:
        fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()
        return self._cached_or_store(f"csv:{fingerprint}", lambda: self._ingest_csv(files), actor)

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

    def ingest_fhir(self, text: str, sidecar_split: str | None = None, actor: str = "system") -> dict[str, Any]:
        fingerprint = hashlib.sha256(f"{sidecar_split or ''}:{text}".encode("utf-8")).hexdigest()
        return self._cached_or_store(
            f"fhir:{fingerprint}", lambda: self._ingest_fhir(text, sidecar_split), actor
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


def _endpoint_allowed(base_url: str | None) -> bool:
    """False for a model endpoint off the allowlist (review E6): the engine's own text is used."""
    try:
        check_base_url(base_url)
        return True
    except EndpointNotAllowed:
        return False


class ExplanationService:
    def __init__(self, claims_service: ClaimService, audit_logger: AuditLogger):
        self.claims_service = claims_service
        self.audit_logger = audit_logger
        # Tests put a scripted model here: (timeout_seconds) -> (provider, label). None: the
        # configured OpenAI-compatible endpoint, when there is one and it is allowed.
        self.provider_factory: Callable[[float], tuple[Any, str]] | None = None

    @property
    def rules(self) -> dict[str, dict[str, Any]]:
        """The rules in force, read from the claim service so a reload, or the first load after
        a start during a database outage, is seen here too."""
        return {rule["rule_id"]: rule for rule in self.claims_service.rules_config["rules"]}

    def model_provider(self, timeout_seconds: float = EXPLANATION_TIMEOUT_SECONDS) -> tuple[Any, str]:
        """(provider, label) for the configured model, or (None, "engine") when there is none."""
        if self.provider_factory is not None:
            return self.provider_factory(timeout_seconds)
        if os.environ.get("OPENAI_API_KEY") and _endpoint_allowed(os.environ.get("OPENAI_BASE_URL") or None):
            model_name = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
            provider = OpenAIExplanationProvider(
                OpenAI(base_url=os.environ.get("OPENAI_BASE_URL") or None, timeout=timeout_seconds, max_retries=0),
                model_name=model_name,
                timeout_seconds=timeout_seconds,
            )
            return provider, model_name
        return None, "engine"

    def record(self, claim: dict[str, Any], rule_id: str, finding: dict[str, Any], explanation: dict[str, Any],
               provider_label: str, source: str, fallback_used: bool) -> dict[str, Any]:
        """Audit one explanation as explain() does (audit-before-apply: raises 503 when the audit
        log cannot record it). Returns its quality assessment."""
        finding_hash = keyed_hash(
            "finding", json.dumps(finding, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        )
        deciding = deciding_paths(claim, rule_id, self.claims_service.rules_config)
        quality = assess({**finding, "decisive_evidence_paths": deciding} if deciding else finding, explanation, source)
        try:
            self.audit_logger.log_ai_decision(
                claim["claim_id"], rule_id, provider_label, finding_hash, fallback_used,
                explanation=explanation.get("explanation"), assessment=quality
            )
        except AuditWriteError as error:
            raise ApiProblem(503, "audit_unavailable", "Could not safely record the explanation") from error
        return quality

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
        else:
            # One attempt, no retries. Hosted models can queue a request for half a minute before
            # answering (measured 3 s to over 60 s), so the attempt gets 40 s before the engine's
            # text is used instead; the page shows the engine's text meanwhile once it is slow.
            provider, provider_label = self.model_provider(EXPLANATION_TIMEOUT_SECONDS)
            if provider is not None:
                source = "llm" if needs_review else "skipped"
            else:  # no model configured: the engine's own text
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

        # Grounding is measured on the values that decided the result, when the engine read any.
        quality = self.record(claim, rule_id, finding, explanation, provider_label, source, fallback_used)
        # The result this explanation is about, from the rules running now: a page showing an
        # older stored result can tell that the rules changed since the claim was checked.
        explained = {"status": finding["status"], "evidence": finding["evidence"]}
        return {**explanation, "provider": provider_label, "fallback_used": fallback_used, "assessment": quality,
                "finding": explained}


# What GET /api/v1/audit/events shows of each event's payload: ids, statuses, counts and hashes, never
# a reason, note, message or document text (those are stored as keyed hashes). The live audit tail
# (api_app/realtime/audit_tail.py) announces events by index and the page fetches them here.
AUDIT_PUBLIC_FIELDS = {
    "rule_execution": ("evaluation_id", "rule_id", "rule_version", "status", "severity", "requires_human_review", "confidence", "confidence_kind", "method"),
    "ai_decision": ("rule_id", "provider", "fallback_used", "explanation_recorded", "finding_hash", "assessment"),
    "human_decision": ("rule_id", "action", "original_status", "decision_timestamp", "expected_status", "reason_category"),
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
    # Learning from reviewer overrides (docs/LEARNING.md): ids, categories and counts
    # Blobby's welcome tour finished or skipped (claim_id is "account"): a version and an outcome
    "onboarding_tour_finished": ("tour_version", "outcome"),
    "learning_proposal_created": ("proposal_id", "rule_version", "kind", "reason_category", "status_given",
                                  "expected_status", "support", "reviewers", "lower_bound"),
    "learning_proposal_drafting": ("proposal_id", "draft_id", "examples"),
    "learning_proposal_accepted": ("proposal_id", "draft_id"),
    "learning_proposal_rejected": ("proposal_id", "draft_id"),
    "learning_proposal_superseded": ("proposal_id", "draft_id"),
    # Supporting-evidence retrieval: ids and hashes only, never document text
    "evidence_document_added": ("document_id", "attachment_id", "document_sha256", "page_count", "method"),
    "evidence_document_removed": ("document_id", "attachment_id", "document_sha256", "page_count", "method"),
    "evidence_retrieval": ("rule_id", "query_sha256", "retriever", "result_count", "passage_ids", "document_ids", "advisory"),
}


def project_audit_entry(entry) -> dict[str, Any]:
    """One audit event as GET /api/v1/audit/events returns it: no prev_hash, an allowlisted payload."""
    fields = AUDIT_PUBLIC_FIELDS.get(entry.event_type, ())
    payload = {key: entry.payload[key] for key in fields if key in entry.payload}
    if entry.event_type in ("human_decision", "claim_decision"):
        payload["reason_recorded"] = bool(entry.payload.get("reason_hash"))
    return {
        "index": entry.index,
        "timestamp": entry.timestamp,
        "event_type": entry.event_type,
        "claim_id": entry.claim_id,
        "actor": entry.actor,
        "payload": payload,
        "entry_hash": entry.entry_hash,
    }


class AuditService:
    def __init__(self, audit_path: Path | None, audit_logger: AuditLogger | None = None):
        # Reads go to the logger's own store (PostgreSQL in the app); a path is only for a
        # standalone JSONL ledger.
        self.logger = audit_logger or AuditLogger(AuditStore(audit_path))
        self.store = self.logger.store
        self.stamps_check = None  # set by the app when it signs epoch stamps (audit.epochs)
        # Called with each verify() result (the live audit tail announces it); never fails a check.
        self.verified_listeners: list[Callable[[dict[str, Any]], None]] = []

    def verify(self) -> dict[str, Any]:
        result = self._verify()
        for listener in self.verified_listeners:
            try:
                listener(result)
            except Exception:  # a listener never changes what the check found
                pass
        return result

    def _verify(self) -> dict[str, Any]:
        # The logger's full check runs under the write lock, so an event written meanwhile is never
        # mistaken for tampering; a real failure there also refuses every later write.
        try:
            result = self.logger.verify_full()
        except (OSError, DatabaseUnavailable):
            return {"status": "unavailable", "valid": None, "chain_valid": None, "first_broken_index": None}
        if result["valid"] is False:
            chain_valid = result["events"] is not None and result["first_broken_index"] is None
            return {"status": "invalid", "valid": False, "chain_valid": chain_valid,
                    "first_broken_index": result["first_broken_index"]}
        stamps = self.stamps_check() if self.stamps_check is not None else None
        if stamps is not None and not stamps["valid"]:
            self.logger.mark_untrusted("audit stamps do not verify: " + "; ".join(stamps["problems"][:3]))
            return {"status": "invalid", "valid": False, "chain_valid": True, "first_broken_index": None, "stamps": stamps}
        extra = {"stamps": stamps} if stamps is not None else {}
        if result["valid"] is None or not self.logger.checkpoint.enabled:
            return {"status": "unavailable", "valid": None, "chain_valid": True, "first_broken_index": None, **extra}
        return {"status": "verified", "valid": True, "chain_valid": True, "first_broken_index": None, **extra}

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

    def recent_events(self, limit: int, after: int | None = None) -> dict[str, Any]:
        """The newest `limit` events, newest first, as project_audit_entry shows them; with `after`,
        only those with a higher index (the live audit tail fetches what an event announced)."""
        try:
            entries = self.store.last_entries(limit)
            # Indexes run 0, 1, 2... (checked when the log is opened): the newest index gives the total.
            total = entries[-1].index + 1 if entries else 0
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ApiProblem(503, "audit_integrity_error", "Audit history could not be read") from error
        recent = [project_audit_entry(entry) for entry in reversed(entries)
                  if after is None or entry.index > after]
        return {"total_count": total, "events": recent}
