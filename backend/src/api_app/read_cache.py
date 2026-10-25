"""PostgreSQL first, a local read-only copy when it is down.

Claims and their evaluations (ingestion), review workflow records and evidence documents
are copied into one SQLite file under outputs/. While PostgreSQL answers, every read comes
from it and every write goes to it, then the touched rows are copied into the cache. While
PostgreSQL is unreachable, reads are answered from the cache and writes are refused
(DatabaseUnavailable, answered 503): the cache is never written back, so PostgreSQL always
wins and nothing can fork.

The cache is filled at startup and refreshed in the background, so changes made by other
API processes reach it too. Users, sessions, rules and the audit log are never cached.
"""

import logging
import os
import threading
from typing import Any, Callable, Sequence

from api_app.services import IngestionStore, ReviewWorkflowStore
from db.connection import DatabaseUnavailable, acting_as
from db.sql import Sql
from evidence_rag.store import EvidenceStore

logger = logging.getLogger(__name__)
REFRESH_SECONDS_ENV = "CLAIMGUARD_CACHE_REFRESH_SECONDS"
DEFAULT_REFRESH_SECONDS = 60.0

# table -> columns copied, in insert order
TABLES = {
    "ingestion_state": ("id", "response"),
    "ingestion_fingerprints": ("fingerprint", "seq", "response"),
    "claims": ("claim_id", "seq", "payer_id", "provider_id", "policy_id", "claim", "evaluation", "fhir_findings",
               "version", "batch_id"),
    "claim_workflow": ("claim_id", "state", "record"),
    "evidence_documents": ("document_id", "claim_id", "attachment_id", "filename", "sha256", "size_bytes",
                           "page_count", "method", "warnings", "created_at"),
    "evidence_passages": ("passage_id", "document_id", "claim_id", "page", "start_offset", "end_offset",
                          "text", "ordinal"),
}


def copy_rows(source: Sql, cache: Sql, table: str, where: str = "", parameters: Sequence[Any] = (),
              *, replace_where: bool = True) -> None:
    """Copy matching rows of one table from PostgreSQL into the cache, replacing what the
    cache held for the same condition (all rows when there is no condition)."""
    columns = TABLES[table]
    column_list = ", ".join(columns)
    condition = f" WHERE {where}" if where else ""
    rows = source.query(f"SELECT {column_list} FROM {table}{condition}", parameters)
    with cache.transaction() as db:
        if replace_where:
            db.execute(f"DELETE FROM {table}{condition}", parameters)
        db.executemany(
            f"INSERT OR REPLACE INTO {table} ({column_list}) VALUES ({', '.join('?' for _ in columns)})",
            [tuple(row) for row in rows],
        )


def _quietly(action: Callable[[], None], what: str) -> None:
    """Updating the cache must never fail a request that PostgreSQL already accepted."""
    try:
        action()
    except DatabaseUnavailable:
        logger.warning("PostgreSQL went away while refreshing the read cache (%s)", what)
    except Exception:  # a broken cache file only costs outage reads
        logger.exception("Could not refresh the read cache (%s)", what)


class _Fallback:
    def __init__(self, primary, cache):
        self.primary = primary
        self.cache = cache

    def _read(self, name: str, *args, **kwargs):
        try:
            return getattr(self.primary, name)(*args, **kwargs)
        except DatabaseUnavailable:
            return getattr(self.cache, name)(*args, **kwargs)


class CachedIngestionStore(_Fallback):
    primary: IngestionStore
    cache: IngestionStore

    def latest(self, limit: int | None = None, cursor: str | None = None):
        return self._read("latest", limit, cursor)

    def stored_claims(self, claim_ids: list[str]):
        return self.primary.stored_claims(claim_ids)  # only an upload asks, and uploads need PostgreSQL

    def claim(self, claim_id: str):
        return self._read("claim", claim_id)

    def runs(self):
        return self._read("runs")

    def get_cached(self, fingerprint: str):
        return self._read("get_cached", fingerprint)

    def save(self, fingerprint: str, response: dict[str, Any]):
        stored = self.primary.save(fingerprint, response)
        _quietly(lambda: self._copy(fingerprint, stored.get("batch_id")), "ingestion upload")
        return stored

    def delete_claim(self, claim_id: str) -> bool:
        deleted = self.primary.delete_claim(claim_id)
        if deleted:  # every stored upload response was rewritten
            _quietly(self.refresh, "claim deletion")
        return deleted

    def _copy(self, fingerprint: str, batch_id: str | None) -> None:
        copy_rows(self.primary.sql, self.cache.sql, "ingestion_state")
        copy_rows(self.primary.sql, self.cache.sql, "ingestion_fingerprints", "fingerprint = ?", (fingerprint,))
        if batch_id:  # the claims this upload added or replaced
            copy_rows(self.primary.sql, self.cache.sql, "claims", "batch_id = ?", (batch_id,))

    def refresh(self) -> None:
        copy_rows(self.primary.sql, self.cache.sql, "ingestion_state")
        copy_rows(self.primary.sql, self.cache.sql, "ingestion_fingerprints")
        copy_rows(self.primary.sql, self.cache.sql, "claims")


