"""Move the data the API used to keep under outputs/ into PostgreSQL, once.

    python -m db.import_sqlite                 dry run: report what would be imported
    python -m db.import_sqlite --apply         import it

Run it after `python -m db.migrate` and before the API first starts on PostgreSQL: it refuses
to write into tables that already hold data, so it can never merge two histories. Reads:

    users.sqlite3            accounts (sessions are not imported: everyone signs in again)
    ingestion.sqlite3        accumulated claims and upload history
    review_workflow.sqlite3  workflow records
    rules.sqlite3            every rule spec revision, the active ones, and rule drafts
    evidence.sqlite3         document metadata and passages
    audit_log.jsonl          the audit chain, verified before and after

The audit chain is imported only if it verifies. When CLAIMGUARD_AUDIT_CHECKPOINT_KEY is
set, its signed checkpoint file must match the ledger too, and the imported head is then
signed into audit.anchors. The SQLite files are only read, never changed.
"""

import argparse
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from dotenv import load_dotenv

from audit.chain import verify_chain
from audit.checkpoint import AuditCheckpoint
from audit.pg_store import PostgresAuditCheckpoint, PostgresAuditStore
from audit.store import AuditStore

from .connection import database_url
from .sql import Sql

BACKEND_DIR = Path(__file__).resolve().parents[2]

# (file, source table, target table, source columns, target columns)
COPIES = [
    ("users.sqlite3", "users", "users",
     "user_id, email, display_name, role, password_hash, active, failed_logins, locked_until, created_at, updated_at",
     "user_id, email, display_name, role, password_hash, active, failed_logins, locked_until, created_at, updated_at"),
    ("ingestion.sqlite3", "ingestion_state", "ingestion_state", "id, response", "id, response"),
    # Files written since migration 0002 keep one row per claim; older ones keep them in ingestion_state
    # (moved into app.claims after the copy, see apply()).
    ("ingestion.sqlite3", "claims", "claims",
     "claim_id, seq, payer_id, provider_id, policy_id, claim, evaluation, fhir_findings, version, batch_id",
     "claim_id, seq, payer_id, provider_id, policy_id, claim, evaluation, fhir_findings, version, batch_id"),
    ("ingestion.sqlite3", "ingestion_fingerprints", "ingestion_fingerprints",
     "fingerprint, rowid, response", "fingerprint, seq, response"),
    ("review_workflow.sqlite3", "claim_workflow", "claim_workflow", "claim_id, state, record", "claim_id, state, record"),
    ("rules.sqlite3", "rule_spec_revisions", "rule_spec_revisions",
     "rule_id, revision, origin, logic_sha256, spec_sha256, activated_at, activated_by, provenance, spec",
     "rule_id, revision, origin, logic_sha256, spec_sha256, activated_at, activated_by, provenance, spec"),
    ("rules.sqlite3", "active_rule_specs", "active_rule_specs", "rule_id, revision", "rule_id, revision"),
    ("rules.sqlite3", "rule_drafts", "rule_drafts",
     "draft_id, rule_id, state, created_at, record", "draft_id, rule_id, state, created_at, record"),
    ("evidence.sqlite3", "documents", "evidence_documents",
     "document_id, claim_id, attachment_id, filename, sha256, size_bytes, page_count, method, warnings, created_at",
     "document_id, claim_id, attachment_id, filename, sha256, size_bytes, page_count, method, warnings, created_at"),
    ("evidence.sqlite3", "passages", "evidence_passages",
     "passage_id, document_id, claim_id, page, start_offset, end_offset, text, ordinal",
     "passage_id, document_id, claim_id, page, start_offset, end_offset, text, ordinal"),
]
BOOLEAN_COLUMNS = {("users", "active")}


class ImportRefused(RuntimeError):
    pass


def _read(path: Path, table: str, columns: str) -> list[tuple] | None:
    if not path.exists():
        return None
    with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as connection:
        exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
        if not exists:
            return None
        order = "rowid" if "rowid" in columns else "1"
        return connection.execute(f"SELECT {columns} FROM {table} ORDER BY {order}").fetchall()


def _convert(target: str, columns: str, row: tuple) -> tuple:
    names = [name.strip() for name in columns.split(",")]
    return tuple(bool(value) if (target, name) in BOOLEAN_COLUMNS else value for name, value in zip(names, row))


