# Test evaluation report

Phase 2 deliverable: detection metrics, F1 score, false-positive rate, latency and limitations.
Measured on 2026-10-20 on branch `db_integration_hitl_rag`, with the 15 reference rules
(`backend/rules/reference_specs.json`).

## Method

- Every (claim, rule) pair is one prediction. The official scorer `backend/src/evaluate.py`
  compares it with the gold label in `data/<split>/expected_results.jsonl`.
- **Positive class: `FAIL`** (an administrative issue). Precision, recall and F1 are computed on
  it; the false-alarm rate is the share of non-issue pairs wrongly flagged as `FAIL`.
- **Status accuracy** checks the exact status, including `UNABLE_TO_ASSESS` (missing data) and
  `NOT_APPLICABLE`, so abstaining is scored too.
- The engine is deterministic: the AI layer explains findings but never changes a status, so
  these metrics do not depend on a model.

## Detection quality

| Split | Claims | Pairs | TP | FP | FN | TN | Precision | Recall | F1 | False-alarm rate | Status accuracy |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Validation** | 150 | 2,250 | 117 | 0 | 0 | 2,133 | 1.00 | 1.00 | **1.00** | **0.00** | 1.00 |
| Development | 400 | 6,000 | 319 | 0 | 0 | 5,681 | 1.00 | 1.00 | 1.00 | 0.00 | 1.00 |
| Stress | 52 (50 labelled) | 750 | 26 | 0 | 0 | 724 | 1.00 | 1.00 | 1.00 | 0.00 | 1.00 |

- **Macro F1 across the 15 rule categories: 1.00** on every split (each rule scores 1.00 on its own).
- **Valid claims are preserved:** 0 false positives on 8,538 non-issue pairs.
- No missed abstentions and no false abstentions: a rule that cannot decide (missing data)
  says `UNABLE_TO_ASSESS` and sends the claim to a human instead of guessing.
- The stress split contains 2 claims without gold labels; the scorer reports and excludes them.

## Latency

Rule evaluation, in process, all 15 rules per claim:

| Split | Median | p95 | Max |
|---|---:|---:|---:|
| Validation | 0.66 ms | 1.26 ms | 540 ms (first call: warm-up) |
| Development | 0.67 ms | 1.44 ms | 2.1 ms |
| Stress | 0.63 ms | 1.07 ms | 1.7 ms |

End to end, scoring the whole validation split from the command line (start-up included) takes
about 2.2 seconds. AI explanations are generated on demand per finding and depend on the model
provider; without one, the deterministic fallback answers instantly.

## Reproduce

From `backend/` (no database needed: without `DATABASE_URL` the reference rules are scored):

```bash
python src/run_baseline.py --input data/validation/claims.jsonl --output outputs/predictions.jsonl
python src/evaluate.py --gold data/validation/expected_results.jsonl --pred outputs/predictions.jsonl --claims data/validation/claims.jsonl --output outputs/eval_validation.json
```

The same metrics are live in the web app (**Analytics**), through `GET /api/v1/quality/{split}`,
which scores the rules currently running, including rules added at runtime.

## Automated tests

517 backend tests (`backend/tests/`) run against PostgreSQL on every push (GitHub Actions,
`.github/workflows/postgres.yml`). They cover ingestion and FHIR edge cases, every rule, the
findings schema, AI output guards, the review workflow, access control per role, the audit
chain (tampering, truncation, forks), evidence retrieval, database outages, invitations,
concurrency and the data import. No test calls a real model.

## Limitations

- The perfect scores are on the challenge's synthetic splits, whose rules are fully specified.
  Real payer data would be messier and would need its own labelled evaluation.
- Detection is rule-based by design; the AI explains and never decides. A situation no rule
  describes is not detected.
- Confidence is a rule's measured track record (Wilson lower bound over its validation history),
  not a calibrated probability for a single claim.
- Evidence retrieval from PDFs is lexical by default: strong on identifiers and dates, weaker on
  paraphrases. OCR is optional and only as good as the scan. Retrieved text never changes a
  rule result.
- Rules drafted at runtime from plain English are checked against generated edge cases and wait
  for the author's confirmation; their quality is measured separately (`src/run_rule_benchmark.py`,
  see [RULE_ENGINE.md](RULE_ENGINE.md)).
