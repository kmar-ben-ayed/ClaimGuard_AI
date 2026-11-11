# ClaimGuard command reference

Every command the project has, from starting it to creating accounts, keys, backups, audits,
rules, tests and the web app. Each tool also answers `--help`.

**Where to run them**

| Setup | Run from | Prefix |
|---|---|---|
| Local (Windows PowerShell) | `backend\` with `$env:PYTHONPATH = "src"` set once per terminal | `.\.venv\Scripts\python.exe` (written `python` below) |
| Local (Linux/macOS) | `backend/` with `export PYTHONPATH=src` | `.venv/bin/python` |
| Docker stack | the repository root | `docker compose exec backend python docker/start.py run <tool> ...`: loads the container's keys and database password first |

In Docker, a module (`keys.backup`) is given as is and a script as `src/<name>.py`, for example
`docker compose exec backend python docker/start.py run src/create_user.py --email ...`.

Contents: [1 Docker stack](#1-docker-stack) · [2 Local setup](#2-local-setup) ·
[3 Accounts](#3-accounts) · [4 Database](#4-database) · [5 Keys and encryption](#5-keys-and-encryption) ·
[6 Audit log](#6-audit-log) · [7 Backups](#7-backups) · [8 Rules and scoring](#8-rules-and-scoring) ·
[9 Evidence, data and AI](#9-evidence-data-and-ai) · [10 Tests and security checks](#10-tests-and-security-checks) ·
[11 Web app](#11-web-app) · [12 Container internals](#12-container-internals)

---

## 1. Docker stack

From the repository root.

```bash
docker compose up --build                       # build and start everything; web app on http://localhost:8443
docker compose up -d --build                    # the same, in the background
docker compose ps -a                            # what is running
docker compose logs -f backend                  # follow the API's log (db, frontend, migrate, backup work too)
docker compose stop                             # stop, keep the data
docker compose down                             # stop and remove the containers, keep the data
docker compose down -v                          # stop and DELETE all data, keys and passwords
docker compose up -d --build backend            # rebuild and restart one service after a code change
docker compose exec backend cat /run/claimguard/admin_password    # the first administrator's password
```

Optional parts (profiles):

```bash
docker compose --profile backup up -d           # + an encrypted, checked database backup every day
docker compose --profile backup logs backup     # the backup service's log
docker compose --profile test run --rm tests    # the backend test suite on a throwaway database
CG_DOMAIN=claims.example.org docker compose --profile tls up -d    # + HTTPS proxy (Let's Encrypt) on 80/443
```

Settings for the stack go in a `.env` file next to `docker-compose.yml`: `CG_WEB_PORT`,
`CG_API_PORT`, `CG_ADMIN_EMAIL`, `CG_MASTER_KEY`, `CG_ALERT_WEBHOOK`, `CG_AUDIT_DIGEST_WEBHOOK`,
`CG_CLAMAV_HOST`, `CG_AI_MAX_CALLS_PER_HOUR`, `CG_BACKUP_EVERY_HOURS`, `CG_REQUIRE_ADMIN_TWO_STEP`
and the others listed at the top of `docker-compose.yml`.

## 2. Local setup

From `backend\` (PowerShell). Full walk-through: [RUNNING.md](RUNNING.md).

```powershell
python -m venv .venv                                              # a virtual environment
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt # the app plus test and audit tools
Copy-Item .env.example .env                                       # then fill it in (each line is explained)
python -c "import secrets; print(secrets.token_urlsafe(48))"      # a random key or password
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"   # INVITATION_OUTBOX_KEY
docker compose -f docker-compose.db.yml up -d --wait              # a local PostgreSQL (container claimguard-db)
$env:PYTHONPATH = "src"                                           # once per terminal
python -m db.migrate                                              # create or update the schema (schema owner)
docker exec claimguard-db psql -U cg_owner -d claimguard -c "CREATE ROLE cg_app LOGIN PASSWORD 'APP_PASSWORD'; GRANT cg_app_rw, cg_audit_append TO cg_app;"
python src/create_user.py --email admin@example.org --name "Admin One"   # the first administrator
python src/api.py                                                 # the API on http://127.0.0.1:8000
python src/api.py --host 0.0.0.0 --port 8000                      # on another address or port
```

## 3. Accounts

`create_user.py` asks for the password twice, never echoes it, and audits the action. After
the first administrator, accounts are normally managed in the app (Admin > Users).

```powershell
python src/create_user.py --email admin@example.org --name "Admin One"                          # administrator (the default role)
python src/create_user.py --email reviewer@example.org --name "Reviewer One" --role reviewer   # reviewer
python src/create_user.py --email auditor@example.org --name "Auditor One" --role auditor      # auditor
python src/create_user.py --reset-password --email admin@example.org   # new password; clears a lockout, ends the sessions
```

Docker: `docker compose exec backend python docker/start.py run src/create_user.py --email ...`

| Option | Meaning |
|---|---|
| `--email` | the account's email (required) |
| `--name` | display name (required to create) |
| `--role` | `administrator` (default), `reviewer` or `auditor` |
| `--reset-password` | set a new password for an existing account instead of creating one |

Two-step sign-in, sessions, invitations and a lost phone (an administrator resets it) are in the
app: Profile > Sign-in security, and Admin > Users.

## 4. Database

```powershell
python -m db.migrate                  # apply new migrations (reads MIGRATION_DATABASE_URL, the schema owner)
python -m db.import_sqlite            # dry run: what the old outputs/*.sqlite3 data would import
python -m db.import_sqlite --apply    # import it, once, into an empty PostgreSQL (after db.migrate)
python -m db.import_sqlite --outputs ..\old\outputs --ledger ..\old\outputs\audit_log.jsonl --apply
```

In Docker, migrations run by themselves on every start (the `migrate` service).

## 5. Keys and encryption

**Key backup** (do this before any real data is stored). The passphrase comes from
`CLAIMGUARD_BACKUP_PASSPHRASE` or is asked for (16+ characters).

```powershell
python -m keys.backup export --out key-backup.json              # encrypted backup of the master key(s)
python -m keys.backup drill --in key-backup.json                # prove it opens and decrypts a stored claim
python -m keys.backup drill --in key-backup.json --database-url postgresql://...   # against another database
python -m keys.backup split --in key-backup.json                # 2 shares, both needed
python -m keys.backup split --in key-backup.json --shares 5 --threshold 3          # any 3 of 5 rebuild it
python -m keys.backup combine --share a.json --share b.json --share c.json --out key-backup.json
```

Docker (the container's `/tmp` is in memory, so print the file straight out to this machine):

```bash
docker compose exec -e CLAIMGUARD_BACKUP_PASSPHRASE="a long passphrase" backend sh -c "python docker/start.py run keys.backup export --out /tmp/k.json >/dev/null && cat /tmp/k.json && rm /tmp/k.json" > key-backup.json
```

**Encrypt existing rows, rewrap after a rotation, or go back** (as the app login, `DATABASE_URL`):

```powershell
python -m keys.reencrypt                     # seal plaintext rows; rewrap rows under an older key
python -m keys.reencrypt --batch 100         # smaller batches (default 200); safe to stop and run again
python -m keys.reencrypt --decrypt           # the way back: every sealed row to plaintext
python -m keys.reencrypt --database-url postgresql://cg_app:...@host:5432/claimguard
```

**Rotating the master key** (yearly, or at once on suspicion):
1. `python -m keys.backup export --out old-key-backup.json` (keep it).
2. Set the new key in `CLAIMGUARD_MASTER_KEY`, the old one in `CLAIMGUARD_MASTER_KEY_PREVIOUS`; restart the API.
3. `python -m keys.reencrypt`, then `python -m keys.backup export --out key-backup.json` and `drill` it.
4. `python -m audit.epochs root` and update `CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY` to `new,old@<time>`
   (the pin file in the audit-digests folder updates itself).
5. After 30 days, remove `CLAIMGUARD_MASTER_KEY_PREVIOUS`.

## 6. Audit log

```powershell
python -m audit.epochs root                              # the audit root public key, to pin in CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY
python -m audit.epochs verify                            # check every stamp with public keys only (exit 1 if not valid)
python -m audit.epochs verify --published digest-2026-10-25.jsonl digest-2026-10-26.jsonl   # also against published digests
python -m audit.epochs digest --day 2026-10-25           # one day's stamps as JSON lines, to publish
python -m audit.recover_checkpoint --database --evidence-dir ..\incident-2026-10-25 --confirm-current-chain   # after a checkpoint mismatch was investigated: keep the evidence, re-anchor
python -m audit.recover_checkpoint --ledger outputs\audit_log.jsonl --evidence-dir ..\incident --confirm-current-chain   # for an old JSONL ledger
python -m audit.audit --log outputs\audit.jsonl --verify # legacy JSONL chain: verify
python -m audit.audit --log outputs\audit.jsonl --events new_events.jsonl   # legacy JSONL chain: append events
```

In the app: Audit trail page, and `GET /api/v1/audit/verify` (administrators and auditors).
`recover_checkpoint` refuses to run without `--confirm-current-chain`, and `--evidence-dir` must
be a new, empty folder: the files before recovery are kept there.

## 7. Backups

**Database backups** (encrypted with the backup key from the master key; run as the schema owner):

```powershell
python -m db.backup create --out backups                                   # local pg_dump (needs PostgreSQL client tools)
python -m db.backup create --out backups --container claimguard-db         # pg_dump inside the database container
python -m db.backup create --out backups --keep-days 30 --offsite D:\vault # keep 30 days, copy each new file elsewhere
python -m db.backup create --database-url postgresql://cg_owner:...@host/claimguard --out backups
python -m db.backup check --in backups\claimguard-20261025-020000.dump.cg1           # it decrypts and is a PostgreSQL dump
python -m db.backup decrypt --in backups\claimguard-20261025-020000.dump.cg1 --out restore.dump   # for a restore; delete after
```

**PowerShell scripts** (local `claimguard-db` container, plain dumps in `backend\backups\`):

```powershell
.\scripts\backup.ps1                                    # back up (reads POSTGRES_DB / POSTGRES_USER from .env)
.\scripts\backup.ps1 -Container claimguard-db -Database claimguard -Owner cg_owner
.\scripts\restore_drill.ps1 -BackupPath backups\claimguard-20261025-120000.dump   # restore into a scratch DB, verify the audit chain, drop it
.\scripts\restore_drill.ps1 -BackupPath restore.dump -Container claimguard-db -Owner cg_owner -Port 5432
```

**Scheduled, in Docker:** `docker compose --profile backup up -d` (every `CG_BACKUP_EVERY_HOURS`,
kept `CG_BACKUP_KEEP_DAYS`, into the `db-backups` volume; an alert if it fails). The files:

```bash
docker compose --profile backup exec backup ls -l /backups
docker compose --profile backup cp backup:/backups/claimguard-20261025-075719.dump.cg1 .
```

## 8. Rules and scoring

```powershell
python src/run_baseline.py --input data/validation/claims.jsonl --output outputs/predictions.jsonl   # run the rules on claims
python src/run_baseline.py --input data/development/claims.jsonl --output outputs/predictions.jsonl --limit 50
python src/run_baseline.py --input data/development/claims.jsonl --output outputs/predictions.jsonl --all-rules   # include R016+
python src/evaluate.py --gold data/validation/expected_results.jsonl --pred outputs/predictions.jsonl --claims data/validation/claims.jsonl --output outputs/eval_validation.json
```

AI rule drafting (uses model calls; `OPENAI_API_KEY`, `RULE_DRAFTER_MODEL`, `RULE_ORACLE_MODEL`):

```powershell
python src/run_rule_benchmark.py --set quick                                  # 10 rules, about ten minutes
python src/run_rule_benchmark.py --set reference --out outputs/rule_benchmark.json
python src/run_rule_benchmark.py --set all --workers 2
python src/run_rule_benchmark.py --only R005,INV-03
python src/run_rule_benchmark.py --only R001,R003 --repeat 3 --max-turns 16
python src/score_drafted_rules.py --report outputs/rule_benchmark.json       # score drafted rules with the official scorer
python src/score_drafted_rules.py --report outputs/full_run.json outputs/rerun_of_failures.json --splits validation,stress
python src/score_drafted_rules.py --drafts                                   # score the drafts in the rule database
python src/regenerate_official_rules.py --model nvidia/nemotron-3.5-super-vl-120b-a12b   # redraft R001-R015 (stop the API first)
python src/regenerate_official_rules.py --rules R006,R009 --answers panel    # leave the questions to an admin in the app
python src/regenerate_official_rules.py --rules R001,R002 --confirm          # confirm drafts that clear the gate
python src/check_drafting_log.py outputs/regenerate_X.replies.jsonl --rule R008   # what happened while a rule was drafted
python src/check_drafting_log.py outputs/*.replies.jsonl --patterns          # patterns across many logs
python src/check_drafting_log.py outputs/run.replies.jsonl --full --out report.txt
```

| Tool | Main options |
|---|---|
| `run_rule_benchmark.py` | `--set {reference,invented,all,quick}`, `--only`, `--workers`, `--repeat`, `--out`, `--record`, `--format {spec,sheet}`, `--committee`, `--examples {drafted,catalogue,none}`, `--no-full-language`, `--no-missing-data-questions`, `--mutants`, `--reading {off,advice,block}`, `--no-corrections`, `--max-turns`, `--max-invalid`, `--time-budget` |
| `regenerate_official_rules.py` | `--rules`, `--answers {rulebook,panel}`, `--model`, `--workers`, `--confirm`, `--min-f1`, `--min-agreement`, `--replace`, `--record`, `--format`, `--examples`, `--no-full-language` |
| `score_drafted_rules.py` | `--report ...` or `--drafts`, `--out`, `--splits` |
| `check_drafting_log.py` | `log ...`, `--patterns`, `--rule`, `--full`, `--out` |

## 9. Evidence, data and AI

```powershell
python src/load_demo_documents.py              # load the six demo PDFs into PostgreSQL (through the API, audited)
python src/load_demo_documents.py --generate   # regenerate the PDFs and manifest first (needs reportlab)
python src/load_demo_documents.py --verify     # run all six scenarios in a scratch database
python -m normalisation.csv_to_jsonl --folder path\to\csv-folder --output outputs/claims.jsonl   # CSV tables to claim JSONL
python -m AI_agent.explain_rule_results --input outputs/predictions.jsonl --output outputs/explanations.jsonl   # AI explanations
python -m AI_agent.explain_rule_results --input outputs/predictions.jsonl --output outputs/explanations.jsonl --claim-id CG-0001 --rule-id R007
```

The CSV folder must hold `claims.csv`, `lines.csv`, `coverage.csv`, `authorizations.csv` and
`attachments.csv`.

Live updates from a terminal (WebSocket, or `--sse`; reconnects and resumes by itself):

```powershell
python src/ws_demo.py --email reviewer@example.org --topics queue,claim:CG-1
python src/ws_demo.py --email admin@example.org --topics rules.drafts,audit --resume 4180
python src/ws_demo.py --api https://claims.example.org --email auditor@example.org --topics audit --sse
```

ClamAV for upload scanning (optional), then set `CLAIMGUARD_CLAMAV_HOST=127.0.0.1:3310`:

```bash
docker run -d --name clamav -p 127.0.0.1:3310:3310 clamav/clamav
```

## 10. Tests and security checks

```powershell
docker run -d --name cg-test-db -e POSTGRES_PASSWORD=testpw -e POSTGRES_DB=claimguard_test -p 127.0.0.1:55432:5432 postgres:16   # a throwaway test database
$env:TEST_DATABASE_URL = "postgresql://postgres:testpw@127.0.0.1:55432/claimguard_test"
.\.venv\Scripts\python.exe -m pytest -q                                   # every backend test (about 5 minutes)
.\.venv\Scripts\python.exe -m pytest tests/security -q                    # the security regression tests only
.\.venv\Scripts\python.exe -m pytest tests/security/test_p2_audit_stamps.py -q -k rotation   # one file, matching tests
.\.venv\Scripts\python.exe -m tests.security.bench_audit_growth           # audit write cost at 1k, 10k, 100k events
.\.venv\Scripts\python.exe -m tests.security.bench_audit_growth 1000 50000   # chosen sizes
docker compose --profile test run --rm tests                              # the suite inside Docker (repository root)
```

Never run two test suites at once against the same test database server.

Dependency and secret checks (CI runs them on every push):

```powershell
.\.venv\Scripts\python.exe -m pip_audit -r requirements.lock              # Python packages (Linux-only uvloop: run in the image if it fails)
docker run --rm --user root --entrypoint sh claimguard-backend -c "python -m ensurepip -q && python -m pip install -q pip-audit && pip-audit -l"   # inside the built image (it ships without pip)
npm audit --omit=dev --audit-level=high                                   # from frontend\
docker run --rm -v "${PWD}:/repo" zricethezav/gitleaks:v8.30.1 git --no-banner --redact /repo   # secrets in the git history (repo root)
pip install pre-commit; pre-commit install                                # gitleaks before every commit (repo root)
docker run --rm aquasec/trivy image claimguard-backend                    # known vulnerabilities in an image
```

Checking a published image's signature (images built by CI on `main`):

```bash
cosign verify ghcr.io/OWNER/REPO-backend@sha256:<digest> --certificate-identity-regexp 'https://github.com/OWNER/REPO/.github/workflows/security.yml@refs/heads/main' --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## 11. Web app

From `frontend\`:

```powershell
npm ci                 # install exactly the locked packages
npm run dev            # development server with live reload (API at VITE_API_BASE_URL, default http://127.0.0.1:8000)
npm run build          # production build into dist/ (also type-checks)
npm run preview        # serve the production build locally
npm run format         # format the code (oxfmt)
npx tsc --noEmit -p .  # type check only
```

## 12. Container internals

What the Compose services run; useful for a custom deployment.

```bash
python docker/start.py migrate                    # migrations, the app login's password, the first audit head, the first admin
python docker/start.py serve                      # the API (uvicorn, proxy headers, concurrency limit)
python docker/start.py                            # both, in one container
python docker/start.py backup                     # the scheduled backup loop
python docker/start.py run <module or src/script.py> [args]   # any tool above, with the container's secrets loaded
python docker/make_secrets.py /secrets/owner /secrets/app     # write the random secrets and the database TLS certificate once
```
