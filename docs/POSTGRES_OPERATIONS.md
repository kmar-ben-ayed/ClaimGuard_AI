# PostgreSQL setup and operations

Follow this runbook for a new local development database. It uses Docker
Compose, the checked-in SQL migrations, a separate runtime login, and explicit
seed/backfill commands. It does not import bundled claims unless you choose the
backfill step.

## First-time setup (Windows PowerShell)

Run commands from the repository root unless a step says to change directory.
Install Docker Desktop and start it before continuing.

### 1. Configure local secrets

```powershell
Copy-Item backend\.env.example backend\.env
notepad backend\.env
```

Generate three URL-safe secrets (owner password, application password, and
JWT secret) in a private terminal:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
python -c "import secrets; print(secrets.token_urlsafe(32))"
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Put the first value in `POSTGRES_PASSWORD` and in the password portion of
`MIGRATION_DATABASE_URL`. Put the second in the password portion of
`DATABASE_URL` and use that same value for the `cg_app` password in step 5.
Put the third in `JWT_SECRET`. Keep the values private and do not commit
`backend/.env`. The generated passwords use URL-safe characters, so they can
be used directly in the database URLs. Keep the default database, owner, and
port values unless you have a specific reason to change them.

### 2. Create and start PostgreSQL

```powershell
Set-Location backend
docker compose -f docker-compose.db.yml up -d --wait
docker compose -f docker-compose.db.yml ps
```

The compose service creates the `claimguard` database and `cg_owner` login on
first startup. The named Docker volume keeps database data when the container
is restarted or recreated. Do not run `docker compose down -v` on a database
you need to keep.

### 3. Install the backend environment

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:PYTHONPATH = "src"
```

If PowerShell blocks virtual-environment activation, either allow activation
for the current terminal or run the same commands using
`.\.venv\Scripts\python.exe` instead of `python`.

### 4. Back up, then apply migrations

Back up the target database before applying migrations, especially if it
already contains data. The dump is written under the ignored `backend\backups`
directory:

```powershell
New-Item -ItemType Directory -Force .\backups | Out-Null
docker exec claimguard-db pg_dump -U cg_owner -Fc -f /tmp/claimguard-pre-migration.dump claimguard
docker cp claimguard-db:/tmp/claimguard-pre-migration.dump .\backups\claimguard-pre-migration.dump
Get-Item .\backups\claimguard-pre-migration.dump
```

Apply all pending migrations in filename order:

```powershell
$env:PGCONNECT_TIMEOUT = "5"
$env:PYTHONPATH = "src"
python -m db.migrate
```

Expected output for a fresh database names each migration as it is applied,
then prints `up to date`. Running the command again is safe: already-recorded
migrations are skipped. It reads `MIGRATION_DATABASE_URL` from `backend\.env`
and must connect as the schema owner (`cg_owner`), not as the API login.

Confirm migration history:

```powershell
docker compose -f docker-compose.db.yml exec db psql -U cg_owner -d claimguard -c "SELECT version, applied_at FROM public.schema_migrations ORDER BY version;"
```

### 5. Create the application login and set its password

The migrations create permission groups, not a login with a password. Create
the runtime login and grant it the API and audit-writer permissions:

```powershell
docker compose -f docker-compose.db.yml exec db psql -U cg_owner -d claimguard
```

At the `psql` prompt, run:

```sql
CREATE ROLE cg_app LOGIN;
\password cg_app
GRANT cg_app_rw, cg_audit_append TO cg_app;
\q
```

When prompted, enter the application password generated in step 1. In
`backend\.env`, set `DATABASE_URL` to use that password, for example:

```dotenv
DATABASE_URL=postgresql://cg_app:APP_PASSWORD@127.0.0.1:5432/claimguard
```

The migration URL uses the owner password and is for migrations only:

```dotenv
MIGRATION_DATABASE_URL=postgresql://cg_owner:OWNER_PASSWORD@127.0.0.1:5432/claimguard
```

Do not put the owner password in `DATABASE_URL`. Keep
`CLAIMGUARD_INGESTION_STORE=postgres` and `CLAIMGUARD_AUDIT_STORE=postgres`.

### 6. Seed rules and create the first administrator

These commands use `DATABASE_URL` and therefore connect as `cg_app`:

```powershell
$env:PYTHONPATH = "src"
python -m db.seed_ruleset
python -m auth.seed_admin
```

Enter the administrator email, display name, and password when prompted. The
password is hashed before it is stored. The ruleset seed does not load claims.

To invite additional team members, configure `FRONTEND_BASE_URL` and the SMTP
settings (`SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, and, when required,
`SMTP_USERNAME`/`SMTP_PASSWORD`) in the local `backend\.env`. Use an
application-specific SMTP credential. `SMTP_USE_SSL=true` is for implicit TLS
(commonly port 465); otherwise the sender requires STARTTLS (commonly port
587). Generate an outbox encryption key locally after installing requirements:

