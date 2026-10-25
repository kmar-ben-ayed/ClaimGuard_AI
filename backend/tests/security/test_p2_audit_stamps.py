"""P2.2 tamper suite: epoch stamps are checked with public keys only, and every rewrite shows.

The attacker here has superuser access to the database (triggers off) but not the master key,
except where a test says otherwise."""

import json
import secrets
import tempfile
import unittest

from audit.epochs import EpochSigner, digest, stamp_body, verify_stamps
from keys import LocalKeyProvider

from tests import pg_support
from tests.security.support import closing_database

if pg_support.psycopg is not None:
    from audit.logger import AuditLogger
    from audit.pg_store import PostgresAuditStore

EVENT = ("rule_execution", "CG-1", "system", {"n": 1})


@pg_support.requires_postgres
class AuditStampTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.url = closing_database(self, self.temp_dir.name)
        self.provider = LocalKeyProvider(secrets.token_urlsafe(48).encode())
        self.root = self.provider.root_public_hex()
        self.store = PostgresAuditStore(self.url)
        self.logger, self.signer = self.start()

    def start(self, minutes: float = 60):
        logger = AuditLogger(self.store)
        signer = EpochSigner(self.store, self.provider, epoch_minutes=minutes)
        logger.signer = signer
        signer.open()
        self.addCleanup(signer.close)
        return logger, signer

    def write(self, count: int, logger=None):
        (logger or self.logger).log_batch([EVENT] * count)

    def superuser(self, statement: str, parameters=()):
        with pg_support.psycopg.connect(self.url, autocommit=True) as connection:
            connection.execute("SET session_replication_role = replica")  # what a superuser can do
            connection.execute(statement, parameters)

    def report(self, **kwargs):
        return verify_stamps(self.store, self.root, **kwargs)

    # ---------------------------------------------------------------- the untouched log

    def test_an_untouched_log_verifies_with_public_keys_only(self):
        self.write(250)
        self.signer.close()
        report = self.report()
        self.assertTrue(report["valid"], report["problems"])
        self.assertEqual(report["stamped_events"], 250)
        self.assertGreaterEqual(report["stamps"], 3)  # open, checkpoints, close
        self.assertEqual(report["epochs_without_closing_stamp"], [])

    def test_epochs_rotate_and_the_old_key_certifies_the_new_one(self):
        logger, signer = self.start(minutes=0)  # every append ends the epoch
        self.write(1, logger)
        self.write(1, logger)
        with pg_support.psycopg.connect(self.url) as connection:
            certified = connection.execute(
                "SELECT COUNT(*) FROM audit.epoch_keys WHERE previous_signature IS NOT NULL").fetchone()[0]
        self.assertGreaterEqual(certified, 1)
        self.assertTrue(self.report()["valid"], self.report()["problems"])

    def test_a_closed_epoch_key_cannot_sign_again(self):
        key = self.signer.key
        self.signer.close()
        with self.assertRaises(RuntimeError):
            key.sign(b"anything")

    def test_a_restart_opens_a_new_epoch_and_never_reuses_the_old_key(self):
        self.write(5)
        first_epoch = self.signer.epoch_id
        _logger, restarted = self.start()  # the old process "crashed": no closing stamp
        self.assertNotEqual(restarted.epoch_id, first_epoch)
        self.assertNotEqual(restarted.key.public_hex, self.signer.key.public_hex)
        report = self.report()
        self.assertTrue(report["valid"], report["problems"])
        self.assertIn(first_epoch, report["epochs_without_closing_stamp"])

    def test_no_epoch_private_key_is_written_to_any_table_or_file(self):
        """Review G2.5: epoch signing keys live in memory only."""
        import base64
        from pathlib import Path
        from unittest import mock

        from cryptography.hazmat.primitives import serialization

        seen = []
        real = LocalKeyProvider.new_epoch_key

        def remembering():
            key = real()
            seen.append(key._private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                                   serialization.NoEncryption()))
            return key

        with mock.patch.object(LocalKeyProvider, "new_epoch_key", staticmethod(remembering)):
            logger, signer = self.start(minutes=0)  # a new key on every append
            for _ in range(3):
                self.write(1, logger)
            signer.close()
        self.assertGreaterEqual(len(seen), 3)
        with pg_support.psycopg.connect(self.url) as connection:
            tables = connection.execute("SELECT table_schema, table_name FROM information_schema.tables "
                                        "WHERE table_schema IN ('app', 'audit')").fetchall()
            stored = "\n".join(json.dumps(value, default=str) for schema, table in tables
                                for row in connection.execute(f"SELECT * FROM {schema}.{table}") for value in row)
        files = "\n".join(path.read_bytes().decode("latin-1") for path in Path(self.temp_dir.name).rglob("*") if path.is_file())
        for raw in seen:
            for form in (raw.hex(), base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode().rstrip("=")):
                self.assertNotIn(form, stored)
                self.assertNotIn(form, files)

    def test_two_workers_writing_at_once_and_a_restart_still_verify(self):
        """Review G5: two API processes share one chain, then one restarts."""
        import threading

        first_logger, first = self.logger, self.signer
        second_logger, second = self.start()
        self.assertNotEqual(first.epoch_id, second.epoch_id)
        workers = [threading.Thread(target=lambda lg=lg: [self.write(3, lg) for _ in range(20)])
                   for lg in (first_logger, second_logger)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        second.close()
        third_logger, third = self.start()  # the second worker comes back
        self.write(5, third_logger)
        first.close()
        third.close()  # events after the last checkpoint are stamped when their epoch closes
        report = self.report()
        self.assertTrue(report["valid"], report["problems"])
        self.assertEqual(report["stamped_events"], 2 * 20 * 3 + 5)

    # ---------------------------------------------------------------- attacks

    def test_an_edited_event_is_caught(self):
        self.write(150)
        self.superuser("UPDATE audit.events SET entry_hash = repeat('a', 64) WHERE idx = 99")
        self.assertIs(self.logger.verify_full()["valid"], False)  # the chain check sees a lone edit

    def test_a_consistently_rewritten_chain_is_caught_by_the_stamps(self):
        from audit.chain import compute_hash, verify_chain

        self.write(150)
        # The intruder rewrites event 99 and recomputes every later hash: the chain is valid again.
        entries = self.store.all_entries()
        previous = entries[98].entry_hash
        for entry in entries[99:]:
            if entry.index == 99:
                entry.payload = {"n": "rewritten"}
            entry.prev_hash = previous
            entry.entry_hash = compute_hash(entry)
            previous = entry.entry_hash
            self.superuser("UPDATE audit.events SET payload_canonical = %s, payload = %s, prev_hash = %s, entry_hash = %s "
                           "WHERE idx = %s", (json.dumps(entry.payload, sort_keys=True, separators=(",", ":")),
                                              json.dumps(entry.payload), entry.prev_hash, entry.entry_hash, entry.index))
        self.assertEqual(verify_chain(self.store.all_entries()), (True, None))
        problems = self.report()["problems"]
        self.assertTrue(any("is not the one that was stamped" in p for p in problems), problems)

    def test_cut_events_are_caught(self):
        self.write(150)
        self.superuser("DELETE FROM audit.events WHERE idx >= 120")
        problems = self.report()["problems"]
        self.assertTrue(any("events were cut" in p for p in problems), problems)

    def test_a_dropped_stamp_is_caught(self):
        for _ in range(4):
            self.write(100)  # a checkpoint stamp after each hundred
        self.superuser("DELETE FROM audit.stamps WHERE stamp_id = 2")
        problems = self.report()["problems"]
        self.assertTrue(any("missing" in p or "does not link" in p for p in problems), problems)

    def test_a_past_stamp_re_signed_with_todays_key_is_caught(self):
        self.write(150)
        _logger, today = self.start()  # a later epoch, whose key an intruder holds
        with pg_support.psycopg.connect(self.url) as connection:
            row = connection.execute(
                "SELECT stamp_id, epoch_id, kind, event_count, head_hash, stamped_at, previous_stamp_hash "
                "FROM audit.stamps WHERE stamp_id = 2").fetchone()
        stamp = dict(zip(("stamp_id", "epoch_id", "kind", "event_count", "head_hash", "stamped_at", "previous_stamp_hash"), row))
        stamp["head_hash"] = "b" * 64  # a different history...
        forged = today.key.sign(stamp_body(stamp))  # ...signed with today's key, still naming the old epoch
        self.superuser("UPDATE audit.stamps SET head_hash = %s, signature = %s WHERE stamp_id = 2", (stamp["head_hash"], forged))
        problems = self.report()["problems"]
        self.assertTrue(any("stamp 2: signature does not verify" in p for p in problems), problems)

    def test_a_swapped_epoch_public_key_is_caught(self):
        self.write(10)
        attacker = LocalKeyProvider.new_epoch_key()
        self.superuser("UPDATE audit.epoch_keys SET public_key = %s WHERE epoch_id = 1", (attacker.public_hex,))
        problems = self.report()["problems"]
        self.assertTrue(any("not certified by the audit root" in p for p in problems), problems)

    def test_a_forged_history_signed_with_a_stolen_root_is_caught_by_the_published_digest(self):
        self.write(150)
        self.signer.close()
        published = digest(self.store, self.signer_day())
        self.assertTrue(published)
        # An intruder who also holds the master key re-certifies a new key for epoch 1 and re-signs it.
        forger = LocalKeyProvider.new_epoch_key()
        from audit.epochs import certificate_body
        with pg_support.psycopg.connect(self.url) as connection:
            opened_at, after = connection.execute(
                "SELECT opened_at, opened_after_event FROM audit.epoch_keys WHERE epoch_id = 1").fetchone()
            stamps = connection.execute(
                "SELECT stamp_id, epoch_id, kind, event_count, head_hash, stamped_at, previous_stamp_hash "
                "FROM audit.stamps ORDER BY stamp_id").fetchall()
        body = certificate_body(1, forger.public_hex, opened_at, after)
        self.superuser("UPDATE audit.epoch_keys SET public_key = %s, root_signature = %s WHERE epoch_id = 1",
                       (forger.public_hex, self.provider.root_sign(body)))
        from audit.epochs import stamp_hash
        previous = "0" * 64
        for row in stamps:
            stamp = dict(zip(("stamp_id", "epoch_id", "kind", "event_count", "head_hash", "stamped_at", "previous_stamp_hash"), row))
            stamp["previous_stamp_hash"] = previous
            stamp["signature"] = forger.sign(stamp_body(stamp))
            self.superuser("UPDATE audit.stamps SET previous_stamp_hash = %s, signature = %s WHERE stamp_id = %s",
                           (previous, stamp["signature"], stamp["stamp_id"]))
            previous = stamp_hash(stamp)
        self.assertTrue(self.report()["valid"])  # the database alone can no longer tell...
        problems = self.report(published=published)["problems"]  # ...the published digest can
        self.assertTrue(any("published stamp" in p for p in problems), problems)

    def signer_day(self) -> str:
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).date().isoformat()

    def test_the_digest_is_short_lines_safe_to_publish(self):
        self.write(5)
        lines = digest(self.store, self.signer_day())
        self.assertTrue(lines)
        self.assertEqual(set(lines[0]), {"stamp_id", "epoch_id", "event_count", "head_hash", "stamp_hash", "epoch_key_fingerprint"})
        json.dumps(lines)


