"""P2.1, P2.3, G6 and E5: records at rest are encrypted, keys rotate, backups restore, old rows migrate.

Proof for the plan's check "pg_dump contains no plaintext IDs or notes": every text in the app's
tables, and in the local read cache, is searched for the claim's patient and member identifiers,
its notes, a rejection reason and a document's text."""

import json
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from api_app.main import create_app
from keys import KeyUnavailable, LocalKeyProvider, seal, unseal
from keys import backup as key_backup
from keys import vault
from keys.reencrypt import run as reencrypt

from tests import pg_support
from tests.security.support import closing_database
from tests.evidence_fixtures import make_pdf
from tests.security.support import TOKENS, clean_claims, headers

REASON = "Rejected: the member's coverage was cancelled on 2026-02-01 (secret reason text)."
DOCUMENT_TEXT = "Prior authorization approved for the knee arthroscopy procedure"


def new_provider(previous: LocalKeyProvider | None = None) -> LocalKeyProvider:
    master = secrets.token_urlsafe(48).encode()
    provider = LocalKeyProvider(master, previous._master if previous else None)
    provider._master = master  # kept by the test only, to build the next rotation
    return provider


def database_texts(url: str) -> str:
    """Every text and JSON value in the app schema, as one string: what a pg_dump would show."""
    with pg_support.psycopg.connect(url) as connection:
        tables = [row[0] for row in connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'app'")]
        parts = []
        for table in tables:
            for row in connection.execute(f"SELECT * FROM app.{table}"):
                parts.extend(json.dumps(value, default=str) for value in row)
    return "\n".join(parts)


def cache_texts(path: Path) -> str:
    with closing(sqlite3.connect(path)) as connection:
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return "\n".join(str(value) for table in tables for row in connection.execute(f"SELECT * FROM {table}") for value in row)


@pg_support.requires_postgres
class EncryptionAtRestTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(vault.configure, None)
        self.audit_log_path = Path(self.temp_dir.name) / "audit.jsonl"
        from db.connection import database
        self.addCleanup(lambda: database(pg_support.app_database_url(self.audit_log_path)).close())
        self.provider = new_provider()
        self.claim = clean_claims()[0]
        self.claim_id = self.claim["claim_id"]
        self.secrets_in_claim = [self.claim["patient_id"], self.claim["member_id"], self.claim["notes"]]

    def app(self, provider):
        return create_app(audit_log_path=self.audit_log_path, key_provider=provider,
                          auth_tokens={token: principal for token, principal in TOKENS.values()},
                          load_models_from_environment=False)

    def fill(self, client):
        response = client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.claim)}, headers=headers("rev1"))
        self.assertEqual(response.status_code, 200, response.text[:300])
        decision = client.post(f"/api/v1/claims/{self.claim_id}/workflow/decision", headers=headers("rev1"),
                               json={"decision": "reject", "reason": REASON, "notes": REASON})
        self.assertEqual(decision.status_code, 200, decision.text[:300])
        import base64

        upload = client.post(f"/api/v1/claims/{self.claim_id}/documents", headers=headers("rev1"), json={
            "attachment_id": "DOC-1", "filename": "knee-authorization-letter.pdf",
            "content_base64": base64.b64encode(make_pdf([DOCUMENT_TEXT])).decode()})
        self.assertIn(upload.status_code, (200, 201), upload.text[:300])

    def test_nothing_sensitive_is_readable_in_the_database_or_the_cache(self):
        with TestClient(self.app(self.provider)) as client:
            self.fill(client)
            # ...while the app reads it all back
            self.assertEqual(client.get(f"/api/v1/claims/{self.claim_id}", headers=headers("rev1")).json()["claim"], self.claim)
            workflow = client.get(f"/api/v1/claims/{self.claim_id}/workflow", headers=headers("rev1")).json()
            self.assertEqual(workflow["rejection"]["reason"], REASON)
            documents = client.get(f"/api/v1/claims/{self.claim_id}/documents", headers=headers("rev1")).json()
            self.assertIn("knee-authorization-letter.pdf", json.dumps(documents))

        stored = database_texts(pg_support.app_database_url(self.audit_log_path))
        cached = cache_texts(self.audit_log_path.parent / "read_cache.sqlite3")
        for secret in [*self.secrets_in_claim, REASON, "knee arthroscopy", "knee-authorization-letter"]:
            self.assertNotIn(secret, stored, f"{secret!r} is readable in PostgreSQL")
            self.assertNotIn(secret, cached, f"{secret!r} is readable in the read cache")
        self.assertIn(self.claim_id, stored)  # lookup columns stay readable (review G4)
        self.assertIn(self.claim["payer_id"], stored)

    def test_without_the_key_reads_fail_clearly_and_change_nothing(self):
        with TestClient(self.app(self.provider)) as client:
            self.fill(client)
        with TestClient(self.app(new_provider())) as client:  # a different master key
            response = client.get(f"/api/v1/claims/{self.claim_id}", headers=headers("rev1"))
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "key_unavailable")

    def test_existing_plaintext_rows_are_encrypted_in_place_and_can_be_turned_back(self):
        with TestClient(self.app(None)) as client:  # before encryption was turned on
            self.fill(client)
        url = pg_support.app_database_url(self.audit_log_path)
        self.assertIn(self.claim["patient_id"], database_texts(url))

        changed = reencrypt(url, self.provider, batch=2, report=lambda line: None)
        self.assertGreater(changed["claims.claim"], 0)
        self.assertNotIn(self.claim["patient_id"], database_texts(url))
        self.assertEqual(sum(reencrypt(url, self.provider, report=lambda line: None).values()), 0)  # idempotent

        with TestClient(self.app(self.provider)) as client:
            self.assertEqual(client.get(f"/api/v1/claims/{self.claim_id}", headers=headers("rev1")).json()["claim"], self.claim)

        reencrypt(url, self.provider, decrypt=True, report=lambda line: None)  # the way back
        self.assertIn(self.claim["patient_id"], database_texts(url))

    def test_an_interrupted_run_can_simply_be_started_again(self):
        from unittest import mock

        import keys.reencrypt as module

        claims = clean_claims()[:5]
        with TestClient(self.app(None)) as client:
            response = client.post("/api/v1/ingest/jsonl", headers=headers("rev1"),
                                   json={"text": "\n".join(json.dumps(claim) for claim in claims)})
            self.assertEqual(response.status_code, 200, response.text[:300])
        url = pg_support.app_database_url(self.audit_log_path)
        real_seal, calls = module.seal, []

        def failing_seal(*args, **kwargs):
            calls.append(1)
            if len(calls) == 3:
                raise RuntimeError("the run is killed here")
            return real_seal(*args, **kwargs)

        with mock.patch.object(module, "seal", failing_seal), self.assertRaises(RuntimeError):
            reencrypt(url, self.provider, batch=2, report=lambda line: None)
        with pg_support.psycopg.connect(url) as connection:
            sealed = [vault.is_sealed(row[0]) for row in connection.execute("SELECT claim FROM app.claims ORDER BY claim_id")]
        self.assertEqual(sum(sealed), 2)  # the first batch was committed, the killed one rolled back
        changed = reencrypt(url, self.provider, batch=2, report=lambda line: None)
        self.assertEqual(changed["claims.claim"], len(claims) - 2)
        for claim in claims:
            self.assertNotIn(claim["patient_id"], database_texts(url))

    def test_with_require_sealed_a_plaintext_row_is_refused(self):
        from unittest import mock

        with TestClient(self.app(None)) as client:
            self.fill(client)
        with mock.patch.dict("os.environ", {"CLAIMGUARD_REQUIRE_SEALED": "true"}), TestClient(self.app(self.provider)) as client:
            response = client.get(f"/api/v1/claims/{self.claim_id}", headers=headers("rev1"))
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "key_unavailable")
            reencrypt(pg_support.app_database_url(self.audit_log_path), self.provider, report=lambda line: None)
            self.assertEqual(client.get(f"/api/v1/claims/{self.claim_id}", headers=headers("rev1")).json()["claim"], self.claim)

    def test_a_kek_rotation_rewraps_without_reencrypting(self):
        with TestClient(self.app(self.provider)) as client:
            self.fill(client)
        url = pg_support.app_database_url(self.audit_log_path)
        rotated = new_provider(previous=self.provider)
        changed = reencrypt(url, rotated, report=lambda line: None)
        self.assertGreater(changed["claims.claim"], 0)
        with TestClient(self.app(LocalKeyProvider(rotated._master))) as client:  # the old key is gone now
            self.assertEqual(client.get(f"/api/v1/claims/{self.claim_id}", headers=headers("rev1")).json()["claim"], self.claim)


