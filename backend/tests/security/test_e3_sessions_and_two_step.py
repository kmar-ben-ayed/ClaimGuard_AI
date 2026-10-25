"""Review E3: two-step sign-in (TOTP) for accounts, required for administrators; the idle
timeout; the list of one's own sessions and signing out everywhere."""

import os
import time
import unittest
from unittest import mock

from api_app import totp
from api_app.accounts import UserStore
from db.connection import acting_as

from tests import pg_support
from tests.security.support import ApiTestCase

PASSWORD = "a long enough password"


class TotpTests(unittest.TestCase):
    def test_a_code_works_once_and_tolerates_one_step_of_drift(self):
        secret = totp.new_secret()
        now = 1_800_000_000
        code = totp.code_at(secret, now)
        step = totp.accepted_step(secret, code, None, now)
        self.assertIsNotNone(step)
        self.assertIsNone(totp.accepted_step(secret, code, step, now))  # replay
        self.assertIsNotNone(totp.accepted_step(secret, totp.code_at(secret, now - 30), None, now))
        self.assertIsNone(totp.accepted_step(secret, totp.code_at(secret, now - 90), None, now))
        self.assertIsNone(totp.accepted_step(secret, "12345", None, now))

    def test_the_rfc_6238_reference_value(self):
        # RFC 6238 appendix B, SHA-1, T = 59 s: 94287082 (8 digits), so 287082 with 6.
        import base64

        secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
        self.assertEqual(totp.code_at(secret, 59), "287082")


class AccountTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.store = UserStore(pg_support.app_login_url(pg_support.app_database_url(self.audit_log_path)))
        with acting_as("system", "test"):
            self.admin = self.store.create_user("admin@sectest.example", "Admin", "administrator", PASSWORD)

    def sign_in(self, code: str | None = None):
        return self.client.post("/api/v1/auth/login", json={
            "email": "admin@sectest.example", "password": PASSWORD, **({"code": code} if code else {})})

    def bearer(self, response) -> dict[str, str]:
        self.client.cookies.clear()
        return {"Authorization": f"Bearer {response.json()['token']}"}

    def enable_two_step(self, who: dict[str, str]) -> tuple[str, list[str]]:
        started = self.client.post("/api/v1/auth/two-step/start", headers=who).json()
        self.assertTrue(started["otpauth_uri"].startswith("otpauth://totp/ClaimGuard:"))
        confirmed = self.client.post("/api/v1/auth/two-step/confirm", headers=who,
                                     json={"code": totp.code_at(started["secret"])})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        return started["secret"], confirmed.json()["recovery_codes"]

    def test_with_two_step_on_a_password_alone_does_not_sign_in(self):
        who = self.bearer(self.sign_in())
        secret, recovery = self.enable_two_step(who)
        self.assertEqual(len(recovery), 8)

        self.assertEqual(self.sign_in().json()["code"], "two_step_required")
        self.assertEqual(self.sign_in("000000").json()["code"], "two_step_failed")
        self.assertEqual(self.sign_in(recovery[0]).status_code, 200)
        self.assertEqual(self.sign_in(recovery[0]).json()["code"], "two_step_failed")  # one use only
        later = time.time() + 60  # a later code: the first one was spent confirming
        with mock.patch("api_app.totp.time.time", return_value=later):
            self.assertEqual(self.sign_in(totp.code_at(secret, later)).status_code, 200)

    def test_administrators_need_two_step_for_admin_actions(self):
        with mock.patch.dict(os.environ, {"CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP": "true"}):
            who = self.bearer(self.sign_in())
            refused = self.client.get("/api/v1/users", headers=who)
            self.assertEqual(refused.status_code, 403)
            self.assertEqual(refused.json()["code"], "two_step_required")
            self.assertIn(self.client.get("/api/v1/claims", headers=who).status_code, (200, 404))  # reading still works
            secret, _recovery = self.enable_two_step(who)
            later = time.time() + 60
            with mock.patch("api_app.totp.time.time", return_value=later):
                again = self.bearer(self.sign_in(totp.code_at(secret, later)))
            self.assertEqual(self.client.get("/api/v1/users", headers=again).status_code, 200)

    def test_sessions_are_listed_and_signing_out_everywhere_ends_them_all(self):
        first, second = self.bearer(self.sign_in()), self.bearer(self.sign_in())
        sessions = self.client.get("/api/v1/auth/sessions", headers=second).json()["sessions"]
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sum(s["current"] for s in sessions), 1)
        self.assertEqual(self.client.post("/api/v1/auth/sessions/revoke-all", headers=second).json()["sessions"], 2)
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=first).status_code, 401)
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=second).status_code, 401)

    def test_a_session_left_idle_ends(self):
        who = self.bearer(self.sign_in())
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=who).status_code, 200)
        with pg_support.psycopg.connect(pg_support.app_database_url(self.audit_log_path), autocommit=True) as db:
            db.execute("UPDATE app.sessions SET last_seen_at = now() - interval '31 minutes'")
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=who).status_code, 401)

    def test_an_administrator_can_reset_a_lost_phone(self):
        who = self.bearer(self.sign_in())
        self.enable_two_step(who)
        with acting_as("system", "test"):
            other = self.store.create_user("other-admin@sectest.example", "Other", "administrator", PASSWORD)
        signed = self.client.post("/api/v1/auth/login", json={"email": "other-admin@sectest.example", "password": PASSWORD})
        reset = self.client.post(f"/api/v1/users/{self.admin['user_id']}/two-step/reset", headers=self.bearer(signed))
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(self.sign_in().status_code, 200)  # password alone again, to set it up anew
        self.assertTrue(other["user_id"])


class HardeningNoteTests(AccountTests):
    """The three notes of the 2026-10-25 security review."""

    def test_a_working_authenticator_cannot_be_replaced_without_its_code(self):
        who = self.bearer(self.sign_in())
        self.enable_two_step(who)
        for path in ("/api/v1/auth/two-step/start", "/api/v1/auth/two-step/confirm"):
            refused = self.client.post(path, headers=who, json={"code": "123456"})
            self.assertEqual(refused.status_code, 409, path)
            self.assertEqual(refused.json()["code"], "two_step_already_on")

    def test_wrong_codes_count_toward_the_account_lockout_even_with_the_right_password(self):
        who = self.bearer(self.sign_in())
        secret, _recovery = self.enable_two_step(who)
        with mock.patch("api_app.accounts.ACCOUNT_LOCK_THRESHOLD", 3):
            for _ in range(3):
                self.assertEqual(self.sign_in("000000").json()["code"], "two_step_failed")
        later = time.time() + 60
        with mock.patch("api_app.totp.time.time", return_value=later):
            locked = self.sign_in(totp.code_at(secret, later))  # the right code now: the account is locked
        self.assertEqual(locked.status_code, 401)
        self.assertEqual(locked.json()["code"], "login_failed")


class SealTwiceTests(unittest.TestCase):
    def test_a_value_that_looks_sealed_is_still_encrypted_for_this_record(self):
        import secrets as random

        from keys import LocalKeyProvider, seal, unseal

        provider = LocalKeyProvider(random.token_urlsafe(48).encode())
        other = seal("patient secret", "claims/A/claim", provider)
        stored = seal(other, "claims/B/claim", provider)  # copied into another record
        self.assertNotEqual(stored, other)
        self.assertEqual(unseal(stored, "claims/B/claim", provider), other)  # B holds only the opaque text
