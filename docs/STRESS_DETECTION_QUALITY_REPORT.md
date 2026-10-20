# Stress Detection Quality Report

**Run date:** 2026-10-19  
**Input:** all 52 records in `backend/data/stress/claims.jsonl`  
**Scored subset:** 50 claims with reference labels (750 claim-rule decisions)  
**Evaluator:** deterministic rule engine, official rules R001-R015

## Summary

| Metric | Result |
|---|---:|
| Claims processed by the engine | 52 / 52 |
| Claim-rule predictions generated | 780 (52 x 15) |
| Claims with reference labels | 50 / 52 |
| Claim-rule decisions scored | 750 |
| Macro issue F1 across rules with positive support | **1.000 (100%), 6 of 15 rules** |
| Issue precision / recall on labelled decisions | 1.000 / 1.000 |
| False-positive rate | **0 / 724 = 0%** |
| Exact status accuracy on labelled decisions | **750 / 750 = 100%** |
| Labelled claims with all 15 statuses correct | **50 / 50** |

For binary detection, `FAIL` is an issue; all other statuses count as non-FAIL. The F1 macro average is computed only over rules with at least one labelled expected `FAIL`. Nine rules have no positive examples in this stress label set, so their issue F1 is undefined and they are excluded from the macro average. This makes the 100% macro score limited to six supported rules.

## Per-rule results

| Rule | Expected FAIL support | TP | FP | FN | Issue F1 | Status accuracy |
|---|---:|---:|---:|---:|---:|---:|
| R001 - Required claim information | 8 | 8 | 0 | 0 | 1.000 | 100% |
| R002 - Service and submission chronology | 0 | 0 | 0 | 0 | n/a | 100% |
| R003 - Coverage active on service date | 3 | 3 | 0 | 0 | 1.000 | 100% |
| R004 - Member and beneficiary consistency | 0 | 0 | 0 | 0 | n/a | 100% |
| R005 - Provider in the supplied network | 0 | 0 | 0 | 0 | n/a | 100% |
| R006 - Possible duplicate service lines | 0 | 0 | 0 | 0 | n/a | 100% |
| R007 - Line arithmetic | 0 | 0 | 0 | 0 | n/a | 100% |
| R008 - Required authorization reference | 0 | 0 | 0 | 0 | n/a | 100% |
| R009 - Authorization record matches service | 3 | 3 | 0 | 0 | 1.000 | 100% |
| R010 - Required supporting document | 3 | 3 | 0 | 0 | 1.000 | 100% |
| R011 - Service code in fictional catalogue | 0 | 0 | 0 | 0 | n/a | 100% |
| R012 - Claim total equals line amounts | 3 | 3 | 0 | 0 | 1.000 | 100% |
| R013 - Quantity and price limits | 6 | 6 | 0 | 0 | 1.000 | 100% |
| R014 - Submission window | 0 | 0 | 0 | 0 | n/a | 100% |
| R015 - Currency matches policy | 0 | 0 | 0 | 0 | n/a | 100% |
| **Total** | **26** | **26** | **0** | **0** | **1.000 on 6 supported rules** | **100%** |

## Status detection

| Expected status | Predicted status | Count |
|---|---|---:|
| FAIL | FAIL | 26 |
| NOT_APPLICABLE | NOT_APPLICABLE | 63 |
| PASS | PASS | 599 |
| UNABLE_TO_ASSESS | UNABLE_TO_ASSESS | 62 |

## Latency

The warmed, in-process deterministic evaluator was timed for 520 claim evaluations (10 passes over all 52 input claims; configuration and one warm-up pass excluded):

| Measurement | Result |
|---|---:|
| Mean per claim | 1.221 ms |
| Median per claim | 1.021 ms |
| p95 per claim | 2.226 ms |
| Maximum observed | 19.461 ms |

The complete CLI run processed all 52 claims in 2.451 seconds wall-clock, including process startup and setup. The in-process timing measures deterministic rule evaluation only; it excludes HTTP, database, FHIR conversion, frontend rendering, and LLM explanation calls.

## Labels and exclusions

The stress input contains 52 claim records, while `expected_results.jsonl` covers 50 claims (750 labels). The scorer reported and excluded these two unlabeled claims from quality metrics:

- `CG-5053841E5ED4`
- `CG-BEA31D25ED3F`

Both claims were still processed by the baseline, producing 30 additional predictions that could not be scored. The 0% false-positive rate and 100% status accuracy apply only to the 50 labelled claims.

## Reproduction

Run from `backend/`:

```powershell
$env:UV_CACHE_DIR = Join-Path $PWD "outputs\uv-cache"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $PWD "outputs\uv-python"

uv.exe run --python 3.11 --with-requirements requirements.txt -- python src/run_baseline.py `
  --input data/stress/claims.jsonl `
  --output outputs/detection-quality-stress/predictions.jsonl

uv.exe run --python 3.11 --with-requirements requirements.txt -- python src/evaluate.py `
  --gold data/stress/expected_results.jsonl `
  --pred outputs/detection-quality-stress/predictions.jsonl `
  --claims data/stress/claims.jsonl `
  --output outputs/detection-quality-stress/metrics.json
```

The predictions and machine-readable metrics from this run are in `backend/outputs/detection-quality-stress/` (generated files are ignored by Git).

## Limitations

- Two of the 52 stress claims do not have expected results and cannot contribute to measured accuracy, F1, or false-positive rate.
- Nine rules have no expected FAIL cases among the labelled claims; this test cannot measure their issue recall or F1.
- The expected results are synthetic project labels, and the reference rules are documented as verified against those labels. Results show conformance to the supplied benchmark, not independent accuracy on real claims.
- This report measures deterministic rule statuses only. It does not score AI explanation quality, semantic evidence relevance, reviewer decisions, calibration, or payment validity.
