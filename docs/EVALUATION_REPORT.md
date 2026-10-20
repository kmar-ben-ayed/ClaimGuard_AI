# Test evaluation report

Phase 2 deliverable: detection metrics, F1 score, false-positive rate, latency and limitations.
Measured on 2026-10-20 on branch `db_integration_hitl_rag`, with the 15 reference rules
(`backend/rules/reference_specs.json`), in the project's Docker backend image (Python 3.12).

The per-rule tables, the status breakdowns and the analysis of which rules each split can
measure are by **Ines Mtibaa**, from her validation and stress benchmark reports (2026-10-19),
re-measured here on this branch for all three splits.

## Method

- Every (claim, rule) pair is one prediction. The official scorer `backend/src/evaluate.py`
  compares it with the gold label in `data/<split>/expected_results.jsonl`.
- **Positive class: `FAIL`** (an administrative issue). Precision, recall and F1 are computed on
  it; the false-alarm rate is the share of non-issue pairs wrongly flagged as `FAIL`.
- **Macro F1** is the unweighted mean of the per-rule F1 scores. A rule with no expected `FAIL`
  in a split has no F1 there (nothing to detect), so it is left out of that split's average
  instead of being counted as 0 or 1.
- **Status accuracy** checks the exact status, including `UNABLE_TO_ASSESS` (missing data) and
  `NOT_APPLICABLE`, so abstaining is scored too.
- The engine is deterministic: the AI layer explains findings but never changes a status, so
  these metrics do not depend on a model.

## Detection quality

| Split | Claims | Pairs | TP | FP | FN | TN | Precision | Recall | Issue F1 | Macro F1 | False-alarm rate | Status accuracy |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Validation** | 150 | 2,250 | 117 | 0 | 0 | 2,133 | 1.00 | 1.00 | **1.00** | **1.00** (15 of 15 rules) | **0.00** | 1.00 |
| Development | 400 | 6,000 | 319 | 0 | 0 | 5,681 | 1.00 | 1.00 | 1.00 | 1.00 (15 of 15 rules) | 0.00 | 1.00 |
| Stress | 52 (50 labelled) | 750 | 26 | 0 | 0 | 724 | 1.00 | 1.00 | 1.00 | 1.00 (6 of 15 rules) | 0.00 | 1.00 |

- **Macro F1 is 1.00 over all 15 rule categories on validation and development.** Every rule has
  expected failures there (at least 4 per rule on validation, 10 on development) and catches all
  of them.
- **On stress, macro F1 covers 6 rules.** Only R001, R003, R009, R010, R012 and R013 have
  expected failures in the stress labels; the other 9 rules have nothing to detect there, so
  stress tests them for false alarms and exact status only (both perfect).
- **Valid claims are preserved:** 0 false positives on 8,538 non-issue pairs across the three splits.
- **Every labelled claim is fully correct:** all 15 statuses match the gold labels on
  150 / 150 validation, 400 / 400 development and 50 / 50 stress claims.
- No missed abstentions and no false abstentions: a rule that cannot decide (missing data)
  says `UNABLE_TO_ASSESS` and sends the claim to a human instead of guessing.
- The stress split contains 2 claims without gold labels (`CG-5053841E5ED4`, `CG-BEA31D25ED3F`).
  The engine processes them, but the scorer reports and excludes them, so every stress metric
  covers the 50 labelled claims.

### Per rule

FAILs is the number of expected `FAIL` labels (the support). FP and FN are 0 for every rule on
every split, so only validation shows them.

| Rule | Validation FAILs | TP | FP | FN | F1 | Development FAILs | F1 | Stress FAILs | F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R001 Required claim information | 17 | 17 | 0 | 0 | 1.00 | 36 | 1.00 | 8 | 1.00 |
| R002 Service and submission chronology | 4 | 4 | 0 | 0 | 1.00 | 11 | 1.00 | 0 | n/a |
| R003 Coverage active on service date | 7 | 7 | 0 | 0 | 1.00 | 28 | 1.00 | 3 | 1.00 |
| R004 Member and beneficiary consistency | 7 | 7 | 0 | 0 | 1.00 | 28 | 1.00 | 0 | n/a |
| R005 Provider in the supplied network | 6 | 6 | 0 | 0 | 1.00 | 26 | 1.00 | 0 | n/a |
| R006 Possible duplicate service lines | 10 | 10 | 0 | 0 | 1.00 | 24 | 1.00 | 0 | n/a |
| R007 Line arithmetic | 7 | 7 | 0 | 0 | 1.00 | 23 | 1.00 | 0 | n/a |
| R008 Required authorization reference | 4 | 4 | 0 | 0 | 1.00 | 11 | 1.00 | 0 | n/a |
| R009 Authorization record matches service | 5 | 5 | 0 | 0 | 1.00 | 15 | 1.00 | 3 | 1.00 |
| R010 Required supporting document | 5 | 5 | 0 | 0 | 1.00 | 15 | 1.00 | 3 | 1.00 |
| R011 Service code in fictional catalogue | 4 | 4 | 0 | 0 | 1.00 | 10 | 1.00 | 0 | n/a |
| R012 Claim total equals line amounts | 13 | 13 | 0 | 0 | 1.00 | 23 | 1.00 | 3 | 1.00 |
| R013 Quantity and price limits | 11 | 11 | 0 | 0 | 1.00 | 30 | 1.00 | 6 | 1.00 |
| R014 Submission window | 7 | 7 | 0 | 0 | 1.00 | 20 | 1.00 | 0 | n/a |
| R015 Currency matches policy | 10 | 10 | 0 | 0 | 1.00 | 19 | 1.00 | 0 | n/a |
| **Total** | **117** | **117** | **0** | **0** | | **319** | | **26** | |

