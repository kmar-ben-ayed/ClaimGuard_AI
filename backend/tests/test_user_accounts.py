import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from api_app import accounts  # noqa: E402
from api_app.accounts import UserStore, hash_password, verify_password  # noqa: E402
from api_app.main import create_app  # noqa: E402
from api_app.security import Principal  # noqa: E402

ADMIN_TOKEN = "break-glass-admin-token-123"
PASSWORD = "correct horse battery"


class UserAccountTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name) / "backend"
        shutil.copytree(BACKEND_ROOT / "rules", root / "rules")
        shutil.copytree(BACKEND_ROOT / "schemas", root / "schemas")
        shutil.copytree(BACKEND_ROOT / "data" / "development", root / "data" / "development")
        self.audit_path = root / "audit.jsonl"
        self.client = TestClient(create_app(
            backend_root=root,
            audit_log_path=self.audit_path,
            compatibility_mode=False,
            load_models_from_environment=False,
            auth_tokens={ADMIN_TOKEN: Principal("Break Glass", "administrator")},
        ))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    @staticmethod
    def bearer(token):
        return {"Authorization": f"Bearer {token}"}

    def create(self, email="reviewer@example.org", role="reviewer", token=ADMIN_TOKEN, password=PASSWORD):
        return self.client.post("/api/v1/users", headers=self.bearer(token), json={
            "email": email, "display_name": email.split("@")[0].title(), "role": role, "password": password,
        })

    def login(self, email="reviewer@example.org", password=PASSWORD):
        return self.client.post("/api/v1/auth/login", json={"email": email, "password": password})

    def audit_events(self):
        return [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()]

    def test_password_hash_round_trip_and_never_plain_text(self):
        stored = hash_password(PASSWORD)
        self.assertTrue(stored.startswith("scrypt$"))
        self.assertNotIn(PASSWORD, stored)
        self.assertTrue(verify_password(PASSWORD, stored))
        self.assertFalse(verify_password("wrong password!", stored))
        self.assertFalse(verify_password(PASSWORD, "not-a-hash"))

    def test_admin_creates_account_and_person_signs_in_directly(self):
        created = self.create(email="Reviewer@Example.org")
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["email"], "reviewer@example.org")
        self.assertNotIn("password_hash", created.json())

        session = self.login(email="reviewer@EXAMPLE.org")
        self.assertEqual(session.status_code, 200, session.text)
        me = self.client.get("/api/v1/auth/me", headers=self.bearer(session.json()["token"])).json()
        self.assertEqual((me["actor"], me["role"]), ("reviewer@example.org", "reviewer"))
        account = me["account"]
        self.assertEqual((account["email"], account["display_name"], account["role"]), ("reviewer@example.org", "Reviewer", "reviewer"))
        self.assertEqual(account["session_expires_at"], session.json()["expires_at"])
        self.assertNotIn("password_hash", account)

    def test_access_token_principal_has_no_account(self):
        me = self.client.get("/api/v1/auth/me", headers=self.bearer(ADMIN_TOKEN)).json()
        self.assertEqual(me, {"actor": "Break Glass", "role": "administrator", "account": None})

    def test_session_token_and_password_are_not_stored_in_clear(self):
        self.create()
        token = self.login().json()["token"]
        raw = (self.audit_path.with_name("users.sqlite3")).read_bytes()
        self.assertNotIn(PASSWORD.encode(), raw)
        self.assertNotIn(token.encode(), raw)
        self.assertNotIn(PASSWORD, self.audit_path.read_text(encoding="utf-8"))

    def test_only_administrators_manage_accounts(self):
        self.create()
        reviewer = self.login().json()["token"]
        self.assertEqual(self.create(email="other@example.org", token=reviewer).status_code, 403)
        self.assertEqual(self.client.get("/api/v1/users", headers=self.bearer(reviewer)).status_code, 403)
        self.assertEqual(self.client.get("/api/v1/users").status_code, 401)

    def test_rejects_weak_password_duplicate_email_and_bad_email(self):
        self.assertEqual(self.create(password="short").status_code, 422)
        self.assertEqual(self.create().status_code, 201)
        self.assertEqual(self.create().status_code, 409)
        self.assertEqual(self.create(email="not-an-email").status_code, 422)

    def test_wrong_password_unknown_email_and_lockout_share_one_message(self):
        self.create()
        unknown = self.login(email="nobody@example.org")
        wrong = self.login(password="wrong password!")
        self.assertEqual((unknown.status_code, wrong.status_code), (401, 401))
        self.assertEqual(unknown.json(), wrong.json())

        for _ in range(accounts.MAX_FAILED_LOGINS - 1):
            self.login(password="wrong password!")
        locked = self.login()
        self.assertEqual(locked.status_code, 401)
        self.assertEqual(locked.json(), wrong.json())

    def test_disabling_role_change_and_password_reset_end_sessions(self):
        user_id = self.create().json()["user_id"]
        admin = self.bearer(ADMIN_TOKEN)

        token = self.login().json()["token"]
        self.client.patch(f"/api/v1/users/{user_id}", headers=admin, json={"role": "auditor"})
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=self.bearer(token)).status_code, 401)

        token = self.login().json()["token"]
        self.client.post(f"/api/v1/users/{user_id}/password", headers=admin, json={"password": "a brand new password"})
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=self.bearer(token)).status_code, 401)
        self.assertEqual(self.login().status_code, 401)
        self.assertEqual(self.login(password="a brand new password").status_code, 200)

        token = self.login(password="a brand new password").json()["token"]
        self.client.patch(f"/api/v1/users/{user_id}", headers=admin, json={"active": False})
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=self.bearer(token)).status_code, 401)
        self.assertEqual(self.login(password="a brand new password").status_code, 401)

    def test_last_active_administrator_cannot_be_demoted_or_disabled(self):
        admin_id = self.create(email="admin@example.org", role="administrator").json()["user_id"]
        demote = self.client.patch(f"/api/v1/users/{admin_id}", headers=self.bearer(ADMIN_TOKEN), json={"role": "reviewer"})
        disable = self.client.patch(f"/api/v1/users/{admin_id}", headers=self.bearer(ADMIN_TOKEN), json={"active": False})
        self.assertEqual((demote.status_code, disable.status_code), (409, 409))
        self.create(email="second@example.org", role="administrator")
        allowed = self.client.patch(f"/api/v1/users/{admin_id}", headers=self.bearer(ADMIN_TOKEN), json={"role": "reviewer"})
        self.assertEqual(allowed.status_code, 200)

    def test_logout_revokes_the_session(self):
        self.create()
        token = self.login().json()["token"]
        self.assertEqual(self.client.post("/api/v1/auth/logout", headers=self.bearer(token)).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=self.bearer(token)).status_code, 401)

    def test_expired_session_is_rejected(self):
        self.create()
        token = self.login().json()["token"]
        with closing(sqlite3.connect(self.audit_path.with_name("users.sqlite3"))) as db, db:
            db.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=self.bearer(token)).status_code, 401)

    def test_account_events_are_audited_with_the_acting_administrator(self):
        user_id = self.create().json()["user_id"]
        self.login(password="wrong password!")
        self.login(email="nobody@example.org")
        token = self.login().json()["token"]
        self.client.patch(f"/api/v1/users/{user_id}", headers=self.bearer(ADMIN_TOKEN), json={"display_name": "Rev"})
        self.client.post(f"/api/v1/users/{user_id}/password", headers=self.bearer(ADMIN_TOKEN), json={"password": "another long password"})
        self.client.post("/api/v1/auth/logout", headers=self.bearer(token))

        events = [(e["event_type"], e["actor"]) for e in self.audit_events()]
        self.assertIn(("user_created", "Break Glass"), events)
        self.assertIn(("login_failed", "anonymous"), events)
        self.assertIn(("login_succeeded", "reviewer@example.org"), events)
        self.assertIn(("user_updated", "Break Glass"), events)
        self.assertIn(("user_password_reset", "Break Glass"), events)
        unknown = next(e for e in self.audit_events() if e["claim_id"] == "user:unknown")
        self.assertNotIn("nobody@example.org", json.dumps(unknown))
        self.assertEqual(len(unknown["payload"]["email_hash"]), 64)

    def test_store_rejects_unknown_role(self):
        store = UserStore(Path(self.temp_dir.name) / "store.sqlite3")
        with self.assertRaises(accounts.AccountError):
            store.create_user("x@example.org", "X", "superuser", PASSWORD)

    def test_one_address_spraying_many_accounts_is_throttled(self):
        self.client.app.state.login_throttle = accounts.LoginThrottle(limit=3)
        self.create()
        for number in range(3):
            self.assertEqual(self.login(email=f"guess{number}@example.org").status_code, 401)
        # Blocked now, even with the right password, and before any password is checked.
        blocked = self.login()
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()["code"], "too_many_attempts")
        limited = [e for e in self.audit_events() if e["event_type"] == "login_rate_limited"]
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["payload"]["failures"], 3)

    def test_successful_sign_ins_do_not_count_toward_the_throttle(self):
        self.client.app.state.login_throttle = accounts.LoginThrottle(limit=2)
        self.create()
        for _ in range(4):
            self.assertEqual(self.login().status_code, 200)

    def test_throttle_forgets_failures_after_the_window(self):
        throttle = accounts.LoginThrottle(limit=2)
        with mock.patch("api_app.accounts.time.monotonic", return_value=1000.0):
            throttle.record_failure("10.0.0.1")
            throttle.record_failure("10.0.0.1")
            self.assertTrue(throttle.blocked("10.0.0.1"))
            self.assertFalse(throttle.blocked("10.0.0.2"))
        with mock.patch("api_app.accounts.time.monotonic", return_value=1000.0 + throttle.window + 1):
            self.assertFalse(throttle.blocked("10.0.0.1"))

    def test_removed_header_tokens_and_x_actor_grant_nothing(self):
        user_id = self.create().json()["user_id"]
        legacy = {"X-Admin-Token": ADMIN_TOKEN, "X-Reviewer-Token": ADMIN_TOKEN, "X-Actor": "forged"}
        self.assertEqual(self.client.get("/api/v1/users", headers=legacy).status_code, 401)
        self.client.patch(f"/api/v1/users/{user_id}", headers={**self.bearer(ADMIN_TOKEN), "X-Actor": "forged"},
                          json={"display_name": "Renamed"})
        updated = [e for e in self.audit_events() if e["event_type"] == "user_updated"]
        self.assertEqual(updated[0]["actor"], "Break Glass")