class SealTests(unittest.TestCase):
    def test_a_ciphertext_moved_to_another_record_does_not_decrypt(self):
        provider = new_provider()
        sealed = seal({"patient_id": "PAT-1"}, "claims/CG-1/claim", provider)
        self.assertEqual(unseal(sealed, "claims/CG-1/claim", provider), {"patient_id": "PAT-1"})
        with self.assertRaises(KeyUnavailable):
            unseal(sealed, "claims/CG-2/claim", provider)
        with self.assertRaises(KeyUnavailable):
            unseal(sealed[:-4] + "AAAA", "claims/CG-1/claim", provider)

    def test_each_record_gets_its_own_data_key_and_nonce(self):
        provider = new_provider()
        first, second = (seal("same", "x", provider) for _ in range(2))
        self.assertNotEqual(first.split(":")[2:], second.split(":")[2:])

    def test_purpose_keys_are_separate(self):
        provider = new_provider()
        self.assertNotEqual(provider.keyed_hash("email", "a@b.org"), provider.keyed_hash("reason", "a@b.org"))
        from datetime import date

        self.assertNotEqual(provider.keyed_hash("client", "10.0.0.1", day=date(2026, 10, 24)),
                            provider.keyed_hash("client", "10.0.0.1", day=date(2026, 10, 25)))


