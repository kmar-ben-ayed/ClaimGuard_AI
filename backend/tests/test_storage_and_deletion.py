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

    def audit_events(self):
        return [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()]

    def test_claim_deletion_is_audited_with_the_acting_administrator(self):
        token = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        self.client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.claim)}, headers=token)
        self.client.delete(f"/api/v1/claims/{self.claim['claim_id']}", headers=token)
        deleted = [e for e in self.audit_events() if e["event_type"] == "claim_deleted"]
        self.assertEqual([(e["claim_id"], e["actor"]) for e in deleted], [(self.claim["claim_id"], "Admin One")])

    def test_deleting_an_unknown_claim_is_404_and_not_audited(self):
        token = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        self.client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.claim)}, headers=token)
        self.assertEqual(self.client.delete("/api/v1/claims/CG-NOPE", headers=token).status_code, 404)
        self.assertFalse(any(e["event_type"] == "claim_deleted" for e in self.audit_events()))

    def test_claim_is_kept_when_the_deletion_cannot_be_audited(self):
        from unittest import mock
        from audit.logger import AuditWriteError

        token = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        self.client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.claim)}, headers=token)
        logger = self.client.app.state.audit_service.logger
        with mock.patch.object(logger, "log", side_effect=AuditWriteError("disk full")):
            response = self.client.delete(f"/api/v1/claims/{self.claim['claim_id']}", headers=token)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.client.get(f"/api/v1/claims/{self.claim['claim_id']}", headers=token).status_code, 200)


class ReferenceDataSaveTests(unittest.TestCase):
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
        self.token = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def file(self, name):
        return json.loads((self.root / "rules" / name).read_text(encoding="utf-8"))

    def save(self, name, data=None, content=None):
        if content is not None:
            return self.client.post(f"/api/v1/config/{name}", headers={**self.token, "Content-Type": "application/json"}, content=content)
        return self.client.post(f"/api/v1/config/{name}", headers=self.token, json=data)

    def config_events(self):
        return [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()
                if json.loads(line)["event_type"] == "reference_data_saved"] if self.audit_path.exists() else []

    def test_save_is_audited_with_what_changed(self):
        providers = self.file("providers.json")
        original_first = providers[0]["provider_id"]
        providers[0] = {**providers[0], "display": "Renamed provider"}
        providers.append({"provider_id": "EDU-PROV-NEW", "display": "New provider"})
        self.assertEqual(self.save("providers.json", providers).status_code, 200)

        [event] = self.config_events()
        self.assertEqual((event["claim_id"], event["actor"]), ("config:providers.json", "Admin One"))
        self.assertEqual(event["payload"]["added"], ["EDU-PROV-NEW"])
        self.assertEqual(event["payload"]["changed"], [original_first])
        self.assertEqual(event["payload"]["removed"], [])
        self.assertEqual(event["payload"]["entries_after"], event["payload"]["entries_before"] + 1)

    def test_empty_reference_files_are_rejected_and_nothing_changes(self):
        for name, empty in (("policies.json", {}), ("services.json", {}), ("providers.json", []), ("diagnoses.json", [])):
            before = self.file(name)
            response = self.save(name, empty)
            self.assertEqual(response.status_code, 422, name)
            self.assertEqual(self.file(name), before, name)
        self.assertEqual(self.config_events(), [])

    def test_wrong_types_and_invalid_json_are_422_not_500(self):
        self.assertEqual(self.save("diagnoses.json", [{"code": 5, "display": None}]).status_code, 422)
        self.assertEqual(self.save("providers.json", [{"provider_id": ["x"], "display": 3}]).status_code, 422)
        services = self.file("services.json")
        code = next(iter(services))
        services[code] = {**services[code], "max_quantity": True}
        self.assertEqual(self.save("services.json", services).status_code, 422)
        self.assertEqual(self.save("providers.json", content=b"{not json").status_code, 422)
        self.assertEqual(self.config_events(), [])

    def test_save_is_refused_when_it_cannot_be_audited(self):
        from unittest import mock
        from audit.logger import AuditWriteError

        providers = self.file("providers.json")
        changed = [{**providers[0], "display": "Renamed provider"}, *providers[1:]]
        logger = self.client.app.state.audit_service.logger
        with mock.patch.object(logger, "log", side_effect=AuditWriteError("disk full")):
            self.assertEqual(self.save("providers.json", changed).status_code, 503)
        self.assertEqual(self.file("providers.json"), providers)


if __name__ == "__main__":
    unittest.main()
