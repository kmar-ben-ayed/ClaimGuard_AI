"""Email invitations, and the two sign-in fixes: a lockout that a stranger cannot trigger
for someone else, and no timing difference that tells a locked account apart."""

import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from api_app import accounts
from api_app.accounts import UserStore
from api_app.invitations import InvitationOutboxWorker, _cipher
from api_app.main import create_app
from api_app.security import Principal
from tests import pg_support

BACKEND_ROOT = Path(__file__).resolve().parents[1]
ADMIN_TOKEN = "invitation-break-glass-admin-token"
PASSWORD = "correct horse battery"


@pg_support.requires_postgres
class InvitationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name) / "backend"
        for folder in ("rules", "schemas"):
            shutil.copytree(BACKEND_ROOT / folder, root / folder)
        self.audit_path = root / "outputs" / "audit.jsonl"
        self.url = pg_support.app_database_url(self.audit_path)
        self.env = mock.patch.dict("os.environ", {"INVITATION_OUTBOX_KEY": Fernet.generate_key().decode(),
                                                  "FRONTEND_BASE_URL": "http://localhost:8443"})
        self.env.start()
        self.client = TestClient(create_app(backend_root=root, audit_log_path=self.audit_path,
                                            load_models_from_environment=False,
                                            auth_tokens={ADMIN_TOKEN: Principal("Break Glass", "administrator")}))
        self.client.__enter__()
        self.sent: list[tuple[str, str, str]] = []
        self.worker = InvitationOutboxWorker(self.url, sender=lambda *mail: self.sent.append(mail))

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.env.stop()
        self.temp_dir.cleanup()

    def admin(self):
        return {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    def invite(self, email="new@example.org", role="reviewer", headers=None):
        return self.client.post("/api/v1/users/invitations", headers=headers or self.admin(),
                                json={"email": email, "display_name": "New Person", "role": role})

    def emailed_token(self) -> str:
        self.assertEqual(self.worker.dispatch(), 1)
        return self.sent[-1][2]

    def accept(self, token, password=PASSWORD):
        return self.client.post("/api/v1/auth/invitations/accept",
                                json={"token": token, "display_name": "New Person", "password": password})

    def test_invitee_sets_their_own_password_and_signs_in(self):
        created = self.invite()
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["status"], "pending")
        token = self.emailed_token()
        self.assertEqual(self.sent[-1][0], "new@example.org")
        accepted = self.accept(token)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["role"], "reviewer")
        login = self.client.post("/api/v1/auth/login", json={"email": "new@example.org", "password": PASSWORD})
        self.assertEqual(login.status_code, 200)
        listed = self.client.get("/api/v1/users/invitations", headers=self.admin()).json()["invitations"]
        self.assertEqual([(i["status"], i["email_status"]) for i in listed], [("accepted", "sent")])
        events = [e["event_type"] for e in pg_support.audit_events(self.audit_path)]
        self.assertIn("user_invited", events)
        self.assertIn("user_invitation_accepted", events)

    def test_a_link_works_once_and_never_after_expiry_or_revocation(self):
        self.invite()
        token = self.emailed_token()
        self.assertEqual(self.accept(token).status_code, 200)
        self.assertEqual(self.accept(token).status_code, 400)  # used

        invitation = self.invite(email="second@example.org").json()
        second = self.emailed_token()
        self.client.post(f"/api/v1/users/invitations/{invitation['invitation_id']}/revoke", headers=self.admin())
        self.assertEqual(self.accept(second).status_code, 400)  # revoked

        self.invite(email="third@example.org")
        third = self.emailed_token()
        import psycopg

        with psycopg.connect(self.url) as connection:
            connection.execute("UPDATE app.user_invitations SET created_at = now() - interval '2 days', "
                               "expires_at = now() - interval '1 day' WHERE email = 'third@example.org'")
        self.assertEqual(self.accept(third).status_code, 400)  # expired

    def test_resend_replaces_the_link(self):
        invitation = self.invite().json()
        old = self.emailed_token()
        resent = self.client.post(f"/api/v1/users/invitations/{invitation['invitation_id']}/resend", headers=self.admin())
        self.assertEqual(resent.status_code, 200, resent.text)
        new = self.emailed_token()
        self.assertNotEqual(old, new)
        self.assertEqual(self.accept(old).status_code, 400)
        self.assertEqual(self.accept(new).status_code, 200)

    def test_invitations_never_grant_administrator_and_need_an_administrator(self):
        self.assertEqual(self.invite(role="administrator").status_code, 422)
        self.invite()
        self.accept(self.emailed_token())
        reviewer = self.client.post("/api/v1/auth/login", json={"email": "new@example.org", "password": PASSWORD}).json()["token"]
        self.assertEqual(self.invite(email="x@example.org", headers={"Authorization": f"Bearer {reviewer}"}).status_code, 403)

    def test_existing_accounts_and_pending_invitations_are_not_duplicated(self):
        self.invite()
        self.assertEqual(self.invite().status_code, 409)
        self.accept(self.emailed_token())
        self.assertEqual(self.invite().status_code, 409)

    def test_the_raw_token_is_kept_only_encrypted_and_only_until_sent(self):
        self.invite()
        import psycopg

        with psycopg.connect(self.url) as connection:
            stored, = connection.execute("SELECT encrypted_token FROM app.invitation_email_outbox").fetchone()
            token_hash, = connection.execute("SELECT token_hash FROM app.user_invitations").fetchone()
        token = _cipher().decrypt(stored.encode()).decode()
        self.assertNotIn(token, stored)
        import hashlib

        self.assertEqual(token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.worker.dispatch()
        with psycopg.connect(self.url) as connection:
            self.assertIsNone(connection.execute("SELECT encrypted_token FROM app.invitation_email_outbox").fetchone()[0])
        self.assertNotIn(token, repr(pg_support.audit_events(self.audit_path)))

    def test_failed_sends_retry_later(self):
        self.invite()
        failing = InvitationOutboxWorker(self.url, sender=mock.Mock(side_effect=OSError("smtp down")))
        self.assertEqual(failing.dispatch(), 0)
        self.assertEqual(self.worker.dispatch(), 0)  # backing off: not due yet
        import psycopg

        with psycopg.connect(self.url) as connection:
            status, attempts = connection.execute("SELECT status, attempts FROM app.invitation_email_outbox").fetchone()
        self.assertEqual((status, attempts), ("pending", 1))

    def test_guessing_invitation_tokens_is_throttled(self):
        self.client.app.state.login_throttle = accounts.LoginThrottle(limit=3)
        for _ in range(3):
            self.assertEqual(self.accept("x" * 43).status_code, 400)
        self.assertEqual(self.accept("y" * 43).status_code, 429)

    def test_unconfigured_email_refuses_before_writing_anything(self):
        with mock.patch.dict("os.environ", {"INVITATION_OUTBOX_KEY": ""}):
            response = self.invite()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.client.get("/api/v1/users/invitations", headers=self.admin()).json()["invitations"], [])


