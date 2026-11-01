"""The audit chain in PostgreSQL: one chain across writers, a signed head that catches
tampering and truncation, and events that commit together with the head that covers them."""

import secrets
import tempfile
import threading
import unittest
from unittest import mock

import psycopg

from audit.chain import verify_chain
from audit.logger import AuditIntegrityError, AuditLogger, AuditWriteError
from audit.pg_store import PostgresAuditStore
from tests import pg_support

KEY = secrets.token_urlsafe(48)  # test-only, random like a real key (made per run: no key in the source)


@pg_support.requires_postgres
class PostgresAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.url = pg_support.database_for(self.temp_dir.name)
        self.env = mock.patch.dict("os.environ", {
            "CLAIMGUARD_AUDIT_CHECKPOINT_KEY": KEY, "CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE": "true"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp_dir.cleanup()

    def logger(self) -> AuditLogger:
        return AuditLogger(PostgresAuditStore(self.url), require_checkpoint=True)

    def superuser(self):
        connection = psycopg.connect(self.url, autocommit=True)
        connection.execute("SET session_replication_role = replica")  # skips the append-only triggers
        return connection

    def test_events_and_their_signed_head_are_written_together(self):
        logger = self.logger()
        logger.log_batch([("rule_execution", "CLM-1", "system", {"n": n}) for n in range(3)])
        entries = PostgresAuditStore(self.url).all_entries()
        self.assertEqual([e.index for e in entries], [0, 1, 2])
        self.assertEqual(verify_chain(entries), (True, None))
        self.assertEqual(logger.checkpoint.check(3, entries[-1].entry_hash), "verified")

    def test_several_writers_keep_one_chain(self):
        loggers = [self.logger() for _ in range(4)]
        errors = []

        def write(logger):
            try:
                for n in range(10):
                    logger.log("rule_execution", "CLM-1", "system", {"n": n})
            except Exception as error:  # pragma: no cover - reported below
                errors.append(error)

        threads = [threading.Thread(target=write, args=(logger,)) for logger in loggers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        entries = PostgresAuditStore(self.url).all_entries()
        self.assertEqual(len(entries), 40)
        self.assertEqual(verify_chain(entries), (True, None))

    def test_a_rewritten_event_is_caught_by_the_full_check_and_on_restart(self):
        # Appends check only what is new (P0.3); a rewritten old event is caught by the full
        # check (background, schedule, /audit/verify), which then refuses every write.
        logger = self.logger()
        logger.log("human_decision", "CLM-1", "reviewer@example.org", {"action": "confirm_issue"})
        with self.superuser() as connection:
            connection.execute("UPDATE audit.events SET payload_canonical = '{\"action\":\"dismiss\"}' WHERE idx = 0")
        result = logger.verify_full()
        self.assertIs(result["valid"], False)
        self.assertEqual(result["first_broken_index"], 0)
        with self.assertRaises(AuditWriteError):
            logger.log("rule_execution", "CLM-1", "system", {})
        with self.assertRaises(AuditIntegrityError):
            self.logger()  # within the tail a restart checks

    def test_a_rewritten_event_beyond_the_tail_is_caught_by_the_full_check(self):
        logger = self.logger()
        logger.log_batch([("rule_execution", "CLM-1", "system", {"n": n}) for n in range(AuditLogger.TAIL_CHECK + 10)])
        with self.superuser() as connection:
            connection.execute("UPDATE audit.events SET payload_canonical = '{\"n\":-1}' WHERE idx = 3")
        restarted = self.logger()  # the tail is intact, so it opens
        self.assertIs(restarted.verify_full()["valid"], False)
        with self.assertRaises(AuditIntegrityError):
            restarted.log("rule_execution", "CLM-1", "system", {})

    def test_events_another_process_appended_are_checked_before_extending_them(self):
        first, second = self.logger(), self.logger()
        first.log("rule_execution", "CLM-1", "system", {"by": "first"})
        second.log("rule_execution", "CLM-1", "system", {"by": "second"})
        first.log("rule_execution", "CLM-1", "system", {"by": "first again"})
        self.assertEqual(verify_chain(PostgresAuditStore(self.url).all_entries()), (True, None))

    def test_a_cut_off_tail_is_caught_by_the_signed_head(self):
        logger = self.logger()
        logger.log_batch([("rule_execution", "CLM-1", "system", {"n": n}) for n in range(3)])
        with self.superuser() as connection:  # the remaining chain is still internally valid
            connection.execute("DELETE FROM audit.events WHERE idx = 2")
        with self.assertRaises(AuditIntegrityError):
            self.logger()

    def test_a_forged_head_without_the_key_is_refused(self):
        logger = self.logger()
        logger.log("rule_execution", "CLM-1", "system", {})
        head = PostgresAuditStore(self.url).all_entries()[-1].entry_hash
        with psycopg.connect(self.url, autocommit=True) as connection:
            connection.execute(
                "INSERT INTO audit.anchors (event_count, head_hash, signature) VALUES (1, %s, %s)", (head, "0" * 64))
        with self.assertRaises(AuditIntegrityError):
            self.logger()

    def test_the_append_only_rules_hold_for_the_owner_too(self):
        self.logger().log("rule_execution", "CLM-1", "system", {})
        with psycopg.connect(self.url, autocommit=True) as connection:
            for statement in ("UPDATE audit.events SET actor = 'x'", "DELETE FROM audit.anchors",
                              "TRUNCATE audit.events"):
                with self.subTest(statement=statement):
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                        connection.execute(statement)

    def test_operator_recovery_preserves_evidence_and_re_anchors(self):
        from pathlib import Path

        from audit.recover_checkpoint import preserve_and_reanchor_postgres

        self.logger().log("rule_execution", "CLM-1", "system", {})
        with mock.patch.dict("os.environ", {"CLAIMGUARD_AUDIT_CHECKPOINT_KEY": secrets.token_urlsafe(48)}):  # a different key, after a rotation
            with self.assertRaises(AuditIntegrityError):
                self.logger()  # the old head no longer verifies under the new key
            evidence = Path(self.temp_dir.name) / "evidence"
            with self.assertRaises(ValueError):
                preserve_and_reanchor_postgres(self.url, evidence, confirmed=False)
            report = preserve_and_reanchor_postgres(self.url, evidence, confirmed=True)
            self.assertEqual(report["preserved_event_count"], 1)
            self.assertTrue((evidence / "ledger.before-recovery.jsonl").exists())
            self.assertTrue(self.logger().verified)
        with psycopg.connect(self.url) as connection:  # earlier anchors are kept
            self.assertEqual(connection.execute("SELECT count(*) FROM audit.anchors").fetchone()[0], 3)

    def test_a_new_chain_needs_explicit_initialization_when_a_checkpoint_is_required(self):
        with mock.patch.dict("os.environ", {"CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE": ""}):
            with self.assertRaises(AuditIntegrityError):
                self.logger()


if __name__ == "__main__":
    unittest.main()
