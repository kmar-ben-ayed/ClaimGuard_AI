import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from api_app.main import create_app  # noqa: E402
AUDITOR = "auditor-token-1234567890"
REVIEWER = "reviewer-token-1234567890"
ADMIN = "admin-token-1234567890"


class AuthenticationRoleTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name) / "backend"
        shutil.copytree(BACKEND_ROOT / "rules", root / "rules")
        shutil.copytree(BACKEND_ROOT / "schemas", root / "schemas")
        shutil.copytree(BACKEND_ROOT / "data" / "development", root / "data" / "development")
        self.root = root
        audit_path = root / "audit.jsonl"
        self.client = TestClient(create_app(
            backend_root=root,
            audit_log_path=audit_path,
            compatibility_mode=False,
            auth_tokens={
                AUDITOR: type("Principal", (), {"actor": "Auditor One", "role": "auditor"})(),
                REVIEWER: type("Principal", (), {"actor": "Reviewer One", "role": "reviewer"})(),
                ADMIN: type("Principal", (), {"actor": "Admin One", "role": "administrator"})(),
            },
        ))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    @staticmethod
    def headers(token, actor="forged-client"):
        return {"Authorization": f"Bearer {token}", "X-Actor": actor}

    def test_missing_invalid_and_malformed_tokens_are_rejected(self):
        self.assertEqual(self.client.get("/api/v1/claims").status_code, 401)
        self.assertEqual(
            self.client.get("/api/v1/claims", headers={"Authorization": "Bearer invalid-token"}).status_code,
            401,
        )
        self.assertEqual(
            self.client.get("/api/v1/claims", headers={"Authorization": "Basic abc"}).status_code,
            401,
        )

    def test_auditor_can_read_but_cannot_review_or_administer(self):
        auditor = self.headers(AUDITOR)
        self.assertEqual(self.client.get("/api/v1/config/rules.json", headers=auditor).status_code, 200)
        review = self.client.post(
            "/api/v1/reviews",
            headers=auditor,
            json={
                "claim_id": "CG-TEST",
                "rule_id": "R001",
                "action": "request_information",
                "actor": "forged",
                "reason": "test",
                "created_at": "2026-01-01T00:00:00Z",
                "original_status": "FAIL",
            },
        )
        self.assertEqual(review.status_code, 403)
        config = self.client.post("/api/v1/config/policies.json", headers=auditor, json={})
        self.assertEqual(config.status_code, 403)

    def test_reviewer_action_uses_authenticated_actor_not_x_actor(self):
        response = self.client.post(
            "/api/v1/reviews",
            headers=self.headers(REVIEWER),
            json={
                "claim_id": "CG-TEST",
                "rule_id": "R001",
                "action": "request_information",
                "actor": "forged",
                "reason": "test",
                "created_at": "2026-01-01T00:00:00Z",
                "original_status": "FAIL",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        events = self.client.get("/api/v1/audit/events", headers=self.headers(REVIEWER)).json()["events"]
        self.assertEqual(events[0]["actor"], "Reviewer One")

    def test_administrator_can_access_admin_route_with_bearer_token(self):
        response = self.client.get("/api/v1/config/rules.json", headers=self.headers(ADMIN))
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
