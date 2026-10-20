# PostgreSQL setup

PostgreSQL is the API's system of record and `DATABASE_URL` is required: the API refuses
to start without it. Everything it stores lives there:

| Data | Tables |
|---|---|
| Accounts and sign-in | `app.users`, `app.sessions`, `app.login_failures` |
| Email invitations | `app.user_invitations`, `app.invitation_email_outbox` |
| Ingested claims and their results | `app.ingestion_state`, `app.ingestion_fingerprints` |
| Review workflow | `app.claim_workflow` |
| Rule specs and drafts | `app.rule_spec_revisions` (append-only), `app.active_rule_specs`, `app.rule_drafts` |
| Supporting evidence | `app.evidence_documents`, `app.evidence_passages` |
| Audit log | `audit.events` (append-only, hash-chained), `audit.anchors` (signed head) |

The rule catalogue and reference data (`backend/rules/*.json`) stay files, as before.

## When PostgreSQL is down

| | During an outage |
|---|---|
| Claims, evaluations, runs, workflow records, evidence document lists | read from a local cache file, `outputs/read_cache.sqlite3` (read-only) |
| Signing in | refused (`503`) |
| A session PostgreSQL confirmed in the last 5 minutes | still recognised, from memory only, for reading |
| Any change: uploads, evaluations, decisions, rule edits, account changes, evidence search, audit events | refused with `503 database_unavailable` and `Retry-After` |
| Users, sessions, rules, audit log | never cached: requests for them get the same 503 |

- The first failed call marks PostgreSQL down for 5 seconds, so later calls fail at once
  instead of each waiting for a timeout; then it is tried again. Errors from a working
  server (a deadlock, a lock timeout, a cancelled query) are not counted as an outage.
- The cache is refreshed from PostgreSQL after every write, at startup, and every 60 seconds
  (`CLAIMGUARD_CACHE_REFRESH_SECONDS`), so changes made by other API processes reach it too.
  PostgreSQL always wins: the cache is never written back.
- If the API starts while PostgreSQL is down, it starts read-only from the existing cache.
  The rules are not cached, so claim pages show each finding's confidence as recorded
  (marked `"confidence_source": "stored"`), and evaluation answers 503. When PostgreSQL is
  back, the rules load on first use; no restart is needed.
- Opening a claim also records a "review opened" audit event; during an outage that call
  answers 503 while the page itself still reads.

## Two logins, on purpose

| Login | Used by | Can |
|---|---|---|
| `cg_owner` | `python -m db.migrate`, backups, the import | create and alter tables |
| `cg_app` | the running API (`DATABASE_URL`) | read and write `app.*`, append to `audit.*` |

The API never connects as the owner, so a bug or an injection in the API cannot drop
tables or rewrite the audit log. The audit tables refuse `UPDATE`, `DELETE` and `TRUNCATE`
for everyone, the owner included, and a trigger refuses any event that does not extend
the hash chain. See [AUDIT_LOG.md](AUDIT_LOG.md).

## Local setup (Docker)

From `backend/`, with the variables from `.env.example` filled in `backend/.env`:

```bash
docker compose -f docker-compose.db.yml up -d --wait
```

```bash
PYTHONPATH=src python -m db.migrate
```

Create the application login once (its own password, not the owner's):

```bash
docker exec -it claimguard-db psql -U cg_owner -d claimguard -c "CREATE ROLE cg_app LOGIN PASSWORD 'APP_PASSWORD'; GRANT cg_app_rw, cg_audit_append TO cg_app;"
```

Then set `DATABASE_URL=postgresql://cg_app:APP_PASSWORD@127.0.0.1:5432/claimguard`, set
the audit checkpoint key and the one-time initialization flag ([AUDIT_LOG.md](AUDIT_LOG.md#initialization-backup-and-recovery)),
create the first administrator, and start the API:

```bash
python src/create_user.py --email admin@example.org --name "Admin One"
```

```bash
python src/api.py
```

The database port is published on `127.0.0.1` only, never on the network.

## Moving existing data in

If this machine ran the API before, its data is in SQLite files and `audit_log.jsonl`
under `backend/outputs/`. Import it once, after migrating and before the API first starts
on PostgreSQL (the tool refuses to write into tables that already hold data):

```bash
PYTHONPATH=src python -m db.import_sqlite
```

```bash
PYTHONPATH=src python -m db.import_sqlite --apply
```

The first command is a dry run. The audit chain is imported only if it verifies (and its
checkpoint file matches, when a key is set). Sessions are not imported: everyone signs in
again. The old files are only read.

## Email invitations

Administrators invite people from Admin > Users. The invitee gets a one-time link valid for
24 hours and sets their own password. Invitations grant reviewer or auditor access only.
Needs, in `backend/.env`:

- `INVITATION_OUTBOX_KEY`: encrypts links while they wait to be sent. Generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, and `SMTP_USERNAME`/`SMTP_PASSWORD` when the server needs them. The connection always uses TLS (STARTTLS, or `SMTP_USE_SSL=true`).
- `FRONTEND_BASE_URL`: where the link points. HTTPS except for `localhost`.

Without the key, inviting answers 503 and nothing is written. A background worker sends
queued emails and retries failures with backoff (up to 8 attempts); several API processes
can run it safely.

## Backups

```bash
powershell -File scripts/backup.ps1
```

```bash
powershell -File scripts/restore_drill.ps1 -BackupPath backups/claimguard-YYYYMMDD-HHMMSS.dump
```

The backup is a `pg_dump` into `backend/backups/` (git-ignored). The restore drill loads a
backup into a new scratch database, verifies the audit chain there and drops it; the real
database is never touched. Run a drill for every backup you intend to rely on. Keep the
audit checkpoint key backed up separately from the database backups.

## Running the tests

The whole suite runs against PostgreSQL (CI does this on every push). Locally, start a
throwaway server and point `TEST_DATABASE_URL` at it. The database name must end in `_test`
or `_ci`; anything else is refused. Every app a test builds gets its own database, cloned
from a migrated template and dropped when the run ends. `backend/.env`'s `DATABASE_URL` is
never used by tests. Without `TEST_DATABASE_URL`, tests that need PostgreSQL are skipped.

```bash
docker run -d --name cg-test-db -e POSTGRES_PASSWORD=testpw -e POSTGRES_DB=claimguard_test -p 127.0.0.1:55432:5432 postgres:16
```

```bash
TEST_DATABASE_URL=postgresql://postgres:testpw@127.0.0.1:55432/claimguard_test python -m pytest -q
```

## Migrations

Files in `backend/db/migrations/` are applied once each, in order, each in one
transaction. Never edit an applied file: add the next `NNNN_*.sql` instead.
