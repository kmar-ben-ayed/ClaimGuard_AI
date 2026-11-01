import json
import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from api_app.main import create_app
from api_app.security import Principal  # noqa: E402
from audit.chain import compute_hash, verify_chain
from audit.audit import verify as verify_ledger_file
from audit.logger import AuditIntegrityError, AuditLogger
from audit.models import AuditEntry
from audit.recover_checkpoint import preserve_and_reanchor
from audit.store import AuditStore

REVIEW_TOKEN = "hardening-reviewer-token-0000001"
ADMIN_TOKEN = "hardening-admin-token-000000001"
CHECKPOINT_KEY = secrets.token_urlsafe(48)  # test-only, random like a real key (made per run: no key in the source)


class AuditCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "ledger.jsonl"
        self.environment = patch.dict(os.environ, {
            "CLAIMGUARD_AUDIT_CHECKPOINT_KEY": CHECKPOINT_KEY,
            "CLAIMGUARD_AUDIT_CHECKPOINT_PATH": str(Path(self.temp.name) / "protected" / "head.checkpoint"),
            "CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE": "true",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_first_run_explicitly_initializes_and_updates_checkpoint(self):
        logger = AuditLogger(AuditStore(self.path))
        logger.log("test_event", "CG-1", "reviewer", {"ok": True})
        checkpoint = json.loads((Path(self.temp.name) / "protected" / "head.checkpoint").read_text())
        self.assertEqual(checkpoint["event_count"], 1)
        self.assertEqual(logger.checkpoint.check(1, AuditStore(self.path).all_entries()[-1].entry_hash), "verified")

    def test_checkpoint_cannot_overwrite_the_ledger_or_lock_file(self):
        with patch.dict(os.environ, {"CLAIMGUARD_AUDIT_CHECKPOINT_PATH": str(self.path)}):
            with self.assertRaises(RuntimeError):
                AuditLogger(AuditStore(self.path))

    def test_required_checkpoint_fails_closed_without_external_key(self):
        with patch.dict(os.environ, {"CLAIMGUARD_AUDIT_CHECKPOINT_KEY": ""}):
            with self.assertRaises(AuditIntegrityError):
                AuditLogger(AuditStore(self.path), require_checkpoint=True)

    def test_suffix_truncation_and_full_reconstruction_fail_against_checkpoint(self):
        logger = AuditLogger(AuditStore(self.path))
        logger.log_batch([("test_event", f"CG-{i}", "reviewer", {"n": i}) for i in range(3)])
        rows = self.path.read_text(encoding="utf-8").splitlines()
        self.path.write_text("\n".join(rows[:-1]) + "\n", encoding="utf-8")
        with self.assertRaises(AuditIntegrityError):
            AuditLogger(AuditStore(self.path))

    def test_rehashed_reconstruction_and_append_after_same_size_edit_are_rejected(self):
        logger = AuditLogger(AuditStore(self.path))
        logger.log("test_event", "CG-1", "reviewer", {"v": "a"})
        original = self.path.read_text(encoding="utf-8")
        changed = original.replace('"v":"a"', '"v":"b"')
        self.assertEqual(len(original), len(changed))
        record = json.loads(changed)
        record["entry_hash"] = compute_hash(AuditEntry(**{**record, "entry_hash": ""}))
        self.path.write_text(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        with self.assertRaises(AuditIntegrityError):
            logger.log("next", "CG-2", "reviewer", {})
        with self.assertRaises(AuditIntegrityError):
            AuditLogger(AuditStore(self.path))

    def test_chain_verifier_rejects_reordering_duplicate_and_bad_hash(self):
        logger = AuditLogger(AuditStore(self.path))
        logger.log_batch([("test_event", f"CG-{i}", "reviewer", {"n": i}) for i in range(3)])
        entries = AuditStore(self.path).all_entries()
        self.assertEqual(verify_chain(entries), (True, None))
        self.assertFalse(verify_chain([entries[1], entries[0], entries[2]])[0])
        duplicate = [entries[0], entries[0], entries[2]]
        self.assertFalse(verify_chain(duplicate)[0])
        entries[1].entry_hash = "f" * 64
        self.assertFalse(verify_chain(entries)[0])

    def test_recovery_preserves_evidence_and_requires_an_explicit_new_baseline(self):
        logger = AuditLogger(AuditStore(self.path))
        logger.log("test_event", "CG-1", "reviewer", {"v": "a"})
        record = json.loads(self.path.read_text(encoding="utf-8"))
        record["payload"]["v"] = "b"
        record["entry_hash"] = compute_hash(AuditEntry(**record))
        self.path.write_text(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            preserve_and_reanchor(self.path, Path(self.temp.name) / "incident", confirmed=False)
        incident = Path(self.temp.name) / "incident"
        report = preserve_and_reanchor(self.path, incident, confirmed=True)
        self.assertEqual(report["prior_checkpoint_status"], "invalid")
        self.assertTrue((incident / "ledger.before-recovery.jsonl").is_file())
        self.assertTrue((incident / "checkpoint.before-recovery.json").is_file())
        self.assertTrue(AuditLogger(AuditStore(self.path)).checkpoint.enabled)

    def test_malformed_jsonl_fails_closed_at_logger_startup(self):
        self.path.write_text('{"index":0,not-json}\n', encoding="utf-8")
        with self.assertRaises(AuditIntegrityError):
            AuditLogger(AuditStore(self.path))

    def test_unexpectedly_missing_ledger_is_not_treated_as_empty_valid_history(self):
        missing = Path(self.temp.name) / "missing.jsonl"
        with self.assertRaises(FileNotFoundError):
            verify_ledger_file(missing)

    def test_ai_explanation_text_is_not_written_to_audit_payload(self):
        logger = AuditLogger(AuditStore(self.path))
        marker = "synthetic clinical details must remain outside the ledger"
        logger.log_ai_decision("CG-1", "R1", "test-provider", "a" * 64, False, explanation=marker)
        self.assertNotIn(marker, self.path.read_text(encoding="utf-8"))
        self.assertTrue(AuditStore(self.path).all_entries()[0].payload["explanation_recorded"])


class AuditAuthorizationTests(unittest.TestCase):
    def test_audit_endpoints_require_server_mapped_reviewer_or_admin_credentials(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "audit.jsonl"
            app = create_app(audit_log_path=path, auth_tokens={REVIEW_TOKEN: Principal("Mapped Reviewer", "reviewer"), ADMIN_TOKEN: Principal("test-admin", "administrator")}, compatibility_mode=True)
            with TestClient(app) as client:
                for endpoint in ("/api/v1/audit/events", "/api/v1/audit/verify"):
                    self.assertEqual(client.get(endpoint).status_code, 401)
                    reviewer_response = client.get(endpoint, headers={"Authorization": f"Bearer {REVIEW_TOKEN}", "X-Actor": "forged"})
                    self.assertEqual(reviewer_response.status_code, 200)
                    self.assertEqual(client.get(endpoint, headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}).status_code, 200)
                    self.assertEqual(client.get(endpoint, headers={"Authorization": "Bearer wrong"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