```powershell
.\.venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Set the output as `INVITATION_OUTBOX_KEY` in `backend\.env`. Keep this key
stable and secret: queued invitation tokens are encrypted with it, and cannot
be delivered if the key is lost or changed. The API saves an invitation, its
audit entry, and an encrypted email job in one PostgreSQL transaction. A
background worker sends queued emails and retries transient failures with
backoff; after successful delivery the encrypted token is removed. SMTP is
outside PostgreSQL, so delivery is at-least-once: a crash after SMTP accepts a
message but before the worker records success can cause a duplicate email,
but cannot commit an invitation without its audit record. Fix SMTP settings
and use **resend** if a message reaches its retry limit. The admin invitation
list shows the delivery state; use **Refresh status** to see worker updates.

The admin invites a user from **System Admin → User invitations**. New team
members receive the `reviewer` role by default (an admin may invite an
`auditor`) and choose their own password from the one-time link, valid for 24
hours. They also choose the display name shown in their profile and the audit
trail. The app never sends or stores a temporary password. Migration
`0004_user_invitations` adds invitation storage and preserves existing accounts
as email-verified; new accounts become verified only after invitation
acceptance.

Migration `0005_invitation_email_outbox` adds the transactional email queue.

### 7. Load the bundled reference dataset before using the UI

If you want the bundled development, validation, and stress claims, their
expected results, or split evaluation, run backfill now—after setting up the
admin and before uploading or ingesting those same bundled claims through the
UI:

```powershell
python -m db.backfill
```

This seeds the initial ruleset, bundled claims, and expected results. It does
not clear existing data. Existing claim IDs are skipped, so running it after
those claims have already been ingested can leave their dataset split unset.
Skip backfill only if you do not need the bundled reference data or dataset
evaluation; you can then use the UI to ingest your own claims.

Check the contents:

```powershell
docker compose -f docker-compose.db.yml exec db psql -U cg_owner -d claimguard -c "SELECT split, count(*) FROM app.claims GROUP BY split ORDER BY split;"
docker compose -f docker-compose.db.yml exec db psql -U cg_owner -d claimguard -c "SELECT split, count(*) FROM app.ground_truth GROUP BY split ORDER BY split;"
docker compose -f docker-compose.db.yml exec db psql -U cg_owner -d claimguard -c "SELECT count(*) AS active_rulesets FROM app.ruleset_versions WHERE is_active;"
```

There must be exactly one active ruleset. If you skipped backfill, zero bundled
claims and zero ground-truth rows are expected.

### 8. Start the API and frontend

With the PowerShell terminal still in `backend`:

```powershell
$env:PYTHONPATH = "src"
python src/api.py --host 127.0.0.1 --port 8000
```

The API uses the PostgreSQL `DATABASE_URL`; it does not migrate or seed the
database automatically. Open `http://127.0.0.1:8000/docs` to check the API, and
sign in to the frontend with the administrator created in step 6.

### What fills the tables during normal use

Backfill loads the bundled ruleset, claims, and expected answers. It does not
create audit events. After the API starts, using the UI/API writes records as
actions happen: uploading claims creates ingestion batches, validation runs,
findings, and related records; rule evaluations and review or account actions
write audit events to `audit.events`. The audit table starts empty in a fresh
database and grows as the application records actions. Dataset metric tables
are populated only by the separate split-evaluation command, after the matching
claims and expected answers exist for that split. Audit anchors are optional
and are created only by `python -m audit.anchor`.

## Existing database: apply a later migration

1. Confirm `POSTGRES_DB`, `MIGRATION_DATABASE_URL`, and the Docker Compose
   database/port all refer to the intended database.
2. Take and verify a custom-format `pg_dump` backup using step 4.
3. From `backend`, activate its virtual environment and set
   `$env:PYTHONPATH = "src"`.
4. Run `python -m db.migrate` and confirm the migration version appears in
   `public.schema_migrations`.

If the command appears to hang before printing `applying ...`, it is waiting
for the database connection. Check that Docker is running and the URL host,
port, database, and owner credentials are correct. `PGCONNECT_TIMEOUT=5`
makes connection failures return promptly.

Never edit a migration that is already recorded as applied; add a new numbered
migration instead. Do not use the API owner account as the runtime database
login.

## Rebuild a demo database (destructive)

For a complete local demo reset, use a dedicated database whose name ends in
`_demo`. Both database URLs in `backend\.env` must target that same local
database and compose port. The script backs up the old database, asks you to
confirm the database name, removes and recreates the Docker volume, applies
migrations, prompts for an administrator, and backfills reference data:

```powershell
.\backend\scripts\rebuild_demo.ps1
```

This deletes the selected demo database volume. Do not run it against a
database with data you need or against a production database.

## Restore drill

Test a custom-format dump against a scratch database:

```powershell
.\backend\scripts\restore_drill.ps1 -BackupPath .\backend\backups\pre-demo-reset-YYYYMMDD-HHMMSS.dump
```

The drill restores to a uniquely named scratch database, runs the development
golden-response test, and drops only that scratch database.

## Audit head anchors

Keep `AUDIT_ANCHOR_KEY` in the ignored backend `.env` or a secret manager, never
in PostgreSQL or source control. Generate a random key with at least 32 bytes,
then periodically run from `backend`:

```powershell
.\.venv\Scripts\python.exe -m audit.anchor
```

The command locks against concurrent audit writes, stores an HMAC-SHA256 anchor
in `audit.anchors`, and prints the anchored chain head hash for the operational
report. Preserve the key outside the database so the signature can be verified
independently.

## Continuous integration

`.github/workflows/postgres.yml` provisions an empty PostgreSQL service, applies
all checked-in migrations, backfills reference data, and runs the PostgreSQL
audit, backfill, ingestion, and evaluation integration gates.
