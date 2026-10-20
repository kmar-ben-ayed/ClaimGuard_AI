"""The audit chain in PostgreSQL: audit.events, with its signed head in audit.anchors.

Same interface as the JSONL AuditStore, so AuditLogger works unchanged on either.
Inside locked(), every read and write runs in ONE transaction that holds the chain's
advisory lock (the same lock the database's chain trigger takes): new events and the
checkpoint that covers them commit together or not at all.

payload_canonical keeps the exact JSON that was hashed; the jsonb payload column is a
queryable copy only. The tables refuse UPDATE, DELETE and TRUNCATE, and a trigger
refuses any event that does not extend the chain.
"""

import hashlib
import hmac
import json
import os
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from db.connection import Database, database

from .models import AuditEntry

CHAIN_LOCK = "claimguard.audit.chain"
_COLUMNS = "idx, ts_iso, event_type, claim_id, actor, payload_canonical, prev_hash, entry_hash"


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _queryable(payload: dict[str, Any]) -> str:
    try:
        return json.dumps(payload, sort_keys=True, allow_nan=False)
    except ValueError:  # jsonb has no NaN or Infinity; the canonical text still holds them
        return json.dumps({"note": "payload has non-finite numbers; read payload_canonical"})


def _entry(row) -> AuditEntry:
    idx, timestamp, event_type, claim_id, actor, payload, prev_hash, entry_hash = row
    return AuditEntry(
        index=idx, timestamp=timestamp, event_type=event_type, claim_id=claim_id, actor=actor,
        payload=json.loads(payload), prev_hash=prev_hash, entry_hash=entry_hash,
    )


class PostgresAuditStore:
    def __init__(self, url: str | None = None, *, db: Database | None = None):
        self.database = db or database(url)
        self._local = threading.local()

    def checkpoint(self) -> "PostgresAuditCheckpoint":
        return PostgresAuditCheckpoint(self)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """One writer at a time across every API process, so the chain never forks."""
        if getattr(self._local, "cursor", None) is not None:
            yield
            return
        with self.database.connection() as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (CHAIN_LOCK,))
                    self._local.cursor = cursor
                    try:
                        yield
                    finally:
                        self._local.cursor = None

    def run(self, work: Callable[[Any], Any]) -> Any:
        """Run work(cursor) in the locked transaction if there is one, else in its own."""
        cursor = getattr(self._local, "cursor", None)
        if cursor is not None:
            return work(cursor)
        with self.database.connection() as connection:
            with connection.cursor() as cursor:
                return work(cursor)

    def size(self) -> int:
        return self.run(lambda cursor: cursor.execute("SELECT count(*) FROM audit.events").fetchone()[0])

    def get_last_entry(self) -> AuditEntry | None:
        entries = self.last_entries(1)
        return entries[-1] if entries else None

    def last_entries(self, count: int) -> list[AuditEntry]:
        """The newest `count` entries, oldest first."""
        if count <= 0:
            return []
        rows = self.run(lambda cursor: cursor.execute(
            f"SELECT {_COLUMNS} FROM audit.events ORDER BY idx DESC LIMIT %s", (count,)
        ).fetchall())
        return [_entry(row) for row in reversed(rows)]

    def all_entries(self) -> list[AuditEntry]:
        rows = self.run(lambda cursor: cursor.execute(
            f"SELECT {_COLUMNS} FROM audit.events ORDER BY idx"
        ).fetchall())
        return [_entry(row) for row in rows]

    def append(self, entry: AuditEntry) -> None:
        self.append_many([entry])

    def append_many(self, entries: list[AuditEntry]) -> None:
        if not entries:
            return
        rows = [
            (entry.index, entry.timestamp, entry.event_type, entry.claim_id, entry.actor,
             _canonical(entry.payload), _queryable(entry.payload), entry.prev_hash, entry.entry_hash)
            for entry in entries
        ]
        self.run(lambda cursor: cursor.executemany(
            "INSERT INTO audit.events (idx, ts_iso, event_type, claim_id, actor, payload_canonical, payload, "
            "prev_hash, entry_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            rows,
        ))


class PostgresAuditCheckpoint:
    """The HMAC-signed chain head, stored as append-only rows of audit.anchors.

    The key never enters the database (CLAIMGUARD_AUDIT_CHECKPOINT_KEY), so someone who
    can write to the database still cannot forge a head that verifies."""

    KEY_ENV = "CLAIMGUARD_AUDIT_CHECKPOINT_KEY"
    INIT_ENV = "CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE"

    def __init__(self, store: PostgresAuditStore):
        self.store = store
        raw_key = os.getenv(self.KEY_ENV, "")
        self.key = raw_key.encode("utf-8") if len(raw_key) >= 32 else None

    @property
    def enabled(self) -> bool:
        return self.key is not None

    def _mac(self, count: int, head_hash: str) -> str:
        body = {"version": 1, "event_count": count, "head_hash": head_hash}
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hmac.new(self.key, raw, hashlib.sha256).hexdigest()

    def check(self, count: int, head_hash: str) -> str:
        if not self.enabled:
            return "unavailable"
        row = self.store.run(lambda cursor: cursor.execute(
            "SELECT event_count, head_hash, signature FROM audit.anchors ORDER BY id DESC LIMIT 1"
        ).fetchone())
        if row is None:
            return "unavailable"
        anchored_count, anchored_head, signature = row
        if not hmac.compare_digest(signature, self._mac(anchored_count, anchored_head)):
            return "invalid"
        if anchored_count != count or anchored_head != head_hash:
            return "invalid"
        return "verified"

    def initialize_empty(self) -> bool:
        return os.getenv(self.INIT_ENV, "").strip().lower() in {"1", "true", "yes"}

    def write(self, count: int, head_hash: str, note: str | None = None) -> None:
        if not self.enabled:
            return
        signature = self._mac(count, head_hash)
        self.store.run(lambda cursor: cursor.execute(
            "INSERT INTO audit.anchors (event_count, head_hash, signature, note) VALUES (%s, %s, %s, %s)",
            (count, head_hash, signature, note),
        ))
