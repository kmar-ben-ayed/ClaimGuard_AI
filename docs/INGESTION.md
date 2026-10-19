# Data Ingestion & Normalisation

## Supported inputs

| Input | Endpoint | Notes |
|---|---|---|
| Normalised claims (JSON array, single object, or JSON Lines) | `POST /api/v1/ingest/jsonl` `{text}` | Bad lines reported as `PARSE_ERROR` without failing the batch |
| Relational CSV pack | `POST /api/v1/ingest/csv` `{files}` | Exactly `claims.csv, lines.csv, coverage.csv, authorizations.csv, attachments.csv` |
| FHIR R4 Bundle(s) (collection) | `POST /api/v1/ingest/fhir` `{text, sidecar_split?}` | One bundle per claim; array, object or NDJSON |
| FHIR structural check only | `POST /api/v1/fhir/validate` `{bundle | text}` | Returns findings, never raises |
| Export claim to FHIR | `POST /api/v1/fhir/export` `{claim}` | `claim_to_bundle` |

The ingestion screen detects FHIR `Bundle` resources in `.json` and `.jsonl` uploads and routes them through the FHIR adapter. Other JSON/JSONL uploads are treated as normalized claims.

## FHIR mapping principles (`normalisation/fhir_adapter.py`)

1. Nothing is invented: absent field -> `None` -> rule engine yields `UNABLE_TO_ASSESS` / `FAIL`.
2. FHIR is lossy for this dataset (authorization details, notes). An optional **sidecar** (normalised claim from a dataset split) restores them; without it the response carries an `authorization_warning` (R009 may be `UNABLE_TO_ASSESS`).
3. Attachment content is decoded for display only, never executed; payloads capped at 200 000 bytes.
4. Custom extensions: `line-authorization-id`, `authorization-details`; custom code systems under `https://claimguard.example/codes`.

## Resilience

- Request body limited to 5 MB (413 `body_too_large`).
- A malformed bundle rejects only that bundle (`FHIR_INVALID` / `FHIR_MALFORMED`).
- Duplicate `claim_id` inside a batch -> `DUPLICATE_CLAIM_ID`.
- Re-uploading identical content is idempotent (SHA-256 fingerprint cache) and does not re-write audit events.
- Accumulated claims from successive uploads are available at `GET /api/v1/claims` and `GET /api/v1/claims/{claim_id}`.

## Persistence rollout

PostgreSQL is the only runtime persistence backend. `CLAIMGUARD_INGESTION_STORE`
and `CLAIMGUARD_AUDIT_STORE` must be unset or set to `postgres`; local file
stores, SQLite, and dual-write mode are rejected for normal API startup instead
of silently starting with local state. Both settings default to `postgres`.

For a fresh database, apply the migrations, seed the active ruleset without
loading bundled claims, then create the first administrator and start the API:

```powershell
Set-Location backend
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m db.seed_ruleset
.\.venv\Scripts\python.exe -m auth.seed_admin
```

The API starts only when PostgreSQL is reachable and an active ruleset exists.
An empty `app.claims` table is a valid fresh state: `GET /api/v1/claims` returns
an empty response, and the operational UI does not substitute packaged JSONL
or demo metrics. `GET /api/v1/datasets/{split}`, FHIR sidecars, and legacy FHIR
export routes read only claims already stored in PostgreSQL with that split. To
load the bundled reference dataset intentionally, run `python -m db.backfill`;
this is an explicit backfill, not an API startup action.

Ingestion writes normalized rows to `app.ingestion_batches`, `app.claims`,
`app.validation_runs`, `app.findings`, `app.explanations`, and
`app.review_cases` in one transaction. Re-uploading identical content is
idempotent, and the PostgreSQL store rejects a repeated `claim_id` with a
different canonical payload rather than silently reusing it.

The response reconstruction contract is covered by
[`tests/test_pg_ingestion_store.py`](../backend/tests/test_pg_ingestion_store.py)
and the compressed legacy SQLite development golden response. The golden includes
all 400 development claims and 6,000 rule results; only `batch_id` is excluded
from comparison.

## Split evaluation

After migrating and backfilling a PostgreSQL database, run an evaluation with:

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m db.evaluation --split development
```

The runner evaluates every claim in the selected database split, stores one
`validation_runs` row and its findings, and derives per-rule and aggregate
metrics from `app.v_findings_vs_truth` filtered to that run ID. The same
transaction writes `eval_runs` and `eval_per_rule`. F1 is macro-averaged across
rules; false-positive rate is calculated across all labeled claim/rule pairs.
Latency p50/p95 measure the deterministic engine time per claim, excluding
database persistence.

`tests/test_pg_ingestion_store.py` compares the database metrics with the
repository's `evaluate.py` scorer on the full development split. The original
8.1 metrics artifact referenced by `SHA256SUMS.json` is currently absent, so
this verifies scorer/SQL parity but does not establish historical 8.1 metric
parity.

## Response shape

```json
{
  "batch_id": "…",
  "claims": [ /* normalised claims */ ],
  "evaluations": { "CLM-0001": [ /* 15 findings */ ] },
  "rejected": [ { "index": 2, "reason": "FHIR_INVALID", "findings": [] } ],
  "fhir_findings": [ { "claim_id": "CLM-0001", "findings": [] } ],
  "authorization_warning": null
}
```