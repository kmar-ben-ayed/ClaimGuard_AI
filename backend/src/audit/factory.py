import os
from pathlib import Path

from .store import AuditStore, AuditStoreProtocol


def build_audit_store(path: Path, mode: str | None = None) -> AuditStoreProtocol:
    mode = (mode or os.getenv("CLAIMGUARD_AUDIT_STORE", "postgres")).strip().lower()
    if mode == "files":
        return AuditStore(path)
    if mode == "postgres":
        from db.session import engine

        from .pg_store import PostgresAuditStore

        return PostgresAuditStore(engine)
    raise ValueError(f"Unsupported CLAIMGUARD_AUDIT_STORE value: {mode}")
