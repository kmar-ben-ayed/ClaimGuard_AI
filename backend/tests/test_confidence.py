import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from AI_agent.confidence import assess
from AI_agent.llm_adapter import GroundedExplanationAgent, MockExplanationProvider
from rule_engine.track_record import TrackRecord
from api_app.main import create_app
from rule_engine.engine_core import load_jsonl


class ConfidenceAssessmentTests(unittest.TestCase):
    def test_unable_to_assess_has_known_evidence_ratio(self):
        finding = {
            "status": "UNABLE_TO_ASSESS",
            "severity": "high",
            "evidence": [
                {"path": "/a", "value": "x"},
                {"path": "/b", "value": None},
                {"path": "/c", "value": 1},
                {"path": "/d", "value": 2},
            ],
        }
        assessment = assess(finding, {"cited_evidence_paths": ["/a", "/c"]}, "llm")
        self.assertEqual(assessment["evidence_completeness"], 0.75)

    def test_fail_with_null_evidence_keeps_completeness_none(self):
        finding = {
            "status": "FAIL",
            "severity": "high",
            "evidence": [
                {"path": "/a", "value": None},
                {"path": "/b", "value": 2},
            ],
        }
        assessment = assess(finding, {"cited_evidence_paths": ["/a"]}, "llm")
        self.assertIsNone(assessment["evidence_completeness"])

    def test_grounding_is_computed_from_allowed_paths(self):
        finding = {
            "status": "FAIL",
            "severity": "high",
            "evidence": [
                {"path": "/a", "value": "x"},
                {"path": "/b", "value": "y"},
                {"path": "/c", "value": "z"},
                {"path": "/d", "value": "w"},
            ],
        }

        full = assess(finding, {"cited_evidence_paths": ["/a", "/b", "/c", "/d"]}, "llm")
        partial = assess(finding, {"cited_evidence_paths": ["/a"]}, "llm")

        self.assertEqual(full["explanation_grounding"], 1.0)
        self.assertEqual(partial["explanation_grounding"], 0.25)

    def test_fallback_escalates(self):
        finding = {"status": "FAIL", "severity": "medium", "evidence": [{"path": "/a", "value": "x"}]}
        assessment = assess(finding, {"cited_evidence_paths": ["/a"]}, "fallback")
        self.assertIn("ai_explanation_failed", assessment["escalation_reasons"])
        self.assertTrue(assessment["escalate"])

    def test_high_severity_fail_requires_review(self):
        finding = {"status": "FAIL", "severity": "high", "evidence": [{"path": "/a", "value": "x"}]}
        assessment = assess(finding, {"cited_evidence_paths": ["/a"]}, "llm")
        self.assertIn("high_severity", assessment["escalation_reasons"])
        self.assertTrue(assessment["escalate"])

    def test_medium_fail_with_full_grounding_does_not_escalate(self):
        finding = {"status": "FAIL", "severity": "medium", "evidence": [{"path": "/a", "value": "x"}]}
        assessment = assess(finding, {"cited_evidence_paths": ["/a"]}, "llm")
        self.assertFalse(assessment["escalate"])

    def test_pass_is_not_reviewed_and_has_zero_priority(self):
        finding = {"status": "PASS", "severity": "high", "evidence": [{"path": "/a", "value": "x"}]}
        assessment = assess(finding, {"cited_evidence_paths": ["/a"]}, "skipped")
        self.assertEqual(assessment["review_priority"], 0)
        self.assertFalse(assessment["escalate"])

    def test_not_implemented_escalates(self):
        finding = {"status": "NOT_IMPLEMENTED", "severity": "medium", "evidence": []}
        assessment = assess(finding, {"cited_evidence_paths": []}, "llm")
        self.assertIn("not_implemented", assessment["escalation_reasons"])
        self.assertTrue(assessment["escalate"])

    def test_confidence_is_the_findings_whatever_wrote_the_explanation(self):
        finding = {"status": "FAIL", "severity": "medium", "evidence": [{"path": "/a", "value": "x"}],
                   "confidence": 0.8897, "confidence_kind": "uncalibrated"}
        for source in ("llm", "fallback", "skipped", "mock"):
            assessment = assess(finding, {"cited_evidence_paths": ["/a"]}, source)
            self.assertEqual((assessment["confidence"], assessment["confidence_kind"]), (0.8897, "uncalibrated"))

    def test_a_finding_without_a_measure_has_no_confidence(self):
        assessment = assess({"status": "FAIL", "severity": "medium", "evidence": [{"path": "/a", "value": "x"}],
                             "confidence": None, "confidence_kind": "not_probabilistic"},
                            {"cited_evidence_paths": ["/a"]}, "llm")
        self.assertIsNone(assessment["confidence"])
        self.assertEqual(assessment["confidence_kind"], "not_probabilistic")

    def test_grounding_uses_the_deciding_paths_when_given(self):
        finding = {"status": "UNABLE_TO_ASSESS", "severity": "medium", "decisive_evidence_paths": ["/status"],
                   "evidence": [{"path": p, "value": "x"} for p in ("/policy_id", "/patient_id", "/status")]}
        self.assertEqual(assess(finding, {"cited_evidence_paths": ["/status"]}, "llm")["explanation_grounding"], 1.0)

    def test_an_unable_result_described_as_failed_is_flagged(self):
        finding = {"status": "UNABLE_TO_ASSESS", "severity": "medium", "evidence": [{"path": "/a", "value": "x"}]}
        says_failed = {"explanation": "The claim failed the R009 rule check due to missing authorization information.",
                       "cited_evidence_paths": ["/a"]}
        hedged = {"explanation": "Without the authorization record it is unclear whether the claim failed.",
                  "cited_evidence_paths": ["/a"]}
        self.assertTrue(assess(finding, says_failed, "llm")["explanation_contradicts_status"])
        self.assertFalse(assess(finding, hedged, "llm")["explanation_contradicts_status"])

    def test_a_fail_described_as_failed_is_consistent(self):
        finding = {"status": "FAIL", "severity": "medium", "evidence": [{"path": "/a", "value": "x"}]}
        explanation = {"explanation": "The claim failed: the service code is not in the catalogue.", "cited_evidence_paths": ["/a"]}
        self.assertFalse(assess(finding, explanation, "llm")["explanation_contradicts_status"])

    def test_mock_text_is_not_graded_as_a_model_or_a_failure(self):
        finding = {"status": "FAIL", "severity": "medium", "evidence": [{"path": "/a", "value": "x"}, {"path": "/b", "value": "y"}]}
        assessment = assess(finding, {"cited_evidence_paths": ["/a"]}, "mock")
        self.assertNotIn("weak_grounding", assessment["escalation_reasons"])
        self.assertNotIn("ai_explanation_failed", assessment["escalation_reasons"])

    def test_explanation_api_includes_assessment_and_audit_stays_valid(self):
        claim = load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")[0]
        with tempfile.TemporaryDirectory() as tmpdir:
            audit_path = Path(tmpdir) / "audit.jsonl"
            client = TestClient(create_app(audit_log_path=audit_path, compatibility_mode=True))
            with client:
                response = client.post(
                    "/api/v1/explanations",
                    json={"claim": claim, "rule_id": "R001", "provider": "mock"},
                )
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertIn("assessment", payload)
                self.assertIn("explanation", payload)
                self.assertIn("cited_evidence_paths", payload)
                self.assertIn("cited_rule_ids", payload)
                self.assertIn("needs_human_review", payload)
                self.assertIn("recommendation", payload)
                self.assertIn("provider", payload)
                self.assertIn("fallback_used", payload)
                self.assertIn("explanation_source", payload["assessment"])
                # Reading the audit trail needs a sign-in, even with the sign-in check relaxed for tests.
                self.assertEqual(client.get("/api/v1/audit/verify").status_code, 401)


