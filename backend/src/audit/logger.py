import threading
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
from typing import Any

from sqlalchemy import Connection

from .chain import GENESIS_HASH, compute_hash, verify_chain
from .models import AuditEntry
from .store import AuditStoreProtocol


class AuditWriteError(RuntimeError):
    """Raised when an event cannot be safely persisted to the audit chain."""


class AuditIntegrityError(AuditWriteError):
    """Raised when the existing audit history is invalid."""


class AuditLogger:
    def __init__(self, store: AuditStoreProtocol):
        self.store = store
        self._lock = threading.Lock()
        entries = self.store.all_entries()
        valid, broken_index = verify_chain(entries)
        if not valid:
            raise AuditIntegrityError(f"Existing audit chain is invalid at index {broken_index}")
        self._last_entry = entries[-1] if entries else None

    def log(
        self,
        event_type: str,
        claim_id: str,
        actor: str,
        payload: dict[str, Any],
        *,
        connection: Connection | None = None,
    ) -> AuditEntry:
        return self.log_batch(
            [(event_type, claim_id, actor, payload)],
            connection=connection,
        )[0]

    def log_batch(
        self,
        events: list[tuple[str, str, str, dict[str, Any]]],
        *,
        connection: Connection | None = None,
    ) -> list[AuditEntry]:
        if not events:
            return []
        with self._lock:
            transaction = (
                self.store.writer_transaction(connection=connection)
                if self.store.shared
                else nullcontext()
            )
            with transaction:
                previous = self.store.get_last_entry() if self.store.shared else self._last_entry
                new_entries = []
                for event_type, claim_id, actor, payload in events:
                    entry = AuditEntry(
                        index=previous.index + 1 if previous else 0,
                        timestamp=datetime.now(timezone.utc).isoformat(),
                        event_type=event_type,
                        claim_id=claim_id,
                        actor=actor,
                        payload=payload,
                        prev_hash=previous.entry_hash if previous else GENESIS_HASH,
                        entry_hash="",
                    )
                    entry.entry_hash = compute_hash(entry)
                    new_entries.append(entry)
                    previous = entry

                try:
                    self.store.append_many(new_entries)
                except OSError as exc:
                    raise AuditWriteError("Could not persist audit events") from exc
                self._last_entry = new_entries[-1]
                return new_entries

    def log_rule_executions(
        self,
        claim_id: str,
        evaluation_id: str,
        results: list[dict[str, Any]],
    ) -> list[AuditEntry]:
        events = []
        for result in results:
            summary = {
                "evaluation_id": evaluation_id,
                "rule_id": result["rule_id"],
                "rule_version": result["rule_version"],
                "status": result["status"],
                "severity": result["severity"],
                "requires_human_review": result["requires_human_review"],
                "confidence": result.get("confidence"),
                "confidence_kind": result.get("confidence_kind"),
                "method": result.get("method"),
            }
            events.append(("rule_execution", claim_id, "system", summary))
        return self.log_batch(events)

    def log_rule_execution(
        self,
        claim_id: str,
        rule_id: str,
        result: dict[str, Any],
        evaluation_id: str,
    ) -> AuditEntry:
        summary = {
            "evaluation_id": evaluation_id,
            "rule_id": rule_id,
            "rule_version": result["rule_version"],
            "status": result["status"],
            "severity": result["severity"],
            "requires_human_review": result["requires_human_review"],
            "confidence": result.get("confidence"),
            "confidence_kind": result.get("confidence_kind"),
            "method": result.get("method"),
        }
        return self.log("rule_execution", claim_id, "system", summary)

    def log_human_decision(self, decision: dict[str, Any]) -> AuditEntry:
        reason = decision.get("reason", "")
        reason_hash = hashlib.sha256(reason.encode("utf-8")).hexdigest() if reason else None
        payload = {
            "rule_id": decision["rule_id"],
            "action": decision["action"],
            "original_status": decision["original_status"],
            "decision_timestamp": (
                decision["created_at"].isoformat()
                if hasattr(decision["created_at"], "isoformat")
                else str(decision["created_at"])
            ),
            "reason_hash": reason_hash,
        }
        return self.log("human_decision", decision["claim_id"], decision["actor"], payload)

    def log_ai_decision(
        self,
        claim_id: str,
        rule_id: str,
        provider: str,
        finding_hash: str,
        fallback_used: bool,
        explanation: str | None = None,
        recommendation: str | None = None,
        assessment=None
    ) -> AuditEntry:
        payload = {
        "rule_id": rule_id, "provider": provider,
        "finding_hash": finding_hash, "fallback_used": fallback_used,
        }
        if explanation is not None:
            payload["explanation"] = explanation
        if recommendation is not None:
            payload["recommendation"] = recommendation
        if assessment:
            payload["assessment"] = {
                k: assessment.get(k) for k in
                ("explanation_source", "evidence_completeness", "explanation_grounding",
                "review_priority", "escalate", "escalation_reasons", "confidence", "confidence_kind")
            }
            payload["confidence"] = assessment.get("confidence")
            payload["confidence_kind"] = assessment.get("confidence_kind")
        return self.log("ai_decision", claim_id, "ai", payload)