@pg_support.requires_postgres
class KeyBackupTests(unittest.TestCase):
    PASSPHRASE = b"a long passphrase for the key backup"

    def test_a_backup_restores_the_keys_and_decrypts_a_stored_claim(self):
        master = secrets.token_urlsafe(48)
        backup = key_backup.export_backup(master, None, self.PASSPHRASE)
        self.assertNotIn(master, json.dumps(backup))
        provider = LocalKeyProvider(master.encode())
        with tempfile.TemporaryDirectory() as folder:
            url = closing_database(self, folder)
            claim = clean_claims()[0]
            with pg_support.psycopg.connect(url, autocommit=True) as connection:
                connection.execute(
                    "INSERT INTO app.claims (claim_id, seq, claim, evaluation, batch_id) VALUES (%s, 1, %s, '[]', 'b')",
                    (claim["claim_id"], json.dumps(seal(claim, f"claims/{claim['claim_id']}/claim", provider))))
            report = key_backup.drill(backup, self.PASSPHRASE, url)
        self.assertIn(f"the backup decrypts stored claim {claim['claim_id']}", report)

    def test_a_wrong_passphrase_or_a_changed_backup_does_not_open(self):
        backup = key_backup.export_backup(secrets.token_urlsafe(48), None, self.PASSPHRASE)
        with self.assertRaises(SystemExit):
            key_backup.open_backup(backup, b"not the passphrase at all")
        with self.assertRaises(SystemExit):
            key_backup.open_backup({**backup, "kek_id": "kforged00"}, self.PASSPHRASE)

    def test_two_shares_rebuild_the_backup_and_one_alone_reveals_nothing(self):
        master = secrets.token_urlsafe(48)
        backup = key_backup.export_backup(master, None, self.PASSPHRASE)
        first, second = key_backup.split(backup)
        self.assertEqual(key_backup.combine(first, second), backup)
        self.assertNotIn(backup["ciphertext"], json.dumps(first))
        with self.assertRaises(SystemExit):
            key_backup.combine(first, first)


class ToolImportTests(unittest.TestCase):
    def test_every_security_tool_starts_on_its_own(self):
        """The command-line tools import keys before audit, the app the other way round: both must work."""
        import subprocess
        import sys

        src = Path(__file__).resolve().parents[2] / "src"
        for module in ("keys", "keys.backup", "keys.reencrypt", "db.backup", "audit.epochs"):
            with self.subTest(module):
                result = subprocess.run([sys.executable, "-c", f"import {module}"], cwd=src, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr[-500:])