class ExplanationSourceTests(unittest.TestCase):
    """Where an explanation came from, as the response and the audit log record it."""

    @classmethod
    def setUpClass(cls):
        cls.passing = load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")[0]
        # R001 fails: a required field is missing. Its own id, stored nowhere: the server explains a
        # stored claim as stored (security plan P4.4), and an unsaved one as sent.
        cls.failing = {**cls.passing, "invoice_number": None, "claim_id": "CG-00000000F00D"}

    def explain(self, claim, provider, environment):
        with tempfile.TemporaryDirectory() as tmpdir, mock.patch.dict(os.environ, environment):
            with TestClient(create_app(audit_log_path=Path(tmpdir) / "audit.jsonl", compatibility_mode=True)) as client:
                response = client.post("/api/v1/explanations", json={"claim": claim, "rule_id": "R001", "provider": provider})
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()

    def test_without_a_model_a_finding_to_review_gets_the_fallback(self):
        payload = self.explain(self.failing, "openai", {"OPENAI_API_KEY": ""})
        self.assertEqual((payload["provider"], payload["fallback_used"]), ("engine", True))
        self.assertEqual(payload["assessment"]["explanation_source"], "fallback")
        self.assertIn("ai_explanation_failed", payload["assessment"]["escalation_reasons"])

    def test_without_a_model_a_pass_is_not_escalated(self):
        payload = self.explain(self.passing, "openai", {"OPENAI_API_KEY": ""})
        self.assertTrue(payload["fallback_used"])  # the text is the engine's own
        self.assertEqual(payload["assessment"]["explanation_source"], "skipped")
        self.assertFalse(payload["assessment"]["escalate"])

    def test_the_mock_provider_is_labelled_mock(self):
        payload = self.explain(self.failing, "mock", {})
        self.assertEqual((payload["provider"], payload["fallback_used"]), ("mock", False))
        self.assertEqual(payload["assessment"]["explanation_source"], "mock")

    def test_the_response_carries_the_explained_result_and_its_measured_confidence(self):
        payload = self.explain(self.failing, "mock", {})
        self.assertEqual(payload["finding"]["status"], "FAIL")
        self.assertTrue(payload["finding"]["evidence"])
        self.assertEqual(payload["assessment"]["confidence_kind"], "uncalibrated")
        self.assertGreater(payload["assessment"]["confidence"], 0.5)

    def test_stored_claims_are_served_with_their_rules_current_confidence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            app = create_app(audit_log_path=Path(tmpdir) / "audit.jsonl", compatibility_mode=True)
            with TestClient(app) as client:
                self.assertEqual(client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.failing)}).status_code, 200)
                # The rule's record changes after the claim was stored (new measurement, new data).
                app.state.claim_service.rules_config["track_records"]["R001"] = TrackRecord("official", {"FAIL": (5, 5)})
                expected = TrackRecord("official", {"FAIL": (5, 5)}).confidence("FAIL")
                stored = client.get(f"/api/v1/claims/{self.failing['claim_id']}").json()["evaluation"]
                self.assertEqual(next(r for r in stored if r["rule_id"] == "R001")["confidence"], expected)
                listed = client.get("/api/v1/claims").json()["evaluations"][self.failing["claim_id"]]
                self.assertEqual(next(r for r in listed if r["rule_id"] == "R001")["confidence"], expected)

    def test_the_command_line_agent_reports_its_fallback(self):
        class Broken:
            def explain(self, finding, rule):
                raise RuntimeError("no model")
        finding = {"claim_id": "C1", "rule_id": "R001", "status": "FAIL", "explanation": "Missing invoice.",
                   "corrective_action": "Add it.", "requires_human_review": True,
                   "evidence": [{"path": "/invoice_number", "value": None}]}
        self.assertTrue(GroundedExplanationAgent(Broken()).explain(finding, {})["fallback_used"])
        self.assertFalse(GroundedExplanationAgent(MockExplanationProvider()).explain(finding, {})["fallback_used"])


if __name__ == "__main__":
    unittest.main()