class CreateUserScriptTests(unittest.TestCase):
    def test_script_creates_an_administrator(self):
        import create_user

        with tempfile.TemporaryDirectory() as temp:
            backend = Path(temp)
            env = {"CLAIMGUARD_AUDIT_LOG": str(backend / "outputs" / "audit.jsonl"), "CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT": "false"}
            argv = ["create_user.py", "--email", "first@example.org", "--name", "First Admin"]
            with mock.patch.object(create_user, "BACKEND_ROOT", backend), mock.patch.dict("os.environ", env), \
                    mock.patch.object(sys, "argv", argv), mock.patch("getpass.getpass", return_value=PASSWORD):
                self.assertEqual(create_user.main(), 0)
            store = UserStore(backend / "outputs" / "users.sqlite3")
            self.assertEqual([(u["email"], u["role"]) for u in store.list_users()], [("first@example.org", "administrator")])
            self.assertEqual(store.authenticate("first@example.org", PASSWORD)[1], "ok")

    def test_reset_password_recovers_a_locked_out_account(self):
        import create_user

        with tempfile.TemporaryDirectory() as temp:
            backend = Path(temp)
            store = UserStore(backend / "outputs" / "users.sqlite3")
            store.create_user("first@example.org", "First Admin", "administrator", PASSWORD)
            token, _ = store.create_session(store.find_by_email("first@example.org")["user_id"])
            for _ in range(accounts.MAX_FAILED_LOGINS):
                store.authenticate("first@example.org", "wrong password!")
            self.assertEqual(store.authenticate("first@example.org", PASSWORD)[1], "locked")

            audit = backend / "outputs" / "audit.jsonl"
            env = {"CLAIMGUARD_AUDIT_LOG": str(audit), "CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT": "false"}
            argv = ["create_user.py", "--reset-password", "--email", "First@Example.org"]
            with mock.patch.object(create_user, "BACKEND_ROOT", backend), mock.patch.dict("os.environ", env), \
                    mock.patch.object(sys, "argv", argv), mock.patch("getpass.getpass", return_value="a recovered password"):
                self.assertEqual(create_user.main(), 0)

            self.assertEqual(store.authenticate("first@example.org", "a recovered password")[1], "ok")
            self.assertEqual(store.authenticate("first@example.org", PASSWORD)[1], "wrong_password")
            self.assertIsNone(store.user_for_session(token))
            events = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([(e["event_type"], e["actor"]) for e in events], [("user_password_reset", "create_user.py")])
            self.assertNotIn("a recovered password", audit.read_text(encoding="utf-8"))

    def test_reset_password_for_unknown_email_changes_nothing(self):
        import create_user

        with tempfile.TemporaryDirectory() as temp:
            backend = Path(temp)
            env = {"CLAIMGUARD_AUDIT_LOG": str(backend / "outputs" / "audit.jsonl"), "CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT": "false"}
            argv = ["create_user.py", "--reset-password", "--email", "nobody@example.org"]
            with mock.patch.object(create_user, "BACKEND_ROOT", backend), mock.patch.dict("os.environ", env), \
                    mock.patch.object(sys, "argv", argv), mock.patch("getpass.getpass", return_value=PASSWORD):
                self.assertEqual(create_user.main(), 1)
            self.assertEqual(UserStore(backend / "outputs" / "users.sqlite3").list_users(), [])


if __name__ == "__main__":
    unittest.main()