class CachedWorkflowStore(_Fallback):
    primary: ReviewWorkflowStore
    cache: ReviewWorkflowStore
    STATES = ReviewWorkflowStore.STATES
    LEGACY_STATES = ReviewWorkflowStore.LEGACY_STATES

    @property
    def lock(self):
        return self.primary.lock

    def get(self, claim_id: str):
        return self._read("get", claim_id)

    def save(self, claim_id: str, state: str, record: dict[str, Any]) -> None:
        self.primary.save(claim_id, state, record)
        _quietly(lambda: copy_rows(self.primary.sql, self.cache.sql, "claim_workflow", "claim_id = ?", (claim_id,)),
                 "workflow update")

    def refresh(self) -> None:
        copy_rows(self.primary.sql, self.cache.sql, "claim_workflow")


class CachedEvidenceStore(_Fallback):
    primary: EvidenceStore
    cache: EvidenceStore

    def find(self, claim_id: str, attachment_id: str, sha256: str):
        return self._read("find", claim_id, attachment_id, sha256)

    def list_documents(self, claim_id: str):
        return self._read("list_documents", claim_id)

    def passages_for_claim(self, claim_id: str):
        return self._read("passages_for_claim", claim_id)

    def save(self, document, passages):
        result = self.primary.save(document, passages)
        _quietly(lambda: self._copy_claim(document.claim_id), "evidence upload")
        return result

    def delete(self, claim_id: str, document_id: str):
        removed = self.primary.delete(claim_id, document_id)
        _quietly(lambda: self._copy_claim(claim_id), "evidence removal")
        return removed

    def _copy_claim(self, claim_id: str) -> None:
        with self.cache.sql.transaction() as db:  # passages first: they reference documents
            db.execute("DELETE FROM evidence_passages WHERE claim_id = ?", (claim_id,))
            db.execute("DELETE FROM evidence_documents WHERE claim_id = ?", (claim_id,))
        copy_rows(self.primary.sql, self.cache.sql, "evidence_documents", "claim_id = ?", (claim_id,), replace_where=False)
        copy_rows(self.primary.sql, self.cache.sql, "evidence_passages", "claim_id = ?", (claim_id,), replace_where=False)

    def refresh(self) -> None:
        with self.cache.sql.transaction() as db:
            db.execute("DELETE FROM evidence_passages")
            db.execute("DELETE FROM evidence_documents")
        copy_rows(self.primary.sql, self.cache.sql, "evidence_documents", replace_where=False)
        copy_rows(self.primary.sql, self.cache.sql, "evidence_passages", replace_where=False)


class CacheRefresher:
    """Refreshes every cached store at startup and then every few seconds, in the background."""

    def __init__(self, stores: list, interval: float | None = None):
        self.stores = stores
        configured = os.getenv(REFRESH_SECONDS_ENV, "").strip()
        self.interval = interval if interval is not None else (float(configured) if configured else DEFAULT_REFRESH_SECONDS)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def refresh_now(self) -> bool:
        """True when every store was refreshed; False when PostgreSQL was unreachable."""
        for store in self.stores:
            try:
                store.refresh()
            except DatabaseUnavailable:
                logger.warning("PostgreSQL is unreachable; serving reads from the existing cache")
                return False
            except Exception:
                logger.exception("Could not refresh the read cache for %s", type(store).__name__)
        return True

    def start(self) -> None:
        if self.interval <= 0 or self._thread is not None:
            return

        def loop() -> None:
            with acting_as("system", "read-cache"):  # a new thread starts with no identity
                while not self._stop.wait(self.interval):
                    self.refresh_now()

        self._thread = threading.Thread(target=loop, name="read-cache-refresh", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
