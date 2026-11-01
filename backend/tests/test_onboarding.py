"""Blobby's welcome tour status (docs/ONBOARDING.md): per account, own row only, audited first."""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from api_app.main import create_app  # noqa: E402
from api_app.security import Principal  # noqa: E402
from audit.logger import AuditWriteError  # noqa: E402
from tests import pg_support  # noqa: E402

ADMIN_TOKEN = "break-glass-admin-token-onboarding"
PASSWORD = "correct horse battery"


@pg_support.requires_postgres
class OnboardingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name) / "backend"
        for folder in ("rules", "schemas"):
            shutil.copytree(BACKEND_ROOT / folder, root / folder)
        shutil.copytree(BACKEND_ROOT / "data" / "development", root / "data" / "development")
        self.audit_path = root / "audit.jsonl"
        self.client = TestClient(create_app(
            backend_root=root, audit_log_path=self.audit_path, compatibility_mode=False,
            load_models_from_environment=False, auth_tokens={ADMIN_TOKEN: Principal("Break Glass", "administrator")}))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    @staticmethod
    def bearer(token):
        return {"Authorization": f"Bearer {token}"}

    def account(self, email, role):
        created = self.client.post("/api/v1/users", headers=self.bearer(ADMIN_TOKEN), json={
            "email": email, "display_name": email.split("@")[0].title(), "role": role, "password": PASSWORD})
        self.assertEqual(created.status_code, 201, created.text)
        session = self.client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        self.assertEqual(session.status_code, 200, session.text)
        return self.bearer(session.json()["token"])

    def test_a_new_account_has_not_seen_the_tour_then_it_is_remembered(self):
        reviewer = self.account("reviewer@example.org", "reviewer")
        first = self.client.get("/api/v1/me/onboarding", headers=reviewer)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json(), {"role": "reviewer", "last": None})
        done = self.client.post("/api/v1/me/onboarding", headers=reviewer, json={"tour_version": 1, "outcome": "completed"})
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual((done.json()["last"]["tour_version"], done.json()["last"]["outcome"]), (1, "completed"))
        # A new session (another device) still knows it.
        again = self.account_session("reviewer@example.org")
        self.assertEqual(self.client.get("/api/v1/me/onboarding", headers=again).json()["last"]["tour_version"], 1)
        # A newer tour, skipped this time.
        skipped = self.client.post("/api/v1/me/onboarding", headers=again, json={"tour_version": 2, "outcome": "skipped"})
        self.assertEqual((skipped.json()["last"]["tour_version"], skipped.json()["last"]["outcome"]), (2, "skipped"))

    def account_session(self, email):
        session = self.client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        return self.bearer(session.json()["token"])

    def test_each_account_has_its_own_status(self):
        reviewer = self.account("reviewer@example.org", "reviewer")
        auditor = self.account("auditor@example.org", "auditor")
        self.client.post("/api/v1/me/onboarding", headers=reviewer, json={"tour_version": 1, "outcome": "completed"})
        self.assertEqual(self.client.get("/api/v1/me/onboarding", headers=auditor).json(), {"role": "auditor", "last": None})

    def test_identity_comes_from_the_session_and_requests_are_strict(self):
        reviewer = self.account("reviewer@example.org", "reviewer")
        self.client.cookies.clear()  # the sign-in set a session cookie: a request without one is anonymous
        self.assertEqual(self.client.get("/api/v1/me/onboarding").status_code, 401)
        # A server access token has no account, so no tour to remember.
        self.assertEqual(self.client.get("/api/v1/me/onboarding", headers=self.bearer(ADMIN_TOKEN)).status_code, 403)
        for body in ({"tour_version": 0, "outcome": "completed"}, {"tour_version": 1, "outcome": "maybe"},
                     {"tour_version": 1, "outcome": "completed", "user_id": "0" * 32}):
            self.assertEqual(self.client.post("/api/v1/me/onboarding", headers=reviewer, json=body).status_code, 422)

    def test_finishing_is_audited_first_and_fails_when_the_audit_log_refuses(self):
        reviewer = self.account("reviewer@example.org", "reviewer")
        self.client.post("/api/v1/me/onboarding", headers=reviewer, json={"tour_version": 1, "outcome": "skipped"})
        events = [event for event in pg_support.audit_events(self.audit_path) if event["event_type"] == "onboarding_tour_finished"]
        self.assertEqual([(e["actor"], e["payload"]) for e in events], [("reviewer@example.org", {"tour_version": 1, "outcome": "skipped"})])
        logger = self.client.app.state.audit_service.logger
        with mock.patch.object(logger, "log", side_effect=AuditWriteError("down")):
            refused = self.client.post("/api/v1/me/onboarding", headers=reviewer, json={"tour_version": 2, "outcome": "completed"})
        self.assertEqual(refused.status_code, 503)
        self.assertEqual(self.client.get("/api/v1/me/onboarding", headers=reviewer).json()["last"]["tour_version"], 1)


@pg_support.requires_postgres
class SupportContactTests(unittest.TestCase):
    """The Help menu's support contact comes from the server's configuration, never the page."""

    setUp = OnboardingTests.setUp
    account = OnboardingTests.account
    bearer = staticmethod(OnboardingTests.bearer)

    def test_support_contact_is_the_configured_technical_contact_or_none(self):
        reviewer = self.account("reviewer@example.org", "reviewer")
        authoring = self.client.app.state.rule_authoring
        with mock.patch.object(authoring, "settings", mock.Mock(technical_contact="")):
            self.assertEqual(self.client.get("/api/v1/support", headers=reviewer).json(), {"contact_email": None})
        with mock.patch.object(authoring, "settings", mock.Mock(technical_contact="help@example.org")):
            self.assertEqual(self.client.get("/api/v1/support", headers=reviewer).json(), {"contact_email": "help@example.org"})
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/v1/support").status_code, 401)


if __name__ == "__main__":
    unittest.main()
