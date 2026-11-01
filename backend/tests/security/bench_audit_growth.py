"""T5 benchmark: how long one audited action takes as the audit log grows (finding 2).

Not part of the test suite (the numbers depend on the machine). Run from backend/ against a
throwaway database, before and after the P0.3 fix, and copy the table into README.md:

    TEST_DATABASE_URL=postgresql://postgres:<pw>@127.0.0.1:55432/claimguard_test \
        python -m tests.security.bench_audit_growth 1000 10000 100000
"""

import statistics
import sys
import tempfile
import time

from tests import pg_support

from audit.logger import AuditLogger
from audit.pg_store import PostgresAuditStore

EVENT = ("login_failed", "user:unknown", "anonymous", {"reason": "wrong_password"})


def main(sizes: list[int]) -> None:
    if not pg_support.TEST_DATABASE_URL:
        raise SystemExit(pg_support.NO_DATABASE_REASON)
    with tempfile.TemporaryDirectory() as folder:
        logger = AuditLogger(PostgresAuditStore(pg_support.database_for(folder)))
        size = 0
        print("| events in the log | one audited action | audited actions per second |")
        print("|---:|---:|---:|")
        for target in sizes:
            while size < target:  # grow the log in big batches, one append each
                count = min(5_000, target - size)
                logger.log_batch([EVENT] * count)
                size += count
            samples = []
            for _ in range(5):  # then time single events, like one failed sign-in
                started = time.perf_counter()
                logger.log(*EVENT)
                samples.append(time.perf_counter() - started)
                size += 1
            median = statistics.median(samples)
            print(f"| {target:,} | {median * 1000:,.0f} ms | {1 / median:,.1f} |", flush=True)


if __name__ == "__main__":
    main([int(arg) for arg in sys.argv[1:]] or [1_000, 10_000, 100_000])