def plan(outputs: Path, ledger: Path) -> dict:
    tables = {}
    for file_name, source, target, source_columns, target_columns in COPIES:
        rows = _read(outputs / file_name, source, source_columns)
        if rows:
            tables.setdefault(target, (target_columns, []))[1].extend(_convert(target, target_columns, row) for row in rows)
    entries = AuditStore(ledger).all_entries() if ledger.exists() else []
    return {"tables": tables, "audit": entries}


def check_audit(entries, ledger: Path) -> None:
    valid, broken = verify_chain(entries)
    if not valid:
        raise ImportRefused(f"The audit ledger does not verify (first broken event: {broken}); nothing was imported.")
    checkpoint = AuditCheckpoint(ledger)
    if checkpoint.enabled:
        head = entries[-1].entry_hash if entries else "0" * 64
        if checkpoint.check(len(entries), head) != "verified":
            raise ImportRefused("The audit checkpoint file does not match the ledger; nothing was imported.")


def _claims_move_statements() -> list[str]:
    text = (Path(__file__).resolve().parents[2] / "db" / "migrations" / "0002_claims_table.sql").read_text(encoding="utf-8")
    moving = text[text.index("-- Move the claims out of the old document"):]
    code = "\n".join(line for line in moving.splitlines() if not line.lstrip().startswith("--"))
    return [statement.strip() for statement in code.split(";") if statement.strip()]


def apply(url: str, imported: dict, *, sign_head: bool) -> None:
    sql = Sql(url)
    with sql.transaction() as db:
        for target in [*imported["tables"], *(["claims"] if "ingestion_state" in imported["tables"] else [])]:
            if db.one(f"SELECT 1 FROM {target} LIMIT 1") is not None:
                raise ImportRefused(f"app.{target} already holds data; nothing was imported.")
        if imported["audit"] and db.one("SELECT 1 FROM audit.events LIMIT 1") is not None:
            raise ImportRefused("audit.events already holds data; nothing was imported.")
        for target, (columns, rows) in imported["tables"].items():
            db.executemany(f"INSERT INTO {target} ({columns}) VALUES ({', '.join('?' for _ in columns.split(','))})", rows)
        if "ingestion_fingerprints" in imported["tables"]:  # new uploads continue after the imported ones
            db.execute("SELECT setval(pg_get_serial_sequence('app.ingestion_fingerprints', 'seq'), "
                       "(SELECT COALESCE(MAX(seq), 1) FROM ingestion_fingerprints))")
        if "ingestion_state" in imported["tables"]:
            # The SQLite file keeps every claim inside that one document: move them into
            # app.claims exactly as migration 0002 moved existing ones.
            for statement in _claims_move_statements():
                db.execute(statement)
    entries = imported["audit"]
    if entries:
        store = PostgresAuditStore(url)
        with store.locked():
            store.append_many(entries)
            if sign_head:
                PostgresAuditCheckpoint(store).write(len(entries), entries[-1].entry_hash, note="imported from audit_log.jsonl")
        if verify_chain(store.all_entries()) != (True, None):
            raise ImportRefused("The imported audit chain does not verify in PostgreSQL.")


def main() -> int:
    load_dotenv(BACKEND_DIR / ".env", override=False)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--outputs", type=Path, default=BACKEND_DIR / "outputs")
    parser.add_argument("--ledger", type=Path, default=None, help="default: CLAIMGUARD_AUDIT_LOG or outputs/audit_log.jsonl")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    ledger = args.ledger or Path(os.getenv("CLAIMGUARD_AUDIT_LOG") or args.outputs / "audit_log.jsonl")
    try:
        imported = plan(args.outputs, ledger)
        check_audit(imported["audit"], ledger)
        for target, (_, rows) in imported["tables"].items():
            print(f"app.{target}: {len(rows)} rows")
        print(f"audit.events: {len(imported['audit'])} events (chain verified)")
        if not args.apply:
            print("Dry run: nothing was written. Add --apply to import.")
            return 0
        apply(database_url(), imported, sign_head=AuditCheckpoint(ledger).enabled)
    except ImportRefused as error:
        print(error, file=sys.stderr)
        return 1
    print("Imported. Accounts must sign in again: sessions are not carried over.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
