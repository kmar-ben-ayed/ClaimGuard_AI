import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from api_app.main import create_app  # noqa: E402


ADMIN_TOKEN = "admin-token-1234567890"


class StorageAndDeletionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name) / "backend"
        shutil.copytree(BACKEND_ROOT / "rules", root / "rules")
        shutil.copytree(BACKEND_ROOT / "schemas", root / "schemas")
        shutil.copytree(BACKEND_ROOT / "data" / "development", root / "data" / "development")
        self.root = root
        self.audit_path = root / "audit.jsonl"
        self.client = TestClient(create_app(
            backend_root=root,
            audit_log_path=self.audit_path,
            compatibility_mode=False,
            auth_tokens={ADMIN_TOKEN: type("Principal", (), {"actor": "Admin One", "role": "administrator"})()},
        ))
        self.client.__enter__()
        self.claim = json.loads((BACKEND_ROOT / "data" / "development" / "claims.jsonl").read_text(encoding="utf-8").splitlines()[0])

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def test_claim_deletion_removes_business_data_but_not_audit(self):
        token = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        ingest = self.client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.claim)}, headers=token)
        self.assertEqual(ingest.status_code, 200)
        delete = self.client.delete(f"/api/v1/claims/{self.claim['claim_id']}", headers=token)
        self.assertEqual(delete.status_code, 200)
        claims = self.client.get("/api/v1/claims", headers=token).json()["claims"]
        self.assertFalse(any(item["claim_id"] == self.claim["claim_id"] for item in claims))
        events = self.client.get("/api/v1/audit/events", headers=token).json()["events"]
        self.assertGreater(len(events), 0)


if __name__ == "__main__":
    unittest.main()
