"""The audit log's live tail, on the `audit` topic (docs/REALTIME.md, "Audit tail").

    audit.appended        one event was appended: its index, type, entry hash and claim id
    audit.batch_appended  one write appended more than BATCH_EVENTS events (an upload's rule runs):
                          the first and last index and how many
    audit.verified        a check of the whole chain ended (GET /audit/verify, or an integrity
                          failure found by any check): verified, invalid or unavailable

An event carries only what GET /api/v1/audit/events shows of the same entry, and only its ids and
hashes (never the actor, who may be an email, nor the payload): the Audit Trail page fetches the
new entries with GET /api/v1/audit/events?after=<index>, through that same projection. The
status in audit.verified comes from AuditService.verify, which says "verified" only against the
trusted checkpoint, exactly as the REST answer does.

Published after the audit write committed, from a thread of its own, so a slow or failed publish
never holds the chain lock or fails a write. A publish lost in a crash is caught up by the page,
which refetches the tail when it (re)subscribes.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
from typing import Any, Literal

from .events import ID_PATTERN, EventData, EventType, Id, Sha256, publish_now, register

log = logging.getLogger("claimguard.realtime")

TOPIC = "audit"
BATCH_EVENTS = 20


class AuditAppended(EventData):
    index: int
    event_type: Id
    entry_hash: Sha256


class AuditBatchAppended(EventData):
    first_index: int
    last_index: int
    count: int


class AuditVerified(EventData):
    status: Literal["verified", "invalid", "unavailable"]
    first_broken_index: int | None = None


register(EventType("audit.appended", AuditAppended, (TOPIC,)))
register(EventType("audit.batch_appended", AuditBatchAppended, (TOPIC,)))
register(EventType("audit.verified", AuditVerified, (TOPIC,)))


def appended_events(entries: list) -> list[tuple[str, dict[str, Any], str | None]]:
    """(type, data, claim_id) to publish for one write's entries."""
    if len(entries) > BATCH_EVENTS:
        return [("audit.batch_appended", {"first_index": entries[0].index, "last_index": entries[-1].index,
                                          "count": len(entries)}, None)]
    events = []
    for entry in entries:
        claim_id = entry.claim_id if isinstance(entry.claim_id, str) and re.fullmatch(ID_PATTERN, entry.claim_id) else None
        event_type = entry.event_type if re.fullmatch(ID_PATTERN, str(entry.event_type)) else "unknown"
        events.append(("audit.appended", {"index": entry.index, "event_type": event_type,
                                          "entry_hash": entry.entry_hash}, claim_id))
    return events


class AuditTail:
    """Takes appended entries and check results from the audit logger and publishes them in order."""

    STOP = object()

    def __init__(self, sql):
        self.sql = sql
        self._queue: queue.Queue = queue.Queue(maxsize=10_000)
        self._thread: threading.Thread | None = None

    # -------------------------------------------------- listeners (any thread)

    def appended(self, entries: list) -> None:
        """AuditLogger.append_listeners."""
        for event in appended_events(entries):
            self._put(event)

    def verified(self, result: dict[str, Any]) -> None:
        """AuditService.verified_listeners: the result of a check of the whole chain."""
        status = result.get("status")
        if status in ("verified", "invalid", "unavailable"):
            index = result.get("first_broken_index")
            self._put(("audit.verified", {"status": status,
                                          "first_broken_index": index if isinstance(index, int) else None}, None))

    def integrity_failed(self, _reason: str) -> None:
        """AuditLogger.failure_listeners: a check found the history invalid; writes are refused."""
        self._put(("audit.verified", {"status": "invalid"}, None))

    def _put(self, event) -> None:
        try:
            self._queue.put_nowait(event)
        except queue.Full:  # the publisher is far behind (PostgreSQL down): the page refetches
            log.warning("The audit tail is behind; dropped a live audit event")

    # -------------------------------------------------- publisher

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="audit-tail", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._thread is not None:
            self._queue.put(self.STOP)
            self._thread.join(10)
            self._thread = None

    def flush(self, timeout: float = 10.0) -> None:
        """Wait until everything handed over so far is published (tests)."""
        done = threading.Event()
        self._queue.put(done)
        done.wait(timeout)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is self.STOP:
                return
            if isinstance(item, threading.Event):
                item.set()
                continue
            type, data, claim_id = item
            try:
                publish_now(self.sql, type, TOPIC, data, claim_id=claim_id)
            except Exception:  # PostgreSQL down, or a schema bug: the page refetches on resubscribe
                log.warning("Could not publish %s; the Audit Trail page catches up when it refetches", type)
