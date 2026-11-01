"""P2.5: password hashes use today's scrypt cost, and older ones are upgraded at sign-in."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from api_app import accounts
from api_app.accounts import UserStore

PASSWORD = "a long enough password"


class PasswordHashTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = UserStore(Path(self.temp_dir.name) / "users.sqlite3")

    def stored_hash(self, email: str) -> str:
        return self.store.sql.query_one("SELECT password_hash FROM users WHERE email = ?", (email,))[0]

    def test_a_cheaper_hash_is_upgraded_at_the_next_sign_in(self):
        with mock.patch.object(accounts, "_SCRYPT_N", 2**12):
            self.store.create_user("old@example.org", "Old", "reviewer", PASSWORD)
        self.assertTrue(self.stored_hash("old@example.org").startswith("scrypt$4096$"))

        self.assertEqual(self.store.authenticate("old@example.org", PASSWORD)[1], "ok")
        upgraded = self.stored_hash("old@example.org")
        self.assertTrue(upgraded.startswith(f"scrypt${accounts._SCRYPT_N}$"), upgraded[:20])
        self.assertEqual(self.store.authenticate("old@example.org", PASSWORD)[1], "ok")

    def test_a_wrong_password_never_rewrites_the_hash(self):
        with mock.patch.object(accounts, "_SCRYPT_N", 2**12):
            self.store.create_user("old@example.org", "Old", "reviewer", PASSWORD)
        before = self.stored_hash("old@example.org")
        self.assertEqual(self.store.authenticate("old@example.org", "not the password!!")[1], "wrong_password")
        self.assertEqual(self.stored_hash("old@example.org"), before)

    def test_production_cost_is_the_planned_one(self):
        with mock.patch.dict("os.environ", {"CLAIMGUARD_SCRYPT_N": ""}):
            self.assertEqual(accounts.scrypt_cost_from_environment(), 2**17)
