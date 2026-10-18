"""Recent audit events are read from the end of the log, and match a full read."""

import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from api_app.services import AuditService
from audit.logger import AuditLogger
from audit.store import TAIL_BLOCK, AuditStore


class AuditTailTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "audit.jsonl"
        self.store = AuditStore(self.path)
        logger = AuditLogger(self.store)
        # Enough entries, with enough text, to span several of the blocks read from the end.
        logger.log_batch([("rule_execution", f"C{n}", "system", {"rule_id": "R001", "note": "x" * 300}) for n in range(1200)])
        self.assertGreater(self.store.size(), 4 * TAIL_BLOCK)
        self.service = AuditService(self.path, logger)

    def test_the_newest_entries_match_a_full_read(self):
        everything = self.store.all_entries()
        for count in (1, 7, 250, 500, 5000):
            self.assertEqual(self.store.last_entries(count), everything[-count:], count)

    def test_recent_events_report_the_full_total(self):
        events = self.service.recent_events(5)
        self.assertEqual(events["total_count"], 1200)
        self.assertEqual([event["index"] for event in events["events"]], [1199, 1198, 1197, 1196, 1195])

    def test_an_empty_log_has_no_events(self):
        empty = Path(self.temp_dir.name) / "empty.jsonl"
        service = AuditService(empty, AuditLogger(AuditStore(empty)))
        self.assertEqual(service.recent_events(10), {"total_count": 0, "events": []})


if __name__ == "__main__":
    unittest.main()