@pg_support.requires_postgres
class SignInHardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = UserStore(pg_support.database_for(self.temp_dir.name))
        self.store.create_user("victim@example.org", "Victim", "reviewer", PASSWORD)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_a_stranger_cannot_lock_someone_else_out(self):
        for _ in range(accounts.MAX_FAILED_LOGINS):
            self.store.authenticate("victim@example.org", "wrong password!", client="203.0.113.9")
        self.assertEqual(self.store.authenticate("victim@example.org", PASSWORD, client="203.0.113.9")[1], "locked")
        # The real user, from their own address, signs in as usual.
        self.assertEqual(self.store.authenticate("victim@example.org", PASSWORD, client="198.51.100.4")[1], "ok")

    def test_a_distributed_attack_still_locks_the_account(self):
        for number in range(accounts.ACCOUNT_LOCK_THRESHOLD):
            self.store.authenticate("victim@example.org", "wrong password!", client=f"10.0.{number // 250}.{number % 250}")
        self.assertEqual(self.store.authenticate("victim@example.org", PASSWORD, client="198.51.100.4")[1], "locked")

    def test_the_lock_runs_out(self):
        for _ in range(accounts.MAX_FAILED_LOGINS):
            self.store.authenticate("victim@example.org", "wrong password!", client="203.0.113.9")
        later = datetime.now(timezone.utc) + accounts.LOCKOUT + timedelta(seconds=1)
        with mock.patch.object(accounts, "_now", return_value=later):
            self.assertEqual(self.store.authenticate("victim@example.org", PASSWORD, client="203.0.113.9")[1], "ok")

    def test_every_outcome_checks_one_password_hash(self):
        for _ in range(accounts.MAX_FAILED_LOGINS):
            self.store.authenticate("victim@example.org", "wrong password!", client="203.0.113.9")
        cases = {
            "unknown": ("nobody@example.org", PASSWORD, "203.0.113.9"),
            "locked": ("victim@example.org", PASSWORD, "203.0.113.9"),
            "wrong": ("victim@example.org", "wrong password!", "198.51.100.4"),
            "ok": ("victim@example.org", PASSWORD, "198.51.100.5"),
        }
        for name, (email, password, client) in cases.items():
            with self.subTest(outcome=name), mock.patch.object(accounts, "verify_password", wraps=accounts.verify_password) as checked:
                self.store.authenticate(email, password, client=client)
                self.assertEqual(checked.call_count, 1)

    def test_the_address_is_stored_only_as_a_hash(self):
        self.store.authenticate("victim@example.org", "wrong password!", client="203.0.113.9")
        import psycopg

        with psycopg.connect(self.store.sql.url) as connection:
            rows = connection.execute("SELECT * FROM app.login_failures").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("203.0.113.9", repr(rows))


if __name__ == "__main__":
    unittest.main()
