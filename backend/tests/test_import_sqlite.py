"""Moving the old outputs/ SQLite files and JSONL ledger into PostgreSQL, once."""

import secrets
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from api_app.accounts import UserStore
from api_app.services import IngestionStore, ReviewWorkflowStore
from audit.logger import AuditLogger
from audit.pg_store import PostgresAuditStore
from audit.store import AuditStore
from db.import_sqlite import ImportRefused, apply, check_audit, plan
from rule_engine.spec_store import SpecStore, reference_seed_file
from tests import pg_support

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "correct horse battery"


@pg_support.requires_postgres
class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.outputs = Path(self.temp_dir.name) / "outputs"
        self.ledger = self.outputs / "audit_log.jsonl"
        self.url = pg_support.database_for(self.temp_dir.name)

        users = UserStore(self.outputs / "users.sqlite3")
        users.create_user("admin@example.org", "Admin", "administrator", PASSWORD)
        IngestionStore(self.outputs / "ingestion.sqlite3").save(
            "jsonl:v1:abc", {"claims": [{"claim_id": "CLM-1"}], "evaluations": {"CLM-1": []}, "rejected": []})
        ReviewWorkflowStore(self.outputs / "review_workflow.sqlite3").save("CLM-1", "REJECTED", {"history": []})
        SpecStore(self.outputs / "rules.sqlite3", reference_seed_file(BACKEND_ROOT)).close()
        with closing(sqlite3.connect(self.outputs / "evidence.sqlite3")) as connection, connection:  # the old table names
            connection.execute("CREATE TABLE documents (document_id TEXT PRIMARY KEY, claim_id TEXT, attachment_id TEXT, "
                               "filename TEXT, sha256 TEXT, size_bytes INTEGER, page_count INTEGER, method TEXT, "
                               "warnings TEXT, created_at TEXT)")
            connection.execute("CREATE TABLE passages (passage_id TEXT PRIMARY KEY, document_id TEXT, claim_id TEXT, "
                               "page INTEGER, start_offset INTEGER, end_offset INTEGER, text TEXT, ordinal INTEGER)")
            connection.execute("INSERT INTO documents VALUES ('evd-1', 'CLM-1', 'DOC-1', 'a.pdf', ?, 10, 1, 'text', '[]', "
                               "'2026-10-01T00:00:00+00:00')", ("a" * 64,))
            connection.execute("INSERT INTO passages VALUES ('p-1', 'evd-1', 'CLM-1', 1, 0, 5, 'hello', 0)")
        AuditLogger(AuditStore(self.ledger)).log_batch(
            [("rule_execution", "CLM-1", "system", {"n": n}) for n in range(3)])

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_everything_arrives_and_the_chain_still_verifies(self):
        imported = plan(self.outputs, self.ledger)
        check_audit(imported["audit"], self.ledger)
        apply(self.url, imported, sign_head=False)

        self.assertEqual(UserStore(self.url).authenticate("admin@example.org", PASSWORD)[1], "ok")
        self.assertEqual(IngestionStore(self.url).claim("CLM-1")["claim"], {"claim_id": "CLM-1"})
        self.assertEqual(ReviewWorkflowStore(self.url).get("CLM-1")["workflow_state"], "REJECTED")
        self.assertEqual(len(SpecStore(self.url).known_rule_ids()), 15)
        from evidence_rag.store import EvidenceStore

        self.assertEqual([p.text for p in EvidenceStore(self.url).passages_for_claim("CLM-1")], ["hello"])
        entries = PostgresAuditStore(self.url).all_entries()
        self.assertEqual([e.entry_hash for e in entries], [e.entry_hash for e in AuditStore(self.ledger).all_entries()])
        # New uploads continue the imported history.
        IngestionStore(self.url).save("jsonl:v1:def", {"claims": [{"claim_id": "CLM-2"}], "evaluations": {"CLM-2": []}, "rejected": []})
        self.assertEqual([run["sequence"] for run in IngestionStore(self.url).runs()], [2, 1])

    def test_a_tampered_ledger_is_not_imported(self):
        lines = self.ledger.read_text(encoding="utf-8").splitlines()
        self.ledger.write_text("\n".join([lines[0].replace('"n":0', '"n":9')] + lines[1:]) + "\n", encoding="utf-8")
        with self.assertRaises(ImportRefused):
            check_audit(plan(self.outputs, self.ledger)["audit"], self.ledger)

    def test_it_never_merges_into_existing_data(self):
        apply(self.url, plan(self.outputs, self.ledger), sign_head=False)
        with self.assertRaises(ImportRefused):
            apply(self.url, plan(self.outputs, self.ledger), sign_head=False)

    def test_the_imported_head_is_signed_when_a_key_is_configured(self):
        with mock.patch.dict("os.environ", {"CLAIMGUARD_AUDIT_CHECKPOINT_KEY": secrets.token_urlsafe(48)}):
            apply(self.url, plan(self.outputs, self.ledger), sign_head=True)
            logger = AuditLogger(PostgresAuditStore(self.url), require_checkpoint=True)
            self.assertTrue(logger.verified)

    def test_the_source_files_are_not_changed(self):
        before = {path.name: path.read_bytes() for path in self.outputs.iterdir()}
        apply(self.url, plan(self.outputs, self.ledger), sign_head=False)
        self.assertEqual({path.name: path.read_bytes() for path in self.outputs.iterdir()}, before)


if __name__ == "__main__":
    unittest.main()
