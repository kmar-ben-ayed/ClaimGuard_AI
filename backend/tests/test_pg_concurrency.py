"""Several API processes on one PostgreSQL database: updates that read, change and write
the same record are serialized across processes, not just threads, and lose nothing."""

import tempfile
import threading
import unittest

from api_app.services import IngestionStore, ReviewWorkflowStore
from tests import pg_support

WORKERS = 15  # more than the pool's 10 connections


@pg_support.requires_postgres
class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.url = pg_support.database_for(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def run_all(self, work):
        errors = []

        def guarded(number):
            try:
                work(number)
            except Exception as error:  # reported below
                errors.append(error)

        threads = [threading.Thread(target=guarded, args=(n,)) for n in range(WORKERS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])

    def test_workflow_updates_from_separate_processes_lose_nothing(self):
        # One store (and so one lock object) per worker, as separate API processes would have.
        def append_history(number):
            store = ReviewWorkflowStore(self.url)
            with store.lock:
                record = store.get("CLM-1")
                record.setdefault("history", []).append(number)
                store.save("CLM-1", "PENDING_REVIEW", record)

        self.run_all(append_history)
        self.assertEqual(sorted(ReviewWorkflowStore(self.url).get("CLM-1")["history"]), list(range(WORKERS)))

    def test_concurrent_uploads_all_reach_the_accumulated_claims(self):
        def upload(number):
            IngestionStore(self.url).save(f"jsonl:v1:{number}", {
                "claims": [{"claim_id": f"CLM-{number}"}], "evaluations": {f"CLM-{number}": []}, "rejected": []})

        self.run_all(upload)
        store = IngestionStore(self.url)
        self.assertEqual(len(store.latest()["claims"]), WORKERS)
        self.assertEqual(sorted(run["sequence"] for run in store.runs()), list(range(1, WORKERS + 1)))


if __name__ == "__main__":
    unittest.main()
