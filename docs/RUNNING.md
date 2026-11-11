# Running ClaimGuard on a new PC

## Quick start with Docker (recommended for testers)

Only **Git** and **Docker Desktop** (started) are needed.

```powershell
git clone https://github.com/kmar-ben-ayed/CSTAM_HealthTech.git
```
```powershell
cd CSTAM_HealthTech
```
```powershell
docker compose up --build
```

The first build takes a few minutes. When the log shows `Uvicorn running`, open
http://localhost:8443 and sign in:

- Email: `admin@example.org`
- Password: generated on the first start, never written in the repository. In a second window:

```powershell
docker compose exec backend cat /run/claimguard/admin_password
```

### Optional: turn on the AI features

Without an LLM key everything works, but explanations come from the deterministic fallback and
new rules cannot be drafted on the **Rules** page. To use a real model, put your key in
`backend\.env` (the same file the manual setup below uses; Docker Compose reads it too):

```powershell
notepad backend\.env
```

If Notepad asks to create the file, answer yes. Add these four lines with your own key, save and close:

```
OPENAI_API_KEY=<your key>
OPENAI_BASE_URL=https://integrate.api.nvidia.com/v1
OPENAI_MODEL=nvidia/nemotron-3.5-lightning-30b-a3b
OPENAI_THINKING=off
```

Rule drafting uses its own model, set by two more optional lines. Their defaults are the tested
settings, so with NVIDIA you can leave them out:

```
RULE_DRAFTER_MODEL=nvidia/nemotron-3.5-super-vl-120b-a12b
RULE_FULL_LANGUAGE_FALLBACK=false
```

Any OpenAI-compatible provider works. For OpenAI itself use `OPENAI_BASE_URL=https://api.openai.com/v1`,
a model such as `gpt-4o-mini`, **and** `RULE_DRAFTER_MODEL=gpt-4o-mini`: the default drafter only exists
on NVIDIA. The file is ignored by Git, so the key is never committed. The defaults Compose uses
without it are in `backend\compose.env`; Compose's own database, audit-key and admin settings
always win over anything in `backend\.env`.
Then start (or restart) the app:

```powershell
docker compose up --build
```

To check it worked, open a claim and click a failed finding so its explanation loads, then open
**Audit Trail**: the `AI_EXPLANATION` event names your model (for example
`nvidia/nemotron-3.5-lightning-30b-a3b explanation recorded`) instead of the fallback.

Run the backend test suite (about 5 minutes, expect every test to pass):

```powershell
docker compose --profile test run --rm tests
```

Stop: press `Ctrl+C` in the first window. Start again later with `docker compose up`.
Delete everything (all data) and start fresh:

```powershell
docker compose down -v
```

Every password and key is generated on the first start and kept in Docker volumes (`owner-secrets`,
`app-secrets`); `docker compose down -v` deletes them with the data. A database volume made before
this version used fixed passwords: start fresh with `docker compose down -v`, or see
[DEPLOYMENT_SECURITY.md](DEPLOYMENT_SECURITY.md#4-upgrading-a-database-created-before-this-version).
For a server behind HTTPS, follow that guide. Ports used: 8443 (app) and 8000 (API).
If either is already taken, pick others before starting, for example:

```powershell
$env:CG_WEB_PORT = "18443"; $env:CG_API_PORT = "18000"; docker compose up --build
```

then open http://localhost:18443.

---

## Manual setup (without Docker for the app)

Commands are for **Windows PowerShell**. Run them one at a time (PowerShell 5.1 does not accept `&&`).

## 1. Install once

- Git
- Python 3.12 or newer
- Node.js 20 or newer
- Docker Desktop (started)

Keep the project in a short path, for example `C:\dev`. Very long paths break some Python packages on Windows.

## 2. Get the code

```powershell
cd C:\dev
```
```powershell
git clone https://github.com/kmar-ben-ayed/CSTAM_HealthTech.git
```
```powershell
cd CSTAM_HealthTech\backend
```

## 3. Backend setup

```powershell
python -m venv .venv
```
```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```
`requirements-dev.txt` adds the test and audit tools to the app's own `requirements.txt`. The Docker image installs the exact, hash-checked versions in `requirements.lock` instead.

### 3a. Create `backend\.env`

```powershell
Copy-Item .env.example .env
```

Generate the secrets you need. Run each command and keep its output for the next step:

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(18))"
```

Run it twice: once for the **owner password**, once for the **app password**.

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
```

