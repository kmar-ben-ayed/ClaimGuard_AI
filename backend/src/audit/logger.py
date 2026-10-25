import hashlib
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any

import psycopg

from db.connection import DatabaseUnavailable

from .chain import GENESIS_HASH, compute_hash, verify_chain, verify_segment
from .models import AuditEntry
from .store import AuditStore
from .checkpoint import CheckpointError
from keys.hashing import keyed_hash

log = logging.getLogger(__name__)


class AuditWriteError(RuntimeError):
    """Raised when an event cannot be safely persisted to the audit chain."""


class AuditIntegrityError(AuditWriteError):
    """Raised when the existing audit history is invalid."""


class AuditLogger:
    """Appends events to the hash chain, one writer at a time across every API process.

    An append checks only what changed since this logger last looked: the newest event must
    still be the one it verified (or extend it through events it then verifies), and the
    signed checkpoint must match. Opening checks the newest TAIL_CHECK events; the whole chain
    is checked by verify_full() (in the background after start, on a schedule, and on
    /audit/verify). Any check that finds the history invalid refuses every later write (fail
    closed). The database's own trigger also refuses an insert that does not extend the chain."""

    TAIL_CHECK = 256

    def __init__(self, store: AuditStore, *, require_checkpoint: bool = False):
        self.store = store
        # The JSONL store signs its head in a separate file; the PostgreSQL store in audit.anchors.
        self.checkpoint = store.checkpoint()
        self.require_checkpoint = require_checkpoint
        self._lock = threading.Lock()
        self._last_entry = None
        self._verified = False
        self._failure: str | None = None
        # Signs epoch stamps after each append (audit.epochs), when the app has a master key.
        self.signer = None
        # Called with (event_type, payload) after each written event, and with the reason when the
        # history is found invalid (api_app.alerts); a listener's failure never fails a write.
        self.listeners: list = []
        self.failure_listeners: list = []
        # Called with the list of entries each write appended, after it committed (the live audit
        # tail, api_app/realtime/audit_tail.py); a listener's failure never fails a write.
        self.append_listeners: list = []
        try:
            self._verify_on_open()
        except DatabaseUnavailable:
            # PostgreSQL is down at startup. Nothing can be written until it is back, and the
            # first write then checks the tail exactly as opening would have.
            pass

    @property
    def verified(self) -> bool:
        """False only while a store that was unreachable at startup has not been checked yet."""
        return self._verified

    @property
    def failure(self) -> str | None:
        """Why writes are refused, once a check has found the history invalid."""
        return self._failure

    def mark_untrusted(self, reason: str) -> None:
        """Refuse every later write: another check (the /audit/verify route) found the history invalid."""
        self._failure = reason
        self._notify(self.failure_listeners, reason)

    def _refuse(self, message: str) -> None:
        self._failure = message
        self._notify(self.failure_listeners, message)
        raise AuditIntegrityError(message)

    @staticmethod
    def _notify(listeners, *args) -> None:
        for listener in listeners:
            try:
                listener(*args)
            except Exception:
                log.exception("An audit listener failed")

    def _verify_on_open(self) -> None:
        with self.store.locked():
            self._verify_tail(allow_initialization=True)

    def _verify_tail(self, *, allow_initialization: bool = False) -> None:
        """Check the newest events and the checkpoint. Call with the store locked."""
        try:
            tail = self.store.last_entries(self.TAIL_CHECK + 1)
        except (OSError, ValueError, TypeError, KeyError):
            self._refuse("Existing audit ledger contains unreadable or malformed records")
        if tail and tail[0].index > 0:
            anchor, segment = tail[0], tail[1:]  # the oldest one read only anchors the rest
            if compute_hash(anchor) != anchor.entry_hash:
                self._refuse(f"Existing audit chain is invalid at index {anchor.index}")
            valid, broken_index = verify_segment(segment, anchor.index + 1, anchor.entry_hash)
        else:
            valid, broken_index = verify_chain(tail)
        if not valid:
            self._refuse(f"Existing audit chain is invalid at index {broken_index}")
        self._assert_checkpoint(tail[-1] if tail else None, allow_initialization=allow_initialization)
        self._last_entry = tail[-1] if tail else None
        self._verified = True

    def _assert_checkpoint(self, head: AuditEntry | None, *, allow_initialization: bool = False) -> None:
        if self.require_checkpoint and not self.checkpoint.enabled:
            raise AuditIntegrityError(f"Set {self.checkpoint.KEY_ENV} to enable the required independent audit checkpoint")
        if self.checkpoint.enabled:
            count = head.index + 1 if head else 0
            checkpoint_status = self.checkpoint.check(count, head.entry_hash if head else GENESIS_HASH)
            if checkpoint_status == "invalid":
                self._refuse("Audit checkpoint does not match the ledger or its signature is invalid")
            if checkpoint_status == "unavailable":
                if allow_initialization and head is None and self.checkpoint.initialize_empty():
                    self.checkpoint.write(0, GENESIS_HASH)
                else:
                    raise AuditIntegrityError("Audit checkpoint is missing or unavailable; refusing to trust or extend the ledger")

    def _catch_up(self) -> None:
        """Move the verified head up to the store's newest event. Call with the store locked."""
        known = self._last_entry
        head = self.store.get_last_entry()
        if known is None:
            if head is not None:  # another process wrote the first events
                valid, broken_index = verify_chain(self.store.last_entries(head.index + 1))
                if not valid:
                    self._refuse(f"Existing audit chain is invalid at index {broken_index}")
        elif head is None or head.index < known.index or (
            head.index == known.index and head.entry_hash != known.entry_hash
        ):
            self._refuse("Audit history changed or was truncated since this logger last verified it")
        elif head.index > known.index:  # another process appended: check only what it added
            newer = self.store.last_entries(head.index - known.index + 1)
            if newer[0].index != known.index or newer[0].entry_hash != known.entry_hash:
                self._refuse("Audit history changed or was truncated since this logger last verified it")
            valid, broken_index = verify_segment(newer[1:], known.index + 1, known.entry_hash)
            if not valid:
                self._refuse(f"Existing audit chain is invalid at index {broken_index}")
        self._last_entry = head

    def verify_full(self) -> dict[str, Any]:
        """Check every event and the checkpoint. Finding them invalid refuses later writes."""
        with self._lock:
            with self.store.locked():
                try:
                    entries = self.store.all_entries()
                except (ValueError, TypeError, KeyError):
                    self._failure = "Audit ledger contains unreadable or malformed records"
                    return {"valid": False, "first_broken_index": None, "events": None, "reason": self._failure}
                valid, broken_index = verify_chain(entries)
                if not valid:
                    self._failure = f"Existing audit chain is invalid at index {broken_index}"
                    return {"valid": False, "first_broken_index": broken_index, "events": len(entries), "reason": self._failure}
                try:
                    self._assert_checkpoint(entries[-1] if entries else None)
                except AuditIntegrityError as error:
                    # Invalid (a forged head) refuses writes; missing or not configured is no proof of tampering.
                    valid = False if self._failure else None
                    return {"valid": valid, "first_broken_index": None, "events": len(entries), "reason": str(error)}
                self._last_entry = entries[-1] if entries else None
                self._verified = True
                return {"valid": True, "first_broken_index": None, "events": len(entries)}

    def log(self, event_type: str, claim_id: str, actor: str, payload: dict[str, Any]) -> AuditEntry:
        return self.log_batch([(event_type, claim_id, actor, payload)])[0]

    def log_batch(
        self,
        events: list[tuple[str, str, str, dict[str, Any]]],
    ) -> list[AuditEntry]:
        if not events:
            return []
        with self._lock:
            if self._failure is not None:
                raise AuditIntegrityError(f"Audit writes are refused: {self._failure}")
            try:
                with self.store.locked():
                    if not self._verified:
                        self._verify_tail()
                    self._catch_up()
                    self._assert_checkpoint(self._last_entry)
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
                    self.checkpoint.write(new_entries[-1].index + 1, new_entries[-1].entry_hash)
                    if self.signer is not None:  # in the same transaction: no event without its stamps
                        self.signer.after_append()
            except (OSError, ValueError, TypeError, KeyError, psycopg.Error) as exc:  # psycopg: e.g. the chain trigger refused
                raise AuditWriteError("Could not persist audit events") from exc
            except CheckpointError as exc:
                raise AuditWriteError("Audit events were written but checkpoint update failed; further writes are blocked") from exc
            self._last_entry = new_entries[-1]
        for entry in new_entries:
            self._notify(self.listeners, entry.event_type, entry.payload)
        self._notify(self.append_listeners, list(new_entries))
        return new_entries

    def log_human_decision(self, decision: dict[str, Any]) -> AuditEntry:
        reason = decision.get("reason", "")
        reason_hash = keyed_hash("reason", reason) if reason else None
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
        # A dismissal's verdict, when given: categories only, never text (docs/LEARNING.md).
        for key in ("expected_status", "reason_category"):
            if decision.get(key):
                payload[key] = decision[key]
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
            "reason_hash": keyed_hash("reason", reason) if reason else None,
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


