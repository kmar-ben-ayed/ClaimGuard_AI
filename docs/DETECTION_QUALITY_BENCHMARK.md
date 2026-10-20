# Detection Quality & Benchmark Report

**Run date:** 2026-10-19  
**Evaluation scope:** all 150 claims in `backend/data/validation/claims.jsonl`  
**Evaluator:** deterministic rule engine, official rules R001-R015  
**Labels:** matching rows from `backend/data/validation/expected_results.jsonl`

## Summary

| Metric | Result |
|---|---:|
| Claim-rule decisions | 2,250 (150 claims x 15 rules) |
| Macro issue F1 across rules | **1.000 (100%)** |
| Micro issue F1 | **1.000 (100%)** |
| Issue precision / recall | 1.000 / 1.000 |
| False-positive rate | **0 / 2,133 = 0%** |
| Exact rule-status accuracy | **2,250 / 2,250 = 100%** |
| Claims with all 15 statuses correct | **150 / 150** |
| Unimplemented rules / false abstentions / missed abstentions | 0 / 0 / 0 |

The issue metrics treat `FAIL` as a detected issue. `PASS`, `NOT_APPLICABLE`, and `UNABLE_TO_ASSESS` are non-FAIL for this binary metric. The full status accuracy separately checks all four statuses exactly.

Macro F1 is the unweighted mean of the per-rule issue F1 values. All 15 rules had expected `FAIL` examples in this validation set, so none had an undefined F1. Each rule scored 1.000.

## Per-rule results

| Rule | Expected FAILs (support) | TP | FP | FN | Issue F1 | Status accuracy |
|---|---:|---:|---:|---:|---:|---:|
| R001 - Required claim information | 17 | 17 | 0 | 0 | 1.000 | 100% |
| R002 - Service and submission chronology | 4 | 4 | 0 | 0 | 1.000 | 100% |
| R003 - Coverage active on service date | 7 | 7 | 0 | 0 | 1.000 | 100% |
| R004 - Member and beneficiary consistency | 7 | 7 | 0 | 0 | 1.000 | 100% |
| R005 - Provider in the supplied network | 6 | 6 | 0 | 0 | 1.000 | 100% |
| R006 - Possible duplicate service lines | 10 | 10 | 0 | 0 | 1.000 | 100% |
| R007 - Line arithmetic | 7 | 7 | 0 | 0 | 1.000 | 100% |
| R008 - Required authorization reference | 4 | 4 | 0 | 0 | 1.000 | 100% |
| R009 - Authorization record matches service | 5 | 5 | 0 | 0 | 1.000 | 100% |
| R010 - Required supporting document | 5 | 5 | 0 | 0 | 1.000 | 100% |
| R011 - Service code in fictional catalogue | 4 | 4 | 0 | 0 | 1.000 | 100% |
| R012 - Claim total equals line amounts | 13 | 13 | 0 | 0 | 1.000 | 100% |
| R013 - Quantity and price limits | 11 | 11 | 0 | 0 | 1.000 | 100% |
| R014 - Submission window | 7 | 7 | 0 | 0 | 1.000 | 100% |
| R015 - Currency matches policy | 10 | 10 | 0 | 0 | 1.000 | 100% |
| **Total** | **117** | **117** | **0** | **0** | **1.000 macro** | **100%** |

## Status detection

| Expected status | Predicted status | Count |
|---|---|---:|
| FAIL | FAIL | 117 |
| NOT_APPLICABLE | NOT_APPLICABLE | 181 |
| PASS | PASS | 1,879 |
| UNABLE_TO_ASSESS | UNABLE_TO_ASSESS | 73 |

## Latency

The warmed, in-process deterministic evaluator was timed over 1,500 claim evaluations (10 passes over all 150 claims; configuration and one warm-up pass excluded):

| Measurement | Result |
|---|---:|
| Mean per claim | 1.578 ms |
| Median per claim | 1.301 ms |
| p95 per claim | 3.232 ms |
| Maximum observed | 37.089 ms |

A separate CLI run processed all 150 claims in 2.479 seconds wall-clock, including process startup and setup. The in-process timing measures rule evaluation only; it excludes HTTP, database, FHIR conversion, frontend rendering, and LLM explanation calls.

## Method and reproduction

The full checked-in validation split was evaluated in its existing order. For each claim, the baseline emitted one result for each official rule. `backend/src/evaluate.py` matched predictions against all expected-result rows and checked result coverage, statuses, and evidence pointers.

Reproduce from `backend/` with:

```powershell
$env:UV_CACHE_DIR = Join-Path $PWD "outputs\uv-cache"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $PWD "outputs\uv-python"

uv.exe run --python 3.11 --with-requirements requirements.txt -- python src/evaluate.py `
  --gold data/validation/expected_results.jsonl `
  --pred outputs/detection-quality-150/predictions.jsonl `
  --claims data/validation/claims.jsonl `
  --output outputs/detection-quality-150/metrics.json
```

To regenerate predictions before scoring, run `uv.exe run --python 3.11 --with-requirements requirements.txt -- python src/run_baseline.py --input data/validation/claims.jsonl --output outputs/detection-quality-150/predictions.jsonl`. The predictions and metrics used for this report are in `backend/outputs/detection-quality-150/` (generated files are ignored by Git).

## Limitations

- The validation split contains 150 synthetic claims, so this report covers the complete available validation set; it does not establish performance beyond that dataset.
- The rule reference specs are documented as verified against the expected outcomes. This run therefore demonstrates implementation conformance to the supplied synthetic labels; it does not establish independent real-world accuracy or generalization.
- Each rule has only 4-17 expected failures in this 150-claim validation set. The 100% results have limited statistical strength and should not be treated as a guarantee that future claims will be correct.
- These metrics cover deterministic rule statuses only. They do not score AI explanation quality, evidence semantic relevance, reviewer decisions, calibration, or payment validity.
- Claims, payer policies, services, and labels are fictional teaching data. The report is not a clinical, insurance, or production safety validation.