That's the **checkpoint key**.

```powershell
.\.venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

That's the **invitation key**.

Open the file:

```powershell
notepad .env
```

Set these lines (replace the `<...>` parts; remove the `#` in front of the commented ones):

```
POSTGRES_PASSWORD=<owner password>
MIGRATION_DATABASE_URL=postgresql://cg_owner:<owner password>@127.0.0.1:5432/claimguard
DATABASE_URL=postgresql://cg_app:<app password>@127.0.0.1:5432/claimguard
CLAIMGUARD_AUDIT_CHECKPOINT_KEY=<checkpoint key>
CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE=true
INVITATION_OUTBOX_KEY=<invitation key>
```

Leave `POSTGRES_USER=cg_owner` and `POSTGRES_DB=claimguard` as they are. Save and close Notepad.

### 3b. Start PostgreSQL and create the tables

```powershell
docker compose -f docker-compose.db.yml up -d --wait
```
```powershell
$env:PYTHONPATH = "src"
```
```powershell
.\.venv\Scripts\python.exe -m db.migrate
```

It should print `applied 0001_claimguard_schema.sql` and `up to date`.

### 3c. Create the app login

Replace `APP_PASSWORD` with your **app password** (keep the single quotes):

```powershell
docker exec claimguard-db psql -U cg_owner -d claimguard -c "CREATE ROLE cg_app LOGIN PASSWORD 'APP_PASSWORD'; GRANT cg_app_rw, cg_audit_append TO cg_app;"
```

It should print `CREATE ROLE` and `GRANT ROLE`.

### 3d. Create your administrator account

It asks for a password twice (12+ characters):

```powershell
.\.venv\Scripts\python.exe src\create_user.py --email admin@example.org --name "Admin One"
```

## 4. Start the app

Backend (keep this window open):

```powershell
.\.venv\Scripts\python.exe src\api.py
```

Frontend, in a **second** PowerShell window:

```powershell
cd C:\dev\CSTAM_HealthTech\frontend
```
```powershell
npm ci
```
```powershell
npm run dev
```

Open http://localhost:8443 and sign in with the account from step 3.

After this first successful start, open `backend\.env` again and delete the line
`CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE=true`. It is only for the very first start.

## 5. Things to check

- Ingest Data: upload `backend\data\development\claims.jsonl`; the claims appear under Claims.
- Open a claim and make a review decision.
- Audit Trail shows **Verified**.
- Admin > Users > Invite: creates an invitation (sending the email needs SMTP settings in `.env`, see [POSTGRES_SETUP.md](POSTGRES_SETUP.md)).
- Outage mode: run `docker stop claimguard-db`. Claim pages still open; changes and sign-in say the database is unavailable. Run `docker start claimguard-db` and everything works again without restarting.

## 6. Run the automated tests

Start a throwaway test database (separate from the app's):

```powershell
docker run -d --name cg-test-db -e POSTGRES_PASSWORD=testpw -e POSTGRES_DB=claimguard_test -p 127.0.0.1:55432:5432 postgres:16
```

From `backend\`:

```powershell
$env:TEST_DATABASE_URL = "postgresql://postgres:testpw@127.0.0.1:55432/claimguard_test"
```
```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Expected: every test passes (about 5 minutes).

Frontend check, from `frontend\`:

```powershell
npm run build
```

## If something fails

| Problem | Fix |
|---|---|
| `Le jeton « && » n'est pas un séparateur` / `&& is not a valid statement separator` | Run the commands one by one, as above |
| `container name ... already in use` | `docker rm -f cg-test-db` (or `claimguard-db`), then run the command again |
| Login fails for `cg_owner` / `password authentication failed` | An old database volume has other passwords. **Deletes that database:** `docker compose -f docker-compose.db.yml down -v`, then redo steps 3b to 3d |
| `DLL load failed ... trop long / too long` | Move the project to a shorter path (`C:\dev`) |
| Tests: `connection refused` | The test database was still starting; wait 5 seconds and run again |
| Port 5432 or 8000 already in use | Stop the other PostgreSQL / program using it |

More detail: [POSTGRES_SETUP.md](POSTGRES_SETUP.md).
