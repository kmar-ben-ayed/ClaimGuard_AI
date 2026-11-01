"""T8 / T8b: re-uploading a claim after a reviewer approved it (finding 1, fixed by P0.1 + review E1).

Before the fix: a second reviewer re-uploaded an approved claim with every amount tripled; the
stored claim changed (420 to 1,260 SAR), it stayed approved, and the audit log credited nobody."""

from tests import pg_support
from tests.security.support import ApiTestCase, clean_claims, headers, with_amounts_multiplied

APPROVED = "READY_TO_SUBMIT"


class ApprovedClaimTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.claim = clean_claims()[1]
        self.claim_id = self.claim["claim_id"]
        self.assertEqual(self.ingest([self.claim]).status_code, 200)

    def test_an_approval_only_covers_the_claim_that_was_approved(self):
        self.assertEqual(self.decide(self.claim_id, "rev1").status_code, 200)
        self.assertEqual(self.workflow_state(self.claim_id), APPROVED)

        self.ingest([with_amounts_multiplied(self.claim, 3)], who="rev2")

        # Either the upload was refused, or the claim left the approved state: never an approval
        # that now points at content nobody approved.
        if self.workflow_state(self.claim_id) == APPROVED:
            self.assertEqual(self.stored_claim(self.claim_id)["total_amount"], self.claim["total_amount"])

    def test_a_changed_upload_of_an_approved_claim_is_refused(self):
        self.assertEqual(self.decide(self.claim_id, "rev1").status_code, 200)
        response = self.ingest([with_amounts_multiplied(self.claim, 3)], who="rev2")
        self.assertEqual(response.status_code, 409, response.text[:300])
        self.assertEqual(response.json()["code"], "claim_under_review")

    def test_replacing_a_pending_claim_is_audited_with_the_uploader(self):
        response = self.ingest([with_amounts_multiplied(self.claim, 2)], who="rev2")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["replaced_claims"], [self.claim_id])

        events = [e for e in pg_support.audit_events(self.audit_log_path) if e["claim_id"] == self.claim_id]
        replaced = [e for e in events if e["event_type"] == "claim_replaced"]
        self.assertEqual(len(replaced), 1, sorted({(e["event_type"], e["actor"]) for e in events}))
        self.assertEqual(replaced[0]["actor"], "Reviewer Two")

    def test_an_approval_records_what_it_covers_and_reports_a_rule_change(self):
        self.assertEqual(self.decide(self.claim_id, "rev1").status_code, 200)
        approval = self.client.get(f"/api/v1/claims/{self.claim_id}/workflow", headers=headers("admin")).json()["approval"]
        self.assertEqual(approval["claim_sha256"], self.app.state.review_workflow_service.claim_sha256(self.claim))
        self.assertTrue(approval["claim_unchanged"])
        self.assertTrue(approval["rules_unchanged"])

        self.app.state.claim_service.rules_config["rules_version"] = "rules-changed-after-approval"
        approval = self.client.get(f"/api/v1/claims/{self.claim_id}/workflow", headers=headers("admin")).json()["approval"]
        self.assertFalse(approval["rules_unchanged"])

        reviewer_approvals = [e for e in pg_support.audit_events(self.audit_log_path) if e["event_type"] == "reviewer_approval"]
        self.assertEqual(reviewer_approvals[-1]["payload"]["claim_sha256"], approval["claim_sha256"])

    def test_an_identical_upload_of_an_approved_claim_is_accepted(self):
        self.assertEqual(self.decide(self.claim_id, "rev1").status_code, 200)
        self.assertEqual(self.ingest([self.claim, clean_claims()[2]], who="rev2").status_code, 200)
        self.assertEqual(self.workflow_state(self.claim_id), APPROVED)

    def test_an_auditor_cannot_upload_claims(self):
        response = self.ingest([with_amounts_multiplied(self.claim, 3)], who="auditor")
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.stored_claim(self.claim_id)["total_amount"], self.claim["total_amount"])

    def test_upload_requires_sign_in(self):
        response = self.client.post("/api/v1/ingest/jsonl", json={"text": "{}"})
        self.assertEqual(response.status_code, 401, response.text)
        # A signed-in reviewer sees the claim unchanged afterwards.
        stored = self.client.get(f"/api/v1/claims/{self.claim_id}", headers=headers("rev1")).json()["claim"]
        self.assertEqual(stored["total_amount"], self.claim["total_amount"])


class ApprovalStaleTests(ApiTestCase):
    """E1: an approval only counts for the claim and rules it was given under."""

    def setUp(self):
        super().setUp()
        self.claim = clean_claims()[1]
        self.claim_id = self.claim["claim_id"]
        self.assertEqual(self.ingest([self.claim]).status_code, 200)
        self.assertEqual(self.decide(self.claim_id, "rev1").status_code, 200)

    def check(self):
        return self.client.post(f"/api/v1/claims/{self.claim_id}/workflow/submission-check", headers=headers("rev1"))

    def test_an_unchanged_approval_passes_the_submission_check(self):
        response = self.check()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["ready"])

    def test_a_rule_change_after_approval_sends_the_claim_back_to_review(self):
        self.app.state.claim_service.rules_config["rules_version"] = "rules-changed-after-approval"
        response = self.check()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "approval_stale")
        self.assertEqual(self.workflow_state(self.claim_id), "PENDING_REVIEW")
        self.assertIn("approval_stale", [e["event_type"] for e in pg_support.audit_events(self.audit_log_path)])
        self.assertEqual(self.check().json()["code"], "not_approved")

    def test_a_later_transition_on_a_stale_approval_is_refused_too(self):
        self.app.state.claim_service.rules_config["rules_version"] = "rules-changed-after-approval"
        response = self.client.post(f"/api/v1/claims/{self.claim_id}/workflow/undo", headers=headers("rev1"))
        self.assertEqual(response.json()["code"], "approval_stale")
        self.assertEqual(self.workflow_state(self.claim_id), "PENDING_REVIEW")


class ApproveAndUploadRaceTests(ApiTestCase):
    def test_an_approval_racing_a_changed_upload_never_covers_unapproved_content(self):
        import threading

        claim = clean_claims()[1]
        claim_id = claim["claim_id"]
        for round_number in range(3):
            self.assertEqual(self.ingest([claim]).status_code, 200)
            changed = with_amounts_multiplied(claim, round_number + 2)
            threads = [threading.Thread(target=self.decide, args=(claim_id, "rev1")),
                       threading.Thread(target=self.ingest, args=([changed], "rev2"))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            if self.workflow_state(claim_id) == APPROVED:
                approval = self.client.get(f"/api/v1/claims/{claim_id}/workflow", headers=headers("admin")).json()["approval"]
                self.assertTrue(approval["claim_unchanged"], f"round {round_number}: approved content was replaced")
                self.assertEqual(self.client.post(f"/api/v1/claims/{claim_id}/workflow/undo", headers=headers("rev1")).status_code, 200)