Exact status accuracy is 100% for every rule on every split.

### Status breakdown

Every expected status was predicted exactly; there are no off-diagonal cells.

| Expected = predicted | Validation | Development | Stress |
|---|---:|---:|---:|
| `FAIL` | 117 | 319 | 26 |
| `PASS` | 1,879 | 5,014 | 599 |
| `NOT_APPLICABLE` | 181 | 487 | 63 |
| `UNABLE_TO_ASSESS` | 73 | 180 | 62 |

## Latency

Rule evaluation in process, all 15 rules per claim, in the Docker backend image on a Windows
laptop (Docker Desktop). One warm-up pass over the split, then 10 timed passes over every claim:

| Split | Timed evaluations | Mean | Median | p95 | Max | Whole split from the command line |
|---|---:|---:|---:|---:|---:|---:|
| Validation | 1,500 | 1.06 ms | 0.92 ms | 2.10 ms | 10.3 ms | 1.8 s |
| Development | 4,000 | 1.05 ms | 0.91 ms | 2.14 ms | 5.7 ms | 2.6 s |
| Stress | 520 | 1.07 ms | 0.85 ms | 2.21 ms | 6.4 ms | 1.7 s |

The command-line time includes Python start-up and loading the rules. Rule evaluation excludes
HTTP, the database, FHIR conversion and the browser. AI explanations are generated on demand per
finding and depend on the model provider; without one, the deterministic fallback answers instantly.

## Reproduce

From `backend/` (no database needed: without `DATABASE_URL` the reference rules are scored):

```bash
python src/run_baseline.py --input data/validation/claims.jsonl --output outputs/predictions.jsonl
python src/evaluate.py --gold data/validation/expected_results.jsonl --pred outputs/predictions.jsonl --claims data/validation/claims.jsonl --output outputs/eval_validation.json
```

Or with Docker only, from the project folder:

```bash
docker compose run --rm --no-deps -e DATABASE_URL= backend sh -c "python src/run_baseline.py --input data/validation/claims.jsonl --output /tmp/p.jsonl && python src/evaluate.py --gold data/validation/expected_results.jsonl --pred /tmp/p.jsonl --claims data/validation/claims.jsonl"
```

Replace `validation` with `development` or `stress` for the other splits. The `--output` file
holds the per-rule metrics (`by_rule`, where a rule with nothing to detect has `issue_f1: null`),
the status breakdown (`confusion`) and `claims_with_all_statuses_correct`.

The same metrics are live in the web app (**Analytics**), through `GET /api/v1/quality/{split}`,
which scores the rules currently running, including rules added at runtime.

## Automated tests

518 backend tests (`backend/tests/`) run against PostgreSQL on every push (GitHub Actions,
`.github/workflows/postgres.yml`). They cover ingestion and FHIR edge cases, every rule, the
findings schema, AI output guards, the review workflow, access control per role, the audit
chain (tampering, truncation, forks), evidence retrieval, database outages, invitations,
concurrency and the data import. No test calls a real model.

## Limitations

- The perfect scores are on the challenge's synthetic splits, whose rules are fully specified,
  and the reference rules were checked against these same labels. The results show the rules
  are implemented as the rulebook defines them; they do not establish accuracy on real claims,
  which would need their own labelled evaluation.
- Each rule has 4 to 17 expected failures on validation, so a perfect per-rule score rests on few
  examples. On stress, 9 rules have none, so stress cannot measure their recall.
- Claims arriving as FHIR only carry the authorization reference, not the authorization record,
  so R009 says `UNABLE_TO_ASSESS` for them (the claim goes to a reviewer). With the record
  supplied (JSONL, CSV, or FHIR with the dataset sidecar) R009 scores as above.
- Detection is rule-based by design; the AI explains and never decides. A situation no rule
  describes is not detected.
- Confidence is a rule's measured track record (Wilson lower bound over its validation history),
  not a calibrated probability for a single claim.
- These metrics score rule statuses only, not explanation quality, evidence relevance or
  reviewer decisions.
- Evidence retrieval from PDFs is lexical by default: strong on identifiers and dates, weaker on
  paraphrases. OCR is optional and only as good as the scan. Retrieved text never changes a
  rule result.
- Rules drafted at runtime from plain English are checked against generated edge cases and wait
  for the author's confirmation; their quality is measured separately (`src/run_rule_benchmark.py`,
  see [RULE_ENGINE.md](RULE_ENGINE.md)).
