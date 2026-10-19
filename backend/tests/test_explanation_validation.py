import sys
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from AI_agent.llm_adapter import validate_explanation  # noqa: E402


def finding():
    return {
        "rule_id": "R007",
        "status": "FAIL",
        "requires_human_review": True,
        "explanation": "The total does not match the line amount.",
        "evidence": [
            {"path": "/lines/0/net_amount", "value": 10},
            {"path": "/total_amount", "value": 10},
            {"path": "/patient_id", "value": "PAT-123"},
        ],
    }


def response(explanation, recommendation="Recalculate the total from the source invoice."):
    return {
        "explanation": explanation,
        "cited_evidence_paths": ["/lines/0/net_amount"],
        "cited_rule_ids": ["R007"],
        "needs_human_review": True,
        "recommendation": recommendation,
    }


class ExplanationValidationTests(unittest.TestCase):
    def test_diagnosis_recommendation_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_explanation(
                response("The claim needs review.", "Recommend diagnosing the patient."),
                finding(),
            )

    def test_medication_dosage_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_explanation(
                response("The amount is supported.", "Tell the patient to take 50 mg."),
                finding(),
            )

    def test_prescribing_treatment_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_explanation(
                response("The amount is supported.", "Prescribe treatment immediately."),
                finding(),
            )

    def test_administrative_treatment_wording_is_allowed(self):
        output = validate_explanation(
            response("The treatment claim record is missing the required amount."),
            finding(),
        )
        self.assertEqual(output["cited_rule_ids"], ["R007"])

    def test_amount_absent_from_evidence_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_explanation(
                response("The unsupported amount is 99."),
                finding(),
            )

    def test_identifier_different_from_evidence_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_explanation(
                response("The patient PAT-999 is associated with this claim."),
                finding(),
            )

    def test_supported_value_is_allowed(self):
        output = validate_explanation(
            response("The recorded amount is 10 for patient PAT-123."),
            finding(),
        )
        self.assertEqual(output["explanation"], "The recorded amount is 10 for patient PAT-123.")

    def test_missing_required_field_is_rejected(self):
        invalid = response("The amount is supported.")
        del invalid["recommendation"]
        with self.assertRaises(ValueError):
            validate_explanation(invalid, finding())


if __name__ == "__main__":
    unittest.main()
