# Database tables and commands

This guide explains the main tables discussed in the database and how to populate or use them. Run the commands from the `backend` directory in PowerShell, with the virtual environment active and PostgreSQL running.

Set Python's module path once per PowerShell window:

```powershell
$env:PYTHONPATH = "src"
```

## Claims and validation

| Table | What it stores |
|---|---|
| `app.ingestion_batches` | One record for each uploaded batch of claims. |
| `app.claims` | The normalized claim records. Claims uploaded through the API normally have no dataset split. |
| `app.validation_runs` | Each execution of the validation rules, including its trigger and claim count. A run may come from an upload or a dataset evaluation. |
| `app.findings` | The rule results produced for claims in a validation run. |

An ingestion batch records **what was uploaded**. A validation run records **which rule execution processed claims**. They are related, but serve different purposes.

## Reference answers (`app.ground_truth`)

`app.ground_truth` stores expected rule results for the bundled development, validation, and stress datasets. Evaluation compares actual findings with these expected answers. It is a reference answer key, not a record of a new claim upload.

To load the bundled reference data:

```powershell
python -m db.backfill
```

Backfill is intended to add the bundled claims, expected results, and initial ruleset without deleting existing records. Existing claim IDs are skipped; backfill does not overwrite or reclassify an existing claim. Therefore, check the reported claim counts by split. If a bundled claim already exists without the expected split, the current backfill may leave it that way.

## Refresh tokens (`app.refresh_tokens`)

This table is intended to store **hashed, revocable refresh tokens** associated with users. It is not populated by the current login flow, which issues access tokens and does not currently implement refresh-token creation or rotation. An empty table is expected unless that feature is added.

## Audit events and anchors

| Table | What it stores |
|---|---|
| `audit.events` | Append-only audit events, linked by a SHA-256 hash chain. Application activity writes events here. |
| `audit.anchors` | Optional signed checkpoints of the latest audit event. An anchor helps verify that the chain still matches a checkpoint created earlier. It does not encrypt events. |

Audit events are written as the application records activity; no manual command is needed to populate `audit.events`.

To create an anchor, first set a random `AUDIT_ANCHOR_KEY` (at least 32 bytes) in the ignored `backend\.env` file. Generate a key from the `backend` directory with:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Save the generated value as `AUDIT_ANCHOR_KEY` in `backend\.env`, then run:

```powershell
.\.venv\Scripts\python.exe -m audit.anchor
```

This adds a checkpoint to `audit.anchors` and prints its index and signature. The command requires existing audit events. Keep the key secret and preserve it securely; it is needed to verify the checkpoint later. Anchoring is optional.

## Evaluation (currently blocked by split assignment)

`app.eval_runs` stores aggregate evaluation metrics for one dataset split and ruleset. `app.eval_per_rule` stores the metrics for each rule in that evaluation. These tables are written by the evaluation command, not by ordinary claim ingestion.

After the bundled claims and expected answers are correctly present by split, run:

```powershell
python -m db.evaluation --split development
```

The command evaluates claims in the selected split, compares their findings with `app.ground_truth`, and records aggregate and per-rule metrics. It requires both claims and expected results for that split.

**Current database issue:** the checked database has 400 development claims and 50 stress claims already stored with a `NULL` split, and several existing claim payloads differ from the bundled files. Backfill skips existing claim IDs, so it did not assign those splits. Evaluation for development currently stops with `No claims are backfilled for split 'development'`. Resolve the split assignments and payload mismatches before rerunning evaluation; do not delete or overwrite claims just to make the command pass.
