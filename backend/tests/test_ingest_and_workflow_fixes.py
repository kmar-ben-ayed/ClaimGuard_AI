"""Resubmitted claims, the upload cache under changed rules, and two workflow guards."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from api_app.main import create_app
from db.connection import acting_as
from api_app.security import Principal  # noqa: E402
from rule_engine.engine_core import load_jsonl

TOKEN = "reviewer-token-for-tests-0001"
REVIEWER = {"Authorization": f"Bearer {TOKEN}"}


class IngestAndWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.app = create_app(audit_log_path=Path(self.temp_dir.name) / "audit.jsonl", auth_tokens={TOKEN: Principal("Reviewer One", "reviewer")}, compatibility_mode=True)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.claim = load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")[0]

    def ingest(self, *claims):
        response = self.client.post("/api/v1/ingest/jsonl", json={"text": "\n".join(json.dumps(c) for c in claims)})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def stored(self, claim_id):
        return self.client.get(f"/api/v1/claims/{claim_id}").json()

    def audit_count(self):
        return self.client.get("/api/v1/audit/events?limit=1", headers=REVIEWER).json()["total_count"]

    # ---------------------------------------------------------------- ingestion

    def test_a_resubmitted_claim_replaces_the_stored_one(self):
        self.ingest(self.claim)
        corrected = {**copy.deepcopy(self.claim), "invoice_number": None}  # R001 now fails
        response = self.ingest(corrected)
        self.assertEqual(response["replaced_claims"], [self.claim["claim_id"]])
        stored = self.stored(self.claim["claim_id"])
        self.assertIsNone(stored["claim"]["invoice_number"])
        self.assertEqual(next(r for r in stored["evaluation"] if r["rule_id"] == "R001")["status"], "FAIL")
        self.assertEqual(len(self.client.get("/api/v1/claims").json()["claims"]), 1)  # replaced, not added

    def test_an_identical_upload_is_evaluated_again_after_the_rules_change(self):
        first = self.ingest(self.claim)
        self.assertEqual(self.ingest(self.claim)["batch_id"], first["batch_id"])  # same rules: cached
        self.app.state.claim_service.rules_config["rules_version"] = "rules-changed"
        self.assertNotEqual(self.ingest(self.claim)["batch_id"], first["batch_id"])

    # ---------------------------------------------------------------- workflow

    def test_approval_is_blocked_by_the_current_rules_not_a_stale_stored_result(self):
        failing = {**copy.deepcopy(self.claim), "invoice_number": None}  # R001 (high severity) fails
        self.ingest(failing)
        service = self.app.state.review_workflow_service
        stale = [{**result, "status": "PASS"} for result in self.stored(failing["claim_id"])["evaluation"]]
        with acting_as("system", "test"):  # written straight to the store, outside any request
            record = service.store.get(failing["claim_id"])
            service.store.save(failing["claim_id"], "PENDING_REVIEW", {**record, "latest_evaluation": stale})
        before = self.audit_count()
        response = self.client.post(f"/api/v1/claims/{failing['claim_id']}/workflow/decision", headers=REVIEWER,
                                    json={"decision": "approve", "reason": "Looks fine."})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["code"], "blocking_findings")
        self.assertEqual(self.audit_count(), before)  # the check itself writes nothing

    def test_no_claim_edit_while_an_information_request_is_open(self):
        self.ingest(self.claim)
        claim_id = self.claim["claim_id"]
        requested = self.client.post(f"/api/v1/claims/{claim_id}/information-requests", headers=REVIEWER, json={
            "physician_name": "Dr Test", "recipient_reference": "dr.test@example.org",
            "message": "Please send the final report.", "reason": "Missing document."})
        self.assertEqual(requested.status_code, 201, requested.text)
        edited = {**copy.deepcopy(self.claim), "notes": "edited while waiting"}
        response = self.client.post(f"/api/v1/claims/{claim_id}/overrides", headers=REVIEWER,
                                    json={"claim": edited, "justification": "Fix a typo."})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["code"], "information_pending")
        state = self.client.get(f"/api/v1/claims/{claim_id}/workflow").json()["workflow_state"]
        self.assertEqual(state, "WAITING_FOR_INFORMATION")  # the request can still be answered


if __name__ == "__main__":
    unittest.main()
