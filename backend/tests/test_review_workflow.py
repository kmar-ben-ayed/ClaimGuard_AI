import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tests.test_api import BACKEND_ROOT, load_jsonl
from src.api_app.main import create_app
from src.api_app.security import Principal  # noqa: E402


class ClaimWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.audit = Path(self.temp_dir.name) / "audit.jsonl"
        self.token = "review-token-1234567890"
        self.client = TestClient(create_app(audit_log_path=self.audit, auth_tokens={self.token: Principal("Reviewer One", "reviewer")}, compatibility_mode=True))
        self.client.__enter__()
        self.claim = load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")[0]
        self.claim_id = self.claim["claim_id"]
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def test_information_request_is_persisted_as_waiting_without_false_delivery(self):
        payload = {"physician_name": "Dr Example", "recipient_reference": "provider-ref-1", "message": "Please provide the missing document.", "reason": "Required evidence is absent.", "findings": ["R001"]}
        denied = self.client.post(f"/api/v1/claims/{self.claim_id}/information-requests", json=payload)
        self.assertEqual(denied.status_code, 401)
        response = self.client.post(f"/api/v1/claims/{self.claim_id}/information-requests", json=payload, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["workflow_state"], "WAITING_FOR_INFORMATION")
        self.assertEqual(response.json()["latest_request"]["delivery_status"], "recorded_not_sent")
        audit = self.client.get("/api/v1/audit/events", headers=self.headers).json()["events"][0]
        self.assertEqual(audit["actor"], "Reviewer One")
        self.assertEqual(audit["event_type"], "information_request_created")
        self.assertNotIn("missing document", json.dumps(audit))
        self.assertEqual(self.client.get("/api/v1/review-workflows").json()["counts"]["WAITING_FOR_INFORMATION"], 1)

    def test_rejection_requires_reason_and_records_server_identity(self):
        invalid = self.client.post(f"/api/v1/claims/{self.claim_id}/workflow/decision", headers=self.headers, json={"decision": "reject", "reason": " "})
        self.assertEqual(invalid.status_code, 422)
        response = self.client.post(f"/api/v1/claims/{self.claim_id}/workflow/decision", headers=self.headers, json={"decision": "reject", "reason": "Policy exclusion confirmed.", "notes": "Verified against the policy record."})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["workflow_state"], "REJECTED")
        event = self.client.get("/api/v1/audit/events", headers=self.headers).json()["events"][0]
        self.assertEqual(event["actor"], "Reviewer One")
        self.assertEqual(event["payload"]["previous_state"], "PENDING_REVIEW")
        self.assertEqual(event["payload"]["new_state"], "REJECTED")
        workflow = self.client.get(f"/api/v1/claims/{self.claim_id}/workflow").json()
        self.assertEqual(workflow["rejection"]["reason"], "Policy exclusion confirmed.")
        self.assertEqual(workflow["rejection"]["notes"], "Verified against the policy record.")

    def test_duplicate_terminal_decision_is_rejected(self):
        first = self.client.post(f"/api/v1/claims/{self.claim_id}/workflow/decision", headers=self.headers, json={"decision": "reject", "reason": "Duplicate test."})
        again = self.client.post(f"/api/v1/claims/{self.claim_id}/workflow/decision", headers=self.headers, json={"decision": "reject", "reason": "Again."})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(again.status_code, 409)

    def test_approval_can_be_undone_back_to_pending_review(self):
        dataset = self.client.get("/api/v1/datasets/development?limit=500").json()
        candidate = next(claim for claim in dataset["claims"] if not any(
            result.get("severity") == "high" and result.get("status") == "FAIL"
            for result in dataset["evaluations"].get(claim["claim_id"], [])
        ))
        claim_id = candidate["claim_id"]
        approved = self.client.post(
            f"/api/v1/claims/{claim_id}/workflow/decision",
            headers=self.headers,
            json={"decision": "approve", "reason": "Checklist complete."},
        )
        undone = self.client.post(f"/api/v1/claims/{claim_id}/workflow/undo", headers=self.headers)
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(undone.status_code, 200, undone.text)
        self.assertEqual(undone.json()["workflow_state"], "PENDING_REVIEW")
        self.assertEqual(undone.json()["history"][-1]["event_type"], "workflow_action_undone")
        repeated = self.client.post(f"/api/v1/claims/{claim_id}/workflow/undo", headers=self.headers)
        self.assertEqual(repeated.status_code, 409)

    def test_rejection_can_be_undone_and_removes_rejection_record(self):
        rejected = self.client.post(
            f"/api/v1/claims/{self.claim_id}/workflow/decision",
            headers=self.headers,
            json={"decision": "reject", "reason": "Test rejection."},
        )
        undone = self.client.post(f"/api/v1/claims/{self.claim_id}/workflow/undo", headers=self.headers)
        self.assertEqual(rejected.status_code, 200)
        self.assertEqual(undone.status_code, 200, undone.text)
        self.assertEqual(undone.json()["workflow_state"], "PENDING_REVIEW")
        self.assertNotIn("rejection", undone.json())

    def test_information_request_can_be_undone_and_request_is_removed(self):
        request = {"physician_name": "Dr Example", "recipient_reference": "clinic-ref", "message": "Please send the note.", "reason": "Missing evidence."}
        created = self.client.post(
            f"/api/v1/claims/{self.claim_id}/information-requests",
            headers=self.headers,
            json=request,
        )
        undone = self.client.post(f"/api/v1/claims/{self.claim_id}/workflow/undo", headers=self.headers)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(undone.status_code, 200, undone.text)
        self.assertEqual(undone.json()["workflow_state"], "PENDING_REVIEW")
        self.assertEqual(undone.json()["requests"], [])
        self.assertNotIn("latest_request", undone.json())

    def test_override_can_be_undone_to_original_claim(self):
        original = self.claim
        changed = {**original, "invoice_number": "INV-UNDO-OVERRIDE"}
        saved = self.client.post(
            f"/api/v1/claims/{self.claim_id}/overrides",
            headers=self.headers,
            json={"claim": changed, "justification": "Corrected against the source record."},
        )
        undone = self.client.post(f"/api/v1/claims/{self.claim_id}/workflow/undo", headers=self.headers)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(undone.status_code, 200, undone.text)
        self.assertEqual(undone.json()["modified_claim"], original)
        self.assertNotEqual(undone.json()["modified_claim"]["invoice_number"], "INV-UNDO-OVERRIDE")

    def test_ready_to_submit_requires_explicit_decision_and_preserves_rule_result(self):
        dataset = self.client.get("/api/v1/datasets/development?limit=500").json()
        candidate = next((
            claim for claim in dataset["claims"]
            if not any(
                result.get("severity") == "high" and result.get("status") == "FAIL"
                for result in dataset["evaluations"].get(claim["claim_id"], [])
            )
        ), None)
        self.assertIsNotNone(candidate, "development data should include a claim without high-severity blockers")
        claim_id = candidate["claim_id"]
        original_results = dataset["evaluations"][claim_id]
        before = self.client.get("/api/v1/review-workflows").json()
        before_rule_result = next(item["rule_result"] for item in before["claims"] if item["claim_id"] == claim_id)
        response = self.client.post(
            f"/api/v1/claims/{claim_id}/workflow/decision",
            headers=self.headers,
            json={"decision": "approve", "reason": "Reviewer completed the checklist."},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["workflow_state"], "READY_TO_SUBMIT")
        after = self.client.get("/api/v1/review-workflows").json()
        after_item = next(item for item in after["claims"] if item["claim_id"] == claim_id)
        self.assertEqual(after_item["workflow_state"], "READY_TO_SUBMIT")
        self.assertEqual(after_item["rule_result"], before_rule_result)
        self.assertEqual(self.client.get("/api/v1/datasets/development?limit=500").json()["evaluations"][claim_id], original_results)

    def test_override_requires_justification_persists_values_and_reruns(self):
        payload = {"claim": {**self.claim, "invoice_number": "INV-OVERRIDE-1"}, "justification": "Corrected invoice reference from the source record."}
        response = self.client.post(f"/api/v1/claims/{self.claim_id}/overrides", headers=self.headers, json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["workflow_state"], "PENDING_REVIEW")
        self.assertEqual(response.json()["modified_claim"]["invoice_number"], "INV-OVERRIDE-1")
        self.assertTrue(response.json()["evaluation"])
        self.assertEqual(response.json()["overrides"][-1]["before_after"]["invoice_number"]["after"], "INV-OVERRIDE-1")

    def test_manual_response_requires_request_and_waits_for_explicit_re_evaluation(self):
        request = {"physician_name": "Dr Example", "recipient_reference": "clinic-ref", "message": "Please send the note.", "reason": "Missing evidence."}
        self.client.post(f"/api/v1/claims/{self.claim_id}/information-requests", headers=self.headers, json=request)
        payload = {"sender_reference": "unverified-sender-ref", "response": "The requested note is attached in the source system."}
        response = self.client.post(f"/api/v1/claims/{self.claim_id}/physician-responses", headers=self.headers, json=payload)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["workflow_state"], "INFORMATION_RECEIVED")
        self.assertEqual(response.json()["responses"][0]["sender"], "unverified-sender-ref")
        self.assertEqual(response.json()["responses"][0]["intake_channel"], "reviewer_recorded")
        event = self.client.get("/api/v1/audit/events", headers=self.headers).json()["events"][0]
        self.assertEqual(event["event_type"], "physician_response_recorded")
        self.assertNotIn("requested note is attached", json.dumps(event))
        revalidated = self.client.post(f"/api/v1/claims/{self.claim_id}/revalidate", headers=self.headers, json={"claim": self.claim})
        self.assertEqual(revalidated.status_code, 200)
        self.assertEqual(revalidated.json()["workflow_state"], "PENDING_REVIEW")
        self.assertEqual(len(revalidated.json()["evaluation_history"]), 1)
        self.assertTrue(revalidated.json()["evaluation"])

    def test_request_and_response_are_not_recorded_twice_without_a_new_request(self):
        request = {"physician_name": "Dr Example", "recipient_reference": "clinic-ref", "message": "Please send the note.", "reason": "Missing evidence."}
        first = self.client.post(f"/api/v1/claims/{self.claim_id}/information-requests", headers=self.headers, json=request)
        duplicate = self.client.post(f"/api/v1/claims/{self.claim_id}/information-requests", headers=self.headers, json=request)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(duplicate.status_code, 409)
        response = self.client.post(f"/api/v1/claims/{self.claim_id}/physician-responses", headers=self.headers, json={"response": "Received."})
        duplicate_response = self.client.post(f"/api/v1/claims/{self.claim_id}/physician-responses", headers=self.headers, json={"response": "Received again."})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["responses"][0]["sender"], None)
        self.assertEqual(duplicate_response.status_code, 409)

    def test_information_request_requires_recipient_and_message(self):
        response = self.client.post(f"/api/v1/claims/{self.claim_id}/information-requests", headers=self.headers, json={"physician_name": "Dr Example", "recipient_reference": " ", "message": " ", "reason": "Need records"})
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
