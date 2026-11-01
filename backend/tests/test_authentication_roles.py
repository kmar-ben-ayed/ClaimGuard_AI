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
                "reason": "test",
                "created_at": "2026-01-01T00:00:00Z",
                "original_status": "FAIL",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        events = self.client.get("/api/v1/audit/events", headers=self.headers(REVIEWER)).json()["events"]
        self.assertEqual(events[0]["actor"], "Reviewer One")
        # The body cannot even name an actor (security plan P4.4): the field no longer exists.
        forged = self.client.post("/api/v1/reviews", headers=self.headers(REVIEWER), json={
            "claim_id": "CG-TEST", "rule_id": "R001", "action": "request_information", "actor": "forged",
            "reason": "test", "created_at": "2026-01-01T00:00:00Z", "original_status": "FAIL"})
        self.assertEqual(forged.status_code, 422)

    def test_administrator_can_access_admin_route_with_bearer_token(self):
        response = self.client.get("/api/v1/config/rules.json", headers=self.headers(ADMIN))
        self.assertEqual(response.status_code, 200)

    def test_legacy_routes_require_authentication(self):
        self.assertEqual(self.client.post("/api/fhir/ingest", content=b"{}").status_code, 401)
        self.assertEqual(self.client.post("/api/fhir/validate", content=b"{}").status_code, 401)
        self.assertEqual(self.client.get("/api/datasets/development").status_code, 401)
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        authorized = self.client.get("/api/datasets/development?limit=1", headers=self.headers(REVIEWER))
        self.assertEqual(authorized.status_code, 200)

    def test_auditor_is_read_only(self):
        auditor = self.headers(AUDITOR)
        for path, body in (
            ("/api/v1/ingest/jsonl", {"text": "{}"}),
            ("/api/v1/claims/evaluate", {"claim": {}}),
            ("/api/v1/explanations", {"claim": {}, "rule_id": "R001"}),
            ("/api/v1/fhir/validate", {"text": "{}"}),
        ):
            self.assertEqual(self.client.post(path, headers=auditor, json=body).status_code, 403, path)
        self.assertEqual(self.client.get("/api/v1/claims/CG-TEST/documents", headers=auditor).status_code, 200)

    def test_auditor_can_sign_out(self):
        response = self.client.post("/api/v1/auth/logout", headers=self.headers(AUDITOR))
        self.assertEqual(response.status_code, 200)

    def test_every_role_can_read_the_audit_trail_with_bearer_token(self):
        for token in (AUDITOR, REVIEWER, ADMIN):
            self.assertEqual(self.client.get("/api/v1/audit/events", headers=self.headers(token)).status_code, 200)
            self.assertEqual(self.client.get("/api/v1/audit/verify", headers=self.headers(token)).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/audit/events").status_code, 401)

    def test_cors_preflight_is_not_blocked_by_authentication(self):
        response = self.client.options(
            "/api/v1/auth/me",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("access-control-allow-origin"), "http://localhost:5173")

    def test_refusals_carry_cors_headers_so_the_browser_can_read_them(self):
        origin = {"Origin": "http://localhost:5173"}
        unauthenticated = self.client.get("/api/v1/claims", headers=origin)
        forbidden = self.client.post("/api/v1/ingest/jsonl", headers={**origin, **self.headers(AUDITOR)}, json={"text": "{}"})
        for response, status in ((unauthenticated, 401), (forbidden, 403)):
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.headers.get("access-control-allow-origin"), "http://localhost:5173")


if __name__ == "__main__":
    unittest.main()
