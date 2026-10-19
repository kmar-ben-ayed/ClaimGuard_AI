import hashlib
import hmac
import json
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime
from typing import Iterator
from uuid import UUID

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from .models import AuditEntry


_COLUMNS = (
    "idx, ts_iso, event_type, claim_id, actor, payload_canonical, "
    "prev_hash, entry_hash"
)
_CHAIN_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('claimguard.audit.chain'))"


class PostgresAuditStore:
    shared = True

    def __init__(self, engine: Engine):
        self.engine = engine
        self._writer_connection: ContextVar[Connection | None] = ContextVar(
            f"audit_writer_connection_{id(self)}",
            default=None,
        )

    @staticmethod
    def _to_entry(row) -> AuditEntry:
        return AuditEntry(
            index=row["idx"],
            timestamp=row["ts_iso"],
            event_type=row["event_type"],
            claim_id=row["claim_id"],
            actor=row["actor"],
            payload=json.loads(row["payload_canonical"]),
            prev_hash=row["prev_hash"],
            entry_hash=row["entry_hash"],
        )

    def _get_last_entry(self, connection: Connection) -> AuditEntry | None:
        row = connection.execute(
            text(f"SELECT {_COLUMNS} FROM audit.events ORDER BY idx DESC LIMIT 1")
        ).mappings().first()
        return self._to_entry(row) if row else None

    def get_last_entry(self) -> AuditEntry | None:
        active_connection = self._writer_connection.get()
        try:
            if active_connection is not None:
                return self._get_last_entry(active_connection)
            with self.engine.connect() as connection:
                return self._get_last_entry(connection)
        except SQLAlchemyError as error:
            raise OSError("Could not read the audit chain head") from error

    @contextmanager
    def writer_transaction(
        self,
        connection: Connection | None = None,
    ) -> Iterator[None]:
        connection_token: Token[Connection | None] | None = None
        if connection is not None:
            try:
                connection.execute(text(_CHAIN_LOCK_SQL))
                connection_token = self._writer_connection.set(connection)
                try:
                    yield
                finally:
                    self._writer_connection.reset(connection_token)
            except SQLAlchemyError as error:
                raise OSError("Could not acquire the audit chain writer lock") from error
            return

        try:
            with self.engine.begin() as connection:
                connection.execute(text(_CHAIN_LOCK_SQL))
                connection_token = self._writer_connection.set(connection)
                try:
                    yield
                finally:
                    self._writer_connection.reset(connection_token)
        except SQLAlchemyError as error:
            raise OSError("Could not acquire the audit chain writer lock") from error

    def append(self, entry: AuditEntry) -> None:
        self.append_many([entry])

    @staticmethod
    def _insert(connection: Connection, entries: list[AuditEntry]) -> None:
        rows = []
        for entry in entries:
            canonical_payload = json.dumps(
                entry.payload,
                sort_keys=True,
                separators=(",", ":"),
            )
            try:
                actor_user_id = UUID(entry.actor)
            except ValueError:
                actor_user_id = None
            rows.append(
                {
                    "idx": entry.index,
                    "ts_iso": entry.timestamp,
                    "ts": datetime.fromisoformat(entry.timestamp),
                    "event_type": entry.event_type,
                    "claim_id": entry.claim_id,
                    "actor": entry.actor,
                    "actor_user_id": actor_user_id,
                    "canon_text": canonical_payload,
                    "canon_json": canonical_payload,
                    "prev_hash": entry.prev_hash,
                    "entry_hash": entry.entry_hash,
                }
            )
        connection.execute(
            text(
                "INSERT INTO audit.events "
                "(idx, ts_iso, ts, event_type, claim_id, actor, actor_user_id, "
                "payload_canonical, payload, prev_hash, entry_hash) "
                "VALUES (:idx, :ts_iso, :ts, :event_type, :claim_id, :actor, "
                ":actor_user_id, :canon_text, CAST(:canon_json AS jsonb), "
                ":prev_hash, :entry_hash)"
            ),
            rows,
        )

    def append_many(self, entries: list[AuditEntry]) -> None:
        if not entries:
            return
        active_connection = self._writer_connection.get()
        try:
            if active_connection is not None:
                self._insert(active_connection, entries)
                return
            with self.engine.begin() as connection:
                connection.execute(text(_CHAIN_LOCK_SQL))
                self._insert(connection, entries)
        except SQLAlchemyError as error:
            raise OSError("Audit store unavailable or chain conflict") from error

    def all_entries(self) -> list[AuditEntry]:
        try:
            with self.engine.connect() as connection:
                rows = connection.execute(
                    text(f"SELECT {_COLUMNS} FROM audit.events ORDER BY idx")
                ).mappings().all()
        except SQLAlchemyError as error:
            raise OSError("Could not read the audit chain") from error
        return [self._to_entry(row) for row in rows]

    def anchor_head(self, key: bytes, note: str | None = None) -> dict | None:
        if not isinstance(key, bytes) or len(key) < 32:
            raise ValueError("Audit anchor keys must contain at least 32 bytes")
        try:
            with self.engine.begin() as connection:
                connection.execute(text(_CHAIN_LOCK_SQL))
                head = connection.execute(
                    text(
                        "SELECT idx, entry_hash FROM audit.events "
                        "ORDER BY idx DESC LIMIT 1"
                    )
                ).mappings().first()
                if head is None:
                    return None
                message = f"{head['idx']}:{head['entry_hash']}".encode("ascii")
                signature = hmac.new(key, message, hashlib.sha256).hexdigest()
                anchor = connection.execute(
                    text(
                        "INSERT INTO audit.anchors "
                        "(last_idx, head_hash, signature, note) "
                        "VALUES (:idx, :head_hash, :signature, :note) "
                        "RETURNING id, last_idx, head_hash, signature, anchored_at, note"
                    ),
                    {
                        "idx": head["idx"],
                        "head_hash": head["entry_hash"],
                        "signature": signature,
                        "note": note,
                    },
                ).mappings().one()
                return dict(anchor)
        except SQLAlchemyError as error:
            raise OSError("Could not persist an audit chain anchor") from error