@pg_support.requires_postgres
class AppStampTests(unittest.TestCase):
    def test_the_app_signs_stamps_and_reports_them_on_audit_verify(self):
        from pathlib import Path

        from fastapi.testclient import TestClient

        from api_app.main import create_app
        from keys import vault
        from tests.security.support import TOKENS, clean_claims, headers

        self.addCleanup(vault.configure, None)
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(audit_log_path=Path(folder) / "audit.jsonl", load_models_from_environment=False,
                             key_provider=LocalKeyProvider(secrets.token_urlsafe(48).encode()),
                             auth_tokens={token: principal for token, principal in TOKENS.values()})
            with TestClient(app) as client:
                client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(clean_claims()[0])}, headers=headers("rev1"))
                result = client.get("/api/v1/audit/verify", headers=headers("admin")).json()
        self.assertTrue(result["stamps"]["valid"], result["stamps"]["problems"])
        self.assertGreaterEqual(result["stamps"]["stamps"], 1)


@pg_support.requires_postgres
class RootPinAndDigestTests(unittest.TestCase):
    """G1: the root to verify with is pinned outside the database, and each finished day's digest is published."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        from pathlib import Path

        self.folder = Path(self.temp_dir.name) / "digests"
        self.url = closing_database(self, self.temp_dir.name)
        self.provider = LocalKeyProvider(secrets.token_urlsafe(48).encode())

    def test_the_first_start_pins_the_root_and_a_different_master_key_is_refused(self):
        from unittest import mock

        from audit.publishing import pinned_roots
        from keys import KeyUnavailable

        current = [(self.provider.root_public_hex(), None)]
        with mock.patch.dict("os.environ", {"CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY": ""}):
            self.assertEqual(pinned_roots(self.provider, self.folder), current)
            self.assertTrue((self.folder / "root_public_key.txt").exists())
            self.assertEqual(pinned_roots(self.provider, self.folder), current)
            other = LocalKeyProvider(secrets.token_urlsafe(48).encode())
            with self.assertRaises(KeyUnavailable):
                pinned_roots(other, self.folder)

    def test_a_master_key_rotation_keeps_old_epochs_verifiable_and_the_old_key_cannot_certify_new_ones(self):
        """Review G3 for the audit root: rotating the master key must not break verification."""
        from unittest import mock

        from audit.publishing import pinned_roots
        from keys import KeyUnavailable

        old_master = secrets.token_urlsafe(48).encode()
        old = LocalKeyProvider(old_master)
        store = PostgresAuditStore(self.url)
        logger = AuditLogger(store)
        with mock.patch.dict("os.environ", {"CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY": ""}):
            pinned_roots(old, self.folder)
            logger.signer = signer = EpochSigner(store, old)
            signer.open()
            logger.log_batch([EVENT] * 3)
            signer.close()

            new_master = secrets.token_urlsafe(48).encode()
            with self.assertRaises(KeyUnavailable):  # a new key alone cannot take over the pin
                pinned_roots(LocalKeyProvider(new_master), self.folder)
            rotated = LocalKeyProvider(new_master, old_master)
            roots = pinned_roots(rotated, self.folder)
            self.assertEqual(roots[0], (rotated.root_public_hex(), None))
            self.assertEqual(roots[1][0], old.root_public_hex())
            self.assertIsNotNone(roots[1][1])  # the old root is retired now
            self.assertEqual(pinned_roots(LocalKeyProvider(new_master), self.folder), roots)  # old key gone: still fine

            logger.signer = signer = EpochSigner(store, rotated)
            signer.open()
            logger.log_batch([EVENT] * 2)
            signer.close()
            report = verify_stamps(store, roots)
            self.assertTrue(report["valid"], report["problems"])

            # A stolen old master key certifies a new epoch: refused, its root is retired.
            logger.signer = signer = EpochSigner(store, old)
            signer.open()
            logger.log_batch([EVENT])
            signer.close()
            problems = verify_stamps(store, roots)["problems"]
            self.assertTrue(any("not certified by the audit root" in problem for problem in problems), problems)

    def test_finished_days_are_published_once_and_sent_off_the_server(self):
        from datetime import date, timedelta

        from audit.publishing import publish_finished_days, published_lines

        store = PostgresAuditStore(self.url)
        logger = AuditLogger(store)
        signer = EpochSigner(store, self.provider)
        logger.signer = signer
        signer.open()
        self.addCleanup(signer.close)
        logger.log_batch([EVENT] * 120)
        sent = []
        tomorrow = date.today() + timedelta(days=1)  # today's stamps count as a finished day
        written = publish_finished_days(store, self.folder, today=tomorrow, send=lambda day, lines: sent.append((day, len(lines))))
        self.assertEqual(len(written), 1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(publish_finished_days(store, self.folder, today=tomorrow, send=lambda *a: sent.append(a)), [])  # once
        published = published_lines(self.folder)
        self.assertTrue(published)
        self.assertTrue(verify_stamps(store, self.provider.root_public_hex(), published=published)["valid"])


@pg_support.requires_postgres
class CleanupAndClockTests(unittest.TestCase):
    """G2: an epoch left open by a crash is recorded once; P2.2: a stamp stored far from its signed time shows."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.url = closing_database(self, self.temp_dir.name)
        self.provider = LocalKeyProvider(secrets.token_urlsafe(48).encode())
        self.store = PostgresAuditStore(self.url)

    def start(self):
        logger = AuditLogger(self.store)
        signer = EpochSigner(self.store, self.provider)
        logger.signer = signer
        signer.open()
        for unclean in signer.unclean_epochs():  # what the app does at startup
            logger.log("audit_epoch_closed_uncleanly", "audit", "system", unclean)
        self.addCleanup(signer.close)
        return logger, signer

    def recorded(self):
        return [e for e in self.store.all_entries() if e.event_type == "audit_epoch_closed_uncleanly"]

    def test_a_crashed_epoch_is_recorded_once_as_closed_uncleanly(self):
        logger, first = self.start()
        logger.log(*EVENT)  # the process then "crashes": no closing stamp
        _logger, second = self.start()
        self.assertEqual([e.payload["epoch_id"] for e in self.recorded()], [first.epoch_id])
        self.start()  # the second process "crashed" too: it is recorded, the first one not again
        self.assertEqual([e.payload["epoch_id"] for e in self.recorded()], [first.epoch_id, second.epoch_id])

    def test_a_stamp_stored_long_after_its_signed_time_is_caught(self):
        logger, _signer = self.start()
        logger.log(*EVENT)
        with pg_support.psycopg.connect(self.url, autocommit=True) as connection:
            connection.execute("SET session_replication_role = replica")
            connection.execute("UPDATE audit.stamps SET created_at = created_at + interval '1 hour' WHERE stamp_id = 1")
        problems = verify_stamps(self.store, self.provider.root_public_hex())["problems"]
        self.assertTrue(any("apart" in p for p in problems), problems)