class AuditVerifier:
    """Checks the whole audit chain in the background: shortly after start, then every
    CLAIMGUARD_AUDIT_VERIFY_HOURS (24 by default; 0 turns the schedule off). An invalid chain
    is logged as an error and, through the logger, refuses every later write."""

    HOURS_ENV = "CLAIMGUARD_AUDIT_VERIFY_HOURS"
    FIRST_CHECK_SECONDS = 10

    def __init__(self, audit_logger: AuditLogger, interval_hours: float | None = None):
        self.audit_logger = audit_logger
        configured = os.getenv(self.HOURS_ENV, "").strip()
        self.interval = 3600 * (interval_hours if interval_hours is not None else float(configured or 24))
        self.last_result: dict[str, Any] | None = None
        # The epoch stamps' own check (audit.epochs.verify_stamps), when the app signs stamps.
        self.stamps_check = None
        # Daily work run before each check (publishing the audit digest, audit.publishing).
        self.jobs: list = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def check_now(self) -> dict[str, Any] | None:
        try:
            result = self.audit_logger.verify_full()
            if self.stamps_check is not None and result["valid"] is not False:
                stamps = self.stamps_check()
                result["stamps"] = stamps
                if not stamps["valid"]:
                    self.audit_logger.mark_untrusted("audit stamps do not verify: " + "; ".join(stamps["problems"][:3]))
                    result["valid"] = False
                    result["reason"] = "audit stamps do not verify"
        except DatabaseUnavailable:
            log.warning("PostgreSQL is unreachable; the scheduled audit check will run again later")
            return None
        self.last_result = result
        if result["valid"] is True:
            # The result is kept in the log itself, so a missed or failed check shows in the history (G5).
            try:
                stamps = result.get("stamps") or {}
                self.audit_logger.log("audit_verified", "audit", "system", {
                    "events": result.get("events"), "stamps": stamps.get("stamps"),
                    "stamped_events": stamps.get("stamped_events")})
            except Exception:
                log.warning("Could not record the audit verification result")
        if result["valid"] is False:
            log.error("Audit chain verification FAILED (%s); audit writes are now refused", result.get("reason"))
        elif result["valid"] is None:
            log.warning("Audit chain is intact but its checkpoint could not be checked: %s", result.get("reason"))
        return result

    def start(self) -> None:
        if self.interval <= 0 or self._thread is not None:
            return

        def loop() -> None:
            wait = self.FIRST_CHECK_SECONDS
            while not self._stop.wait(wait):
                for job in self.jobs:
                    try:
                        job()
                    except Exception:
                        log.exception("A scheduled audit job failed; it runs again with the next check")
                self.check_now()
                wait = self.interval

        self._thread = threading.Thread(target=loop, name="audit-verify", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
