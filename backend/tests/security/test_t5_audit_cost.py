"""T5: the cost of one audited action as the audit log grows (finding 2, plan P0.3 + review G5).

Before the fix: every append re-reads and re-verifies the whole log under a global lock, so one
failed sign-in at 100,000 events takes about 2.2 s. The timing itself is measured by
bench_audit_growth.py; this test counts the rows one append reads, which does not depend on the
machine."""

import tempfile
import unittest

from tests import pg_support
from tests.security.support import closing_database

if pg_support.psycopg is not None:
    from audit.logger import AuditLogger
    from audit.pg_store import PostgresAuditStore

LOG_SIZE = 2_000
EVENT = ("login_failed", "user:unknown", "anonymous", {"reason": "wrong_password"})


@pg_support.requires_postgres
class AuditAppendCostTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = PostgresAuditStore(closing_database(self, self.temp_dir.name))
        self.logger = AuditLogger(self.store)
        self.logger.log_batch([EVENT] * LOG_SIZE)

    def rows_read_by_one_append(self, logger) -> int:
        read = []
        full_read = self.store.all_entries

        def counting_full_read():
            entries = full_read()
            read.append(len(entries))
            return entries

        self.store.all_entries = counting_full_read
        try:
            logger.log(*EVENT)
        finally:
            self.store.all_entries = full_read
        return sum(read)

    def test_one_append_does_not_reread_the_whole_log(self):
        self.assertLess(self.rows_read_by_one_append(self.logger), 100)

    def test_a_restarted_logger_does_not_reread_the_whole_log_on_its_first_append(self):
        restarted = AuditLogger(self.store)
        self.assertLess(self.rows_read_by_one_append(restarted), 1_000)

    def test_the_log_stays_verifiable(self):
        from audit.chain import verify_chain

        self.logger.log(*EVENT)
        valid, first_broken = verify_chain(self.store.all_entries())
        self.assertTrue(valid, first_broken)
