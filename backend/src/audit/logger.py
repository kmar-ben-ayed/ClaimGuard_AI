import threading
from datetime import datetime, timezone
import hashlib
from typing import Any

import psycopg

from db.connection import DatabaseUnavailable

from .chain import GENESIS_HASH, compute_hash, verify_chain
from .models import AuditEntry
from .store import AuditStore
from .checkpoint import CheckpointError


class AuditWriteError(RuntimeError):
    """Raised when an event cannot be safely persisted to the audit chain."""


class AuditIntegrityError(AuditWriteError):
    """Raised when the existing audit history is invalid."""


class AuditLogger:
    def __init__(self, store: AuditStore, *, require_checkpoint: bool = False):
        self.store = store
        # The JSONL store signs its head in a separate file; the PostgreSQL store in audit.anchors.
        self.checkpoint = store.checkpoint()
        self.require_checkpoint = require_checkpoint
        self._lock = threading.Lock()
        self._last_entry = None
        self._verified = False
        try:
            self._verify_on_open()
        except DatabaseUnavailable:
            # PostgreSQL is down at startup. Nothing can be written until it is back, and the
            # first write then verifies the whole chain exactly as opening would have.
            pass

    @property
    def verified(self) -> bool:
        """False only while a store that was unreachable at startup has not been checked yet."""
        return self._verified

    def _verify_on_open(self) -> None:
        with self.store.locked():
            try:
                entries = self.store.all_entries()
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise AuditIntegrityError("Existing audit ledger contains unreadable or malformed records") from exc
            self._assert_trusted(entries, allow_initialization=True)
            self._last_entry = entries[-1] if entries else None
            self._verified = True

    def _assert_trusted(self, entries: list[AuditEntry], *, allow_initialization: bool = False) -> None:
        valid, broken_index = verify_chain(entries)
        if not valid:
            raise AuditIntegrityError(f"Existing audit chain is invalid at index {broken_index}")
        if self.require_checkpoint and not self.checkpoint.enabled:
            raise AuditIntegrityError(f"Set {self.checkpoint.KEY_ENV} to enable the required independent audit checkpoint")
        if self.checkpoint.enabled:
            head = entries[-1].entry_hash if entries else GENESIS_HASH
            checkpoint_status = self.checkpoint.check(len(entries), head)
            if checkpoint_status == "invalid":
                raise AuditIntegrityError("Audit checkpoint does not match the ledger or its signature is invalid")
            if checkpoint_status == "unavailable":
                if allow_initialization and not entries and self.checkpoint.initialize_empty():
                    self.checkpoint.write(0, GENESIS_HASH)
                else:
                    raise AuditIntegrityError("Audit checkpoint is missing or unavailable; refusing to trust or extend the ledger")

    def log(self, event_type: str, claim_id: str, actor: str, payload: dict[str, Any]) -> AuditEntry:
        return self.log_batch([(event_type, claim_id, actor, payload)])[0]

    def log_batch(
        self,
        events: list[tuple[str, str, str, dict[str, Any]]],
    ) -> list[AuditEntry]:
        if not events:
            return []
        with self._lock:
            try:
                with self.store.locked():
                    # Re-read and verify the complete history on every append. File size and a
                    # tail hash cannot detect same-size edits or a reconstructed chain.
                    try:
                        entries = self.store.all_entries()
                    except (ValueError, TypeError, KeyError) as exc:
                        raise AuditIntegrityError("Audit ledger contains unreadable or malformed records") from exc
                    self._assert_trusted(entries, allow_initialization=not self._verified)
                    self._verified = True
                    if self._last_entry is not None and (
                        len(entries) <= self._last_entry.index
                        or entries[self._last_entry.index].entry_hash != self._last_entry.entry_hash
                    ):
                        raise AuditIntegrityError("Audit history changed or was truncated since this logger last verified it")
                    self._last_entry = entries[-1] if entries else None
                    previous = self._last_entry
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
                    self.store.append_many(new_entries)
                    final_entries = entries + new_entries
                    self.checkpoint.write(len(final_entries), final_entries[-1].entry_hash)
            except (OSError, ValueError, TypeError, KeyError, psycopg.Error) as exc:  # psycopg: e.g. the chain trigger refused
                raise AuditWriteError("Could not persist audit events") from exc
            except CheckpointError as exc:
                raise AuditWriteError("Audit events were written but checkpoint update failed; further writes are blocked") from exc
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

    def log_claim_decision(self, claim_id: str, decision: dict[str, Any]) -> AuditEntry:
        reason = decision.get("reason", "")
        payload = {
            "decision": decision["decision"],
            "decision_timestamp": (
                decision["created_at"].isoformat()
                if hasattr(decision["created_at"], "isoformat")
                else str(decision["created_at"])
            ),
            "reason_hash": hashlib.sha256(reason.encode("utf-8")).hexdigest() if reason else None,
        }
        return self.log("claim_decision", claim_id, decision["actor"], payload)

    def log_ai_decision(
        self,
        claim_id: str,
        rule_id: str,
        provider: str,
        finding_hash: str,
        fallback_used: bool,
        explanation: str | None = None,
        assessment: dict[str, Any] | None = None,
    ) -> AuditEntry:
        payload = {
            "rule_id": rule_id,
            "provider": provider,
            "finding_hash": finding_hash,
            "fallback_used": fallback_used,
            "explanation_recorded": explanation is not None,
        }
        if assessment:
            payload["assessment"] = {
                k: assessment.get(k) for k in
                ("explanation_source", "evidence_completeness", "explanation_grounding",
                "review_priority", "escalate", "escalation_reasons")
            }
        return self.log("ai_decision", claim_id, "ai", payload)
