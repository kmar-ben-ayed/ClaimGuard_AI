"""Headless check of the realtime feature (docs/REALTIME.md): prints PASS or FAIL per step.

    python src/realtime_demo_check.py            (from backend/, with TEST_DATABASE_URL set)

Runs tests/realtime/test_end_to_end.py on a throwaway database, with real accounts and a scripted
rule-drafting model (no real model call, no API key needed):

  1. signs in a reviewer, a second reviewer, an auditor and an administrator;
  2. each opens a socket and subscribes (queue / audit / rules.drafts);
  3. the reviewer starts an ingest job (202, then succeeded);
  4. the second reviewer receives a queue update for every uploaded claim;
  5. the auditor receives audit-tail events matching GET /audit/events;
  6. the administrator submits a rule draft and receives its live stream;
  7. a reviewer is refused the rule-drafting topic;

then scans every event every producer published for personal data, text and secrets.
Exit code 0 when everything passed. For a live server instead, see src/ws_demo.py.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def main() -> int:
    if not os.getenv("TEST_DATABASE_URL"):
        print("Set TEST_DATABASE_URL to a PostgreSQL server for throwaway databases "
              "(docker compose --profile test run --rm tests sets it up).", file=sys.stderr)
        return 2
    os.chdir(BACKEND)
    for path in (BACKEND, BACKEND / "src"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    suite = unittest.defaultTestLoader.loadTestsFromName("tests.realtime.test_end_to_end")
    result = unittest.TextTestRunner(verbosity=1, stream=sys.stderr).run(suite)
    scan_ok = not any("AllProducersScanTests" in str(test) for test, _ in result.failures + result.errors)
    print(f"{'PASS' if scan_ok else 'FAIL'}  every event from every producer is free of personal data, text and secrets")
    print("PASS  realtime check" if result.wasSuccessful() else "FAIL  realtime check")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
