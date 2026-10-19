<!-- rule 017 -->
{
    "rule_id": "R017",
    "title": "New Rule",
    "severity": "medium",
    "logic": "If diagnosis is DX-EDU-02 pass, is missing or other fail",
    "corrective_action": "Please work",
    "version": "1.0.0",
    "source": "TEST"
  }

<!-- implementation_specs  - r017 -->
{
  "R017": {
    "kind": "expression",
    "schema_version": 1,
    "expression": {
      "op": "equals",
      "left": "diagnosis_code",
      "right": "DX-EDU-02"
    },
    "on_missing": "fail",
    "on_false": "fail",
    "on_true": "pass",
    "evidence_path": "diagnosis_code",
    "message": "only code 2 is accepted"
  }
}



<!-- we have 1 test failing : ) -->

(.venv) (base) PS C:\Users\ayaga\Documents\GL4\phase2\CSTAM_HealthTech\backend> .\.venv\Scripts\python.exe -m pytest tests -q
..........F......................................................... [ 80%]
.................                                                    [100%]
================================ FAILURES =================================
__ ApiRouteTests.test_explanation_accepts_rule_ids_beyond_original_range __

self = <tests.test_api.ApiRouteTests testMethod=test_explanation_accepts_rule_ids_beyond_original_range>

    def test_explanation_accepts_rule_ids_beyond_original_range(self):
        response = self.client.post(
            "/api/v1/explanations",
            json={"claim": self.claim, "rule_id": "R017", "provider": "mock"},
        )
>       self.assertEqual(response.status_code, 200)
E       AssertionError: 404 != 200

tests\test_api.py:264: AssertionError
========================= short test summary info =========================
FAILED tests/test_api.py::ApiRouteTests::test_explanation_accepts_rule_ids_beyond_original_range - AssertionError: 404 != 200
1 failed, 84 passed in 4.44s
(.venv) (base) PS C:\Users\ayaga\Documents\GL4\phase2\CSTAM_HealthTech\backend> .\.venv\Scripts\python.exe src/run_baseline.py --input data/validation/claims.jsonl --output outputs/baseline_validation_predictions.jsonl
Processed 150 claims. Catalog rules: 15. Output: outputs\baseline_validation_predictions.jsonl
(.venv) (base) PS C:\Users\ayaga\Documents\GL4\phase2\CSTAM_HealthTech\backend> .\.venv\Scripts\python.exe src/evaluate.py --gold data/validation/expected_results.jsonl --pred outputs/baseline_validation_predictions.jsonl --claims data/validation/claims.jsonl --output outputs/baseline_validation_metrics.json
{  
  "count": 2250,
  "tp": 117,
  "fp": 0,
  "fn": 0,
  "tn": 2133,
  "issue_precision": 1.0,
  "issue_recall": 1.0,
  "issue_f1": 1.0,
  "false_alarm_rate": 0.0,
  "status_accuracy": 1.0,
  "not_implemented": 0,
  "false_abstentions": 0,
  "missed_abstentions": 0
}
Report: outputs\baseline_validation_metrics.json
(.venv) (base) PS C:\Users\ayaga\Documents\GL4\phase2\CSTAM_HealthTech\backend> Get-FileHash outputs/baseline_validation_predictions.jsonl -Algorithm SHA256

Algorithm       Hash                                                       
---------       ----                                                       
SHA256          39680D251B0D450F086F74DD0B065C7DECFBFBC4088449810718411A...


(.venv) (base) PS C:\Users\ayaga\Documents\GL4\phase2\CSTAM_HealthTech\backend> 