class PepperRotationTests(unittest.TestCase):
    """Review G3: after a master key rotation, hashes made under the old pepper still match."""

    def setUp(self):
        self.addCleanup(vault.configure, None)

    def test_old_hashes_match_during_a_rotation_and_new_ones_use_the_new_pepper(self):
        from keys.hashing import client_hash_candidates, keyed_hash, keyed_hash_matches

        old = new_provider()
        vault.configure(old)
        stored = keyed_hash("reason", REASON)
        rotated = new_provider(previous=old)
        vault.configure(rotated)
        self.assertTrue(keyed_hash_matches("reason", REASON, stored))
        self.assertFalse(keyed_hash_matches("reason", "another reason", stored))
        self.assertTrue(keyed_hash("reason", REASON).startswith(rotated.pepper_id + ":"))
        self.assertEqual([c.split(":")[0] for c in client_hash_candidates("10.0.0.1")], [rotated.pepper_id, old.pepper_id])
        vault.configure(LocalKeyProvider(rotated._master))  # rotation finished: the old pepper is gone
        self.assertFalse(keyed_hash_matches("reason", REASON, stored))


@pg_support.requires_postgres
class PepperRotationLockoutTests(unittest.TestCase):
    def test_a_lockout_made_under_the_old_pepper_still_holds_after_a_rotation(self):
        from api_app.accounts import MAX_FAILED_LOGINS, UserStore
        from db.connection import acting_as

        self.addCleanup(vault.configure, None)
        with tempfile.TemporaryDirectory() as folder:
            url = pg_support.app_login_url(closing_database(self, folder))
            old = new_provider()
            vault.configure(old)
            store = UserStore(url)
            with acting_as("system", "test"):
                store.create_user("rotate@sectest.example", "Rotate", "reviewer", "a long enough password")
            for _ in range(MAX_FAILED_LOGINS):
                store.authenticate("rotate@sectest.example", "wrong password here", "10.1.2.3")
            vault.configure(new_provider(previous=old))
            _, outcome = store.authenticate("rotate@sectest.example", "a long enough password", "10.1.2.3")
            self.assertEqual(outcome, "locked")
            _, elsewhere = store.authenticate("rotate@sectest.example", "a long enough password", "10.9.9.9")
            self.assertEqual(elsewhere, "ok")


class KeyFileAndSharesTests(unittest.TestCase):
    PASSPHRASE = "a long passphrase for the key file"

    def test_the_master_key_can_come_from_an_encrypted_file(self):
        import os
        from unittest import mock

        from keys.provider import provider_from_environment

        master = secrets.token_urlsafe(48)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "master-key.json"
            path.write_text(json.dumps(key_backup.export_backup(master, None, self.PASSPHRASE.encode())), encoding="utf-8")
            self.assertNotIn(master, path.read_text(encoding="utf-8"))
            base = {"CLAIMGUARD_MASTER_KEY": "", "CLAIMGUARD_MASTER_KEY_FILE": str(path)}
            with mock.patch.dict(os.environ, {**base, "CLAIMGUARD_MASTER_KEY_PASSPHRASE": self.PASSPHRASE}):
                self.assertEqual(provider_from_environment().kek_id, LocalKeyProvider(master.encode()).kek_id)
            with mock.patch.dict(os.environ, {**base, "CLAIMGUARD_MASTER_KEY_PASSPHRASE": "a wrong passphrase, long"}),                     self.assertRaises(KeyUnavailable):
                provider_from_environment()
            with mock.patch.dict(os.environ, {**base, "CLAIMGUARD_MASTER_KEY": master}), self.assertRaises(KeyUnavailable):
                provider_from_environment()  # both at once is a mistake

    def test_any_three_of_five_shares_rebuild_the_backup_and_two_do_not(self):
        import itertools

        backup = key_backup.export_backup(secrets.token_urlsafe(48), None, b"a long passphrase for the backup")
        shares = key_backup.split(backup, shares=5, threshold=3)
        for chosen in itertools.combinations(shares, 3):
            self.assertEqual(key_backup.combine(*chosen), backup)
        with self.assertRaises(SystemExit):
            key_backup.combine(*shares[:2])
        forged = {**shares[0], "threshold": 2}  # lying about the threshold does not help
        with self.assertRaises(SystemExit):
            key_backup.combine(forged, shares[1])
