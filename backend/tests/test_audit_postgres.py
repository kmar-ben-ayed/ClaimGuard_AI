import os
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
from pathlib import Path
import sys
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))
from audit.chain import verify_chain
from audit.logger import AuditLogger
from audit.pg_store import PostgresAuditStore


@pytest.fixture(scope="module")
def postgres_engine():
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable migrated PostgreSQL database.")
    engine = create_engine(database_url, pool_pre_ping=True, pool_size=8)
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    yield engine
    engine.dispose()


def test_two_writers_keep_one_valid_chain(postgres_engine):
    store_a = PostgresAuditStore(postgres_engine)
    store_b = PostgresAuditStore(postgres_engine)
    before = len(store_a.all_entries())
    logger_a = AuditLogger(store_a)
    logger_b = AuditLogger(store_b)
    batch_id = uuid.uuid4().hex

    def write_event(index: int) -> None:
        logger = logger_a if index % 2 else logger_b
        logger.log("test", f"PG-AUDIT-{batch_id}-{index}", "system", {"i": index})

    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(write_event, range(200)))

    entries = store_a.all_entries()
    valid, broken_index = verify_chain(entries)
    assert valid, broken_index
    new_entries = entries[before:]
    assert len(new_entries) == 200
    assert len({entry.claim_id for entry in new_entries}) == 200
    assert all(entry.claim_id.startswith(f"PG-AUDIT-{batch_id}-") for entry in new_entries)


@pytest.mark.parametrize(
    "operation",
    [
        "UPDATE audit.events SET actor = actor WHERE idx = (SELECT min(idx) FROM audit.events)",
        "DELETE FROM audit.events WHERE idx = (SELECT min(idx) FROM audit.events)",
    ],
)
def test_application_role_cannot_mutate_audit_events(postgres_engine, operation):
    with pytest.raises(SQLAlchemyError):
        with postgres_engine.begin() as connection:
            connection.execute(text(operation))


def test_audit_head_anchor_uses_external_hmac_key(postgres_engine):
    store = PostgresAuditStore(postgres_engine)
    AuditLogger(store).log("anchor-test", f"ANCHOR-{uuid.uuid4()}", "system", {})
    key = b"test-only-anchor-key-with-32-bytes"

    with pytest.raises(ValueError, match="at least 32 bytes"):
        store.anchor_head(b"short")

    anchor = store.anchor_head(key, note="integration test")
    assert anchor is not None
    expected_signature = hmac.new(
        key,
        f"{anchor['last_idx']}:{anchor['head_hash']}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    assert anchor["signature"] == expected_signature
    assert len(anchor["head_hash"]) == 64
