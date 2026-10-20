# Running ClaimGuard on a new PC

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
git clone --branch db_integration_hitl_rag https://github.com/kmar-ben-ayed/CSTAM_HealthTech.git
```
```powershell
cd CSTAM_HealthTech\backend
```

## 3. Backend setup

```powershell
python -m venv .venv
```
```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```
```powershell
$env:PYTHONPATH = "src"
```

Write `backend\.env` with new random passwords and keys:

```powershell
.\.venv\Scripts\python.exe -m db.setup_local --env
```

Start PostgreSQL:

```powershell
docker compose -f docker-compose.db.yml up -d --wait
```

Create the tables, the app login and the audit chain:

```powershell
.\.venv\Scripts\python.exe -m db.setup_local
```

Create your administrator account (it asks for a password, 12+ characters):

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

## 5. Things to check

- Ingest Data: upload `backend\data\development\claims.jsonl`; the claims appear under Claims.
- Open a claim and make a review decision.
- Audit Trail shows **Verified**.
- Admin > Users > Invite: creates an invitation (sending the email needs SMTP settings in `.env`, see `docs\POSTGRES_SETUP.md`).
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

Expected: `517 passed` (about 5 minutes).

Frontend check, from `frontend\`:

```powershell
npm run build
```

## If something fails

| Problem | Fix |
|---|---|
| `Le jeton « && » n'est pas un séparateur` / `&& is not a valid statement separator` | Run the commands one by one, as above |
| `container name ... already in use` | `docker rm -f cg-test-db` (or `claimguard-db`), then run the command again |
| Login fails for `cg_owner` / `password authentication failed` | An old database volume has other passwords. **Deletes that database:** `docker compose -f docker-compose.db.yml down -v`, then step 3 from "Start PostgreSQL" |
| `DLL load failed ... trop long / too long` | Move the project to a shorter path (`C:\dev`) |
| Tests: `connection refused` | The test database was still starting; wait 5 seconds and run again |
| Port 5432 or 8000 already in use | Stop the other PostgreSQL / program using it |

More detail: `docs\POSTGRES_SETUP.md`.
