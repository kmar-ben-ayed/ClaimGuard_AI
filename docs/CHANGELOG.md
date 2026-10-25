# ClaimGuard change log

## 2026-10-25 · branch `realtime`: streaming validation for integrations

- **`WebSocket /api/v1/ws/validate`** (optional, e.g. for Velodoc): send a normalised claim,
  receive each rule's result as it completes, then a summary. The unchanged `validate_claim` and
  engine (one active rule at a time), audited like `POST /claims/evaluate` with each result audited
  before it is sent; reviewers and administrators, ticket sign-in, Origin check; per-connection
  rate limit and maximum message size
  ([REALTIME.md](REALTIME.md#streaming-validation-integrations)).

## 2026-10-25 · branch `realtime`: final pass

- **Headless check:** `python src/realtime_demo_check.py` (from `backend/`) signs in a reviewer, a
  second reviewer, an auditor and an administrator, runs an upload job, checks the queue updates,
  the audit tail and a rule draft's stream (scripted model), and prints PASS / FAIL per step
  (`tests/realtime/test_end_to_end.py`).
- **Payload scan across every producer:** jobs, explanations, workflow, presence, rule drafting,
  the audit tail and sign-outs, scanned for patient and member ids, notes, names, emails, reasons,
  explanation and rule text, tokens and tickets.
- **Docs:** README bonus section "Real-time async streaming" with its diagram; the full message
  catalogue (topic, type, fields, who may subscribe) in REALTIME.md; the socket and stream
  endpoints in API_REFERENCE.md; ARCHITECTURE.md, DATA_FLOW.md; realtime threats in SECURITY_NOTE.md.
- The WebSocket's Origin check (against `CLAIMGUARD_CORS_ORIGINS`) was already in place since the
  hub; it is now in the threat model.
- **Test database:** `docker compose --profile test run --rm tests` filled the in-memory test
  database (DiskFull, 45 failures); its write-ahead log is now capped (`max_wal_size=256MB`).

## 2026-10-25 · branch `realtime`: live review, presence and the audit tail

The review queue, a claim's workflow and the audit log update live ([REALTIME.md](REALTIME.md#queue-and-workflow)).

- **Queue and workflow events:** `claim.ingested`, `claim.evaluated`, `workflow.changed` (claim id,
  state, review priority and counts only), published in the transaction that stores the change.
  The Review queue updates in place, keeping its priority order; Claim review follows changes made
  elsewhere.
- **Presence (advisory):** `PUT/DELETE/GET /api/v1/claims/{id}/presence` (migration 0013); "<name> is
  reviewing this claim" for others. It blocks nothing and allows nothing: `409 invalid_transition`
  and the workflow lock decide as before. Expires on leaving, inactivity (60 s) or disconnect.
  `presence.changed` carries a count, never a name.
- **Audit tail:** `audit.appended` / `audit.batch_appended` (index, type, entry hash), fetched with
  `GET /api/v1/audit/events?after=` through the same projection; `audit.verified` updates the
  Audit Trail's verification state, never Verified without the trusted checkpoint.
- **Header:** Live / Reconnecting / Paused (database outage).
- Auditors may follow `queue`, `claim:<id>` and `audit`.

## 2026-10-25 · branch `realtime`: background jobs

Uploads and explanations run in the background with live progress ([REALTIME.md](REALTIME.md#jobs)).

- **`POST /api/v1/ingest/jobs`** (same content as the synchronous uploads, which stay as they were)
  and **`POST /api/v1/explanations/jobs`**: 202 with `Location`; `GET /api/v1/jobs/{id}` for state and
  counts. Jobs live in PostgreSQL (migration 0012): they survive a reload, run after a restart if
  queued, and are marked `failed: interrupted` if their process stopped mid-run.
- **Live events:** `job.state`, `job.progress` per record (claim id and status counts), and
  `explanation.stage` per finding: `fallback` first, then `llm` once a model explanation passed the
  guards. Never explanation text.
- **Idempotent** like the ingestion cache; audited at creation and end as the signed-in creator;
  reviewers and administrators create, auditors read; 429 `too_many_jobs` past the per-account and
  overall caps; a 20 s model timeout for job explanations.
- **Pages:** Ingest shows live progress (bar, accepted / rejected, rejected reasons) and reattaches
  after a reload; Claim review and the queue show each explanation's source (AI-validated or
  Fallback); the queue can explain all open findings.

## 2026-10-25 · branch `realtime`: live rule drafting

The Rules page follows a draft live instead of polling every 2 seconds ([REALTIME.md](REALTIME.md#rule-drafting)).

- **Events on `rules.drafts`** (administrators only): every draft state change, each drafter
  turn (action and counts), each code check (name and pass/fail), and a question or a choice
  waiting for the admin (ids only). Never rule text, claims, questions, answers or corrections.
- **`useRealtime`**: one WebSocket per tab with tickets, resume, backoff and a status. The draft
  view shows a live activity timeline and its status; a notice says when a draft waits for you;
  polling runs only while the socket is down, through one loader, so nothing renders twice.
- **The web app's CSP** allows the API's WebSocket origin (`CG_PUBLIC_WS_URL` behind HTTPS).
- **Fix:** publishing under any identity other than the hub's failed, because `INSERT ...
  RETURNING` needs to read the row back (migration 0011 lets producers read the sequence instead).

## 2026-10-25 · branch `realtime`: live updates, the hub

The foundation for pushing updates instead of polling ([REALTIME.md](REALTIME.md)). Nothing in
the web app uses it yet; later phases add the producers and the client. `src/ws_demo.py` watches
the events from a terminal.

- **One WebSocket per tab** (`/api/v1/ws`) with topic subscriptions, and an **SSE fallback**
  (`/api/v1/events/stream`, session or ticket) that resumes from `Last-Event-ID`; a `system`
  topic with a heartbeat and the database state.
- **Sign-in by single-use 30-second tickets** (`POST /api/v1/auth/ws-ticket`), bound to the
  account and session, stored as hashes; the Origin is checked; a socket closes when its session
  ends or its role changes. Topics follow the REST read rules per role.
- **Fan-out through PostgreSQL LISTEN/NOTIFY** (no broker): events commit with their change
  (outbox, migration 0010), are replayed to reconnecting clients, and kept 24 hours.
- **Events carry ids, statuses, counts and hashes only**, enforced by per-type schemas and tested
  by a scan of real traffic.
- **Limits:** sockets per process and per account, a bounded queue per socket (resync when a
  reader falls behind), message size and rate; uvicorn's concurrency limit now counts sockets
  separately from HTTP requests. Outages are announced and caught up after.

## 2026-10-25 · branch `security-hardening`: the security plan

Every finding of the 2026-10-22 security review is fixed or, where the plan says so, documented
with its limit. Proof per item: `backend/tests/security/` (the attack, the result before, the
test that holds now). Design and limits: [SECURITY_NOTE.md](SECURITY_NOTE.md),
[AUDIT_LOG.md](AUDIT_LOG.md), [DEPLOYMENT_SECURITY.md](DEPLOYMENT_SECURITY.md).

- **Approved claims cannot change silently.** A changed re-upload of a claim past review is refused (409); replacements are audited with the uploader; an approval records the claim hash and rules version.
- **Audit writes no longer slow down with the log**: 1.4 s at 100,000 events before, 3 to 4 ms now. Full checks run in the background, on a schedule and on demand, and fail closed.
- **Signed epoch stamps** (Ed25519, keys in memory only, rotated hourly) let anyone check the audit history with public keys; a daily digest can be published.
- **Encryption at rest** (AES-256-GCM, a data key per record) for claims, evaluations, workflow notes and evidence; keyed hashes for emails, addresses and free text; no raw client address is stored. Key backup, two-person split, restore drill, and a batch tool to encrypt existing rows.
- **One row per claim** (`app.claims`), at most 1,000 claims per upload, paged claim lists.
- **Database**: the schema owner is not a superuser; row-level security on every app table, ready for payer scoping; the API connects with an identity on every connection.
- **Web**: HttpOnly session cookie with CSRF token, no token in Web Storage, CSP and security headers, self-hosted fonts, request budgets per caller, refused requests counted in the audit log, API docs only in development, explanations use the stored claim.
- **Secrets**: none in the repository or compose file; random ones generated on first start; weak keys refused; break-glass tokens off by default and expiring.
- **Dependencies and images**: `cryptography` 50, `certifi` 2026.10, `pypdf` 6.21.2, a hash-checked lock file, pinned base images, nginx 1.30 unprivileged; `pip-audit`, `npm audit`, `gitleaks`, `trivy` and SBOMs in CI; Dependabot; a pre-commit secret scan.
- **Containers**: no unneeded capabilities, no privilege gain, read-only filesystems, limits, an internal database network, migrations in their own one-shot service, an optional HTTPS proxy.
- **Role-aware web app**: pages and actions a role cannot use are hidden or explained; a test keeps the app's permission map equal to the API's.
- **Two-step sign-in** (TOTP, recovery codes) for every account, required for administrators; a 30-minute idle timeout; Profile lists one's sessions and signs out everywhere.
- **Second pass (same day), the review's remaining items**: the audit root pinned on first start and daily digests written and sent off the server automatically; clock-skew and crashed-epoch records; an approval refused as stale when the claim or rules changed since (`approval_stale`) and a submission check; sign-in and session checks under narrow database identities with a `SECURITY DEFINER` lookup; budgets per address as well as per account; break-glass tokens administrator-only; pepper rotation that keeps old hashes and lockouts valid; an inventory of encrypted-field reads; AI call counts and an hourly cap; an encrypted key-file backend behind a `KeyProvider` protocol; Shamir k-of-n key shares; `CLAIMGUARD_REQUIRE_SEALED`; database TLS, `pg_hba.conf` and connection/DDL logging; connection limits in nginx and Uvicorn; alert webhook; a scheduled backup service; optional ClamAV scan; signed images in CI; the claims list loads page by page. A latent bug fixed on the way: with a master key, a wrong password failed with a database constraint error instead of counting (migration 0008). Found on the Docker stack, where the schema owner is not a superuser: migration 0007 needed a brief CREATE grant to hand over its function, and backups failed on a sign-in policy (migration 0009); tools inside the container now run through `python docker/start.py run <tool>`, which loads the container's keys and database password. A third check against both plan files added: master-key rotation that keeps old audit epochs verifiable (the pin lists retired roots, which vouch only for earlier epochs; only a holder of the old key can add a new root); the CSRF token kept in memory, never in Web Storage; no swap for the API container (epoch keys stay in memory); the base image's pip upgraded (pip-audit clean); a written rotation schedule.
- **Also**: scrypt cost raised (old hashes upgraded at sign-in), isolated PDF parsing, model endpoint allowlist, pseudonyms in rule drafting, structured access logs with request IDs, encrypted backups with retention and an off-site copy.

## 2026-10-20 · PostgreSQL storage

2026-10-20 · branch `db_integration_hitl_rag` (from `HITL_evidence_rag`, with the database work from `feat/db`)

### Summary

PostgreSQL is now the system of record and is required. The seven SQLite stores and the JSONL audit log moved into it, a local read-only cache keeps claims and evidence readable during an outage, administrators can invite people by email, and two sign-in weaknesses are fixed. `feat/db`'s old rule generator and its JWT sign-in were left out: this branch keeps HITL's rule engine and accounts. Setup: [POSTGRES_SETUP.md](POSTGRES_SETUP.md).

### What moved where

| Before | Now |
| --- | --- |
| `outputs/users.sqlite3` | `app.users`, `app.sessions`, `app.login_failures` |
| `outputs/ingestion.sqlite3` | `app.ingestion_state`, `app.ingestion_fingerprints` |
| `outputs/review_workflow.sqlite3` | `app.claim_workflow` |
| `outputs/rules.sqlite3` | `app.rule_spec_revisions`, `app.active_rule_specs`, `app.rule_drafts` |
| `outputs/evidence.sqlite3` | `app.evidence_documents`, `app.evidence_passages` |
| `outputs/audit_log.jsonl` and its checkpoint file | `audit.events`, `audit.anchors` |

Existing data is moved once with `python -m db.import_sqlite --apply` (verifies the audit chain first, never merges).

### Outage behaviour

Reads of claims, results, runs, workflow records and evidence lists come from `outputs/read_cache.sqlite3` while PostgreSQL is down; every change answers `503 database_unavailable`. Nobody can sign in; a session confirmed in the last 5 minutes keeps read access, from memory only. Users, sessions, rules and the audit log are never cached. The API also starts read-only during an outage.

### Safety properties

- The API logs in as `cg_app`, which cannot alter tables; migrations use a separate owner login.
- Audit and rule-revision tables refuse `UPDATE`, `DELETE` and `TRUNCATE` for every role; a trigger refuses any audit event that does not extend the chain; events and the signed head that covers them commit together.
- Read-modify-write updates (uploads, workflow decisions, rule activations, account role changes) are serialized across API processes with PostgreSQL advisory locks, not only within one process.

### Sign-in

- **Lockout abuse fixed.** Five wrong passwords lock the account only for the address that sent them; 50 failures across all addresses lock it everywhere.
- **Timing leak fixed.** A locked account now checks a password hash like every other outcome, so response time no longer tells it apart.
- **Email invitations.** Admin > Users > Invite sends a one-time 24-hour link; the invitee sets their own password on `/accept-invitation`. Reviewer or auditor only. The token is stored as a SHA-256, and kept encrypted in the outbox only until sent.

### Tools

`create_user.py`, `load_demo_documents.py`, `score_drafted_rules.py` and `regenerate_official_rules.py` work on PostgreSQL. New: `db.migrate`, `db.import_sqlite`, `audit.recover_checkpoint --database`, `scripts/backup.ps1`, `scripts/restore_drill.ps1`.

### Tests

The full suite runs against PostgreSQL (CI: `.github/workflows/postgres.yml`). Each app built in a test gets its own database cloned from a migrated template. New suites cover the schema, outage handling, the cache, session grace, invitations, sign-in hardening, the PostgreSQL audit chain, cross-process concurrency and the import.

---

# ClaimGuard security and accounts: change log

2026-10-20 · Marwen Agrebi

### Summary

This round makes ClaimGuard sign-in based end to end: every API call needs a sign-in, the audit log always names the signed-in person, and auditors can only read. It also fixes two merge bugs that stopped the API starting, adds admin-managed accounts, closes audit gaps and tightens the AI output guards.

It was committed to the `HITL_evidence_rag` branch on 2026-10-20, on top of the branch as it stood on GitHub (14 commits ahead of `main`). The backend suite runs 454 tests; the only failure comes from a local test rule (R016) that is not part of this push.

### Merge bug fixes

The merge `f52ad30` joined two security branches and left two bugs behind.

| Bug | Effect | Fix |
| --- | --- | --- |
| `routes.py` used `require_audit_reader` without importing it | The API did not start at all | Added the import |
| `deterministic_fallback(finding)` used `rule`, which it never received | Any refused AI explanation (clinical advice, invented value, bad JSON) crashed with a 500 instead of falling back | It now takes `rule`, and the explanation agent passes it |

### Access control and least privilege

Every `/api` route now needs a sign-in token, and each role can do only its own job.

| Role | Can do |
| --- | --- |
| Auditor | Read claims, results, rules and the audit trail; sign out. Every other write is refused (403) |
| Reviewer | Everything an auditor can, plus ingest and evaluate claims, review decisions, evidence uploads |
| Administrator | Everything a reviewer can, plus rules, reference data, claim deletion and accounts |

- **Legacy routes closed.** The unversioned `/api/fhir/ingest`, `/api/fhir/validate`, `/api/fhir/export` and `/api/datasets` used to accept writes with no sign-in. They now need one like `/api/v1`. Only health checks, `/api` and the sign-in route stay public.
- **Auditor is read-only.** The auth middleware refuses any non-GET request from an auditor, except sign-out.
- **Audit trail readable with a sign-in.** Before, it only accepted the old reviewer/admin header tokens, so the Audit Trail page and the auditor role could not read it.
- **Browser login fixed.** The auth check ran before CORS, so preflights and 401/403 replies reached the browser without CORS headers and login failed cross-origin. CORS now wraps the auth check.
- **Checked route by route.** A script called all 60+ routes as anonymous, auditor, reviewer and administrator: every protected route refuses anonymous callers, every write refuses auditors, every admin route refuses reviewers.

### Accounts and sign-in

People now sign in with an email and password that an administrator sets; there is no self sign-up.

- **Storage** (`api_app/accounts.py`): users and sessions in `outputs/users.sqlite3`. Passwords are salted scrypt hashes (standard library, no new dependency). A session is a random token given to the browser once; the server keeps only its SHA-256.
- **Rules:** passwords are 12 to 256 characters. Sessions last 8 hours. Five wrong passwords lock the account for 15 minutes. Twenty failed sign-ins from one address in 10 minutes block that address (429). A wrong password, an unknown email, a locked and a disabled account all get the same message.
- **Routes** (`api_app/user_routes.py`): `POST /auth/login`, `POST /auth/logout`, and admin-only `GET/POST /users`, `PATCH /users/{id}`, `POST /users/{id}/password`. `GET /auth/me` now also returns the account's name, email, role, creation date and session expiry.
- **Safety rails:** changing a role, disabling an account or setting a new password ends that person's sessions at once. The last active administrator cannot be demoted or disabled.
- **Admin > Users tab** (`components/UserManager.tsx`): list, add, edit role or name, disable, set a password. It opens with nothing selected, marks your own account "(you)", and asks for confirmation before any change that signs someone out, with a stronger warning on your own account.
- **Command line** (`src/create_user.py`): creates the first administrator, and `--reset-password --email ...` recovers a locked-out account (clears the lock, ends sessions). Both are audited.
- **Break-glass tokens:** `CLAIMGUARD_AUTH_TOKENS` still maps long tokens to a name and role, for emergencies. They can be pasted into the password field but are never remembered by the browser.

### Login, profile and preferences pages

- **Sign-in page** (`pages/Login.tsx`): the field is now a real password, with an eye icon to show or hide it. "Continue with SSO" and its divider are removed. The fake "send reset link" screen now says passwords are reset by an administrator.
- **Remember me** did nothing before. Ticked, it now keeps an account session in the browser's local storage so you stay signed in after closing it. Signing out forgets it, and an expired session sends you back to the sign-in page.
- **Profile and preferences** (`App.tsx`): the hard-coded name, email, organization and department are gone. The page loads your real account from `/auth/me` (name, email, role, member since, sign-in method, session end) and sits centered like the other pages. The theme section is unchanged.

### Auditability

Every change that matters now reaches the audit log, under the name of whoever is signed in.

| Event | Recorded when | What it stores |
| --- | --- | --- |
| `login_succeeded`, `login_failed`, `logout` | Every sign-in attempt and sign-out | Account id and reason; for an unknown email only its SHA-256 |
| `login_rate_limited` | Once, when an address is blocked | The address, limit and window |
| `user_created`, `user_updated`, `user_password_reset` | Account changes, from the app or `create_user.py` | Email, role, what changed; never a password |
| `claim_deleted` | An administrator deletes a claim | Claim id and actor |
| `reference_data_saved` | A save of `policies`, `services`, `providers` or `diagnoses` | Entry counts, codes added, removed and changed, hash of the new file |

- **Recorded before applied.** Claim deletes and reference-data saves are written to the log first. If the log cannot record them, the change is refused (503).
- **Checkpoint set up locally.** The real app requires `CLAIMGUARD_AUDIT_CHECKPOINT_KEY`. A key was added to `backend/.env` and the existing 850-event log was anchored, with an evidence copy kept in `outputs/audit_recovery_20261019/`.
- **Docs:** `AUDIT_LOG.md` now gives the working recovery command (`python -m audit.recover_checkpoint` from `backend/src`).

### Data checks and AI guards

- **Wider clinical-advice filter** (`AI_agent/llm_adapter.py`). It already blocked drug and dose instructions. It now also blocks treatment suggestions with no drug named ("consider switching the patient to insulin"), diagnosis claims ("likely has pneumonia", "was diagnosed with") and care needs ("needs a chest X-ray", "requires an MRI scan"). Administrative wording such as "the surgery line requires authorization" and every rule's corrective action still pass.
- **Reference files validated** (`api_app/routes.py`). Saving an empty `policies`, `services`, `providers` or `diagnoses` file is refused (422); before, it was accepted and would have failed every claim. Wrong-typed fields and invalid JSON now get a 422 with a message instead of a 500.
- **AI guards documented.** The stale `AI_agent/prompt_injection_safety.txt`, an old copy of Python code, is deleted. `docs/AI_GUARDS.md` lists each real guard, where it is in the code and which tests cover it.
- **Dependencies pinned:** `python-dotenv>=1.0,<2` and `openai>=3.19,<4`.

### Removed: legacy header tokens

The server now trusts only the sign-in token for identity; nothing the client sends can name the actor.

- **Removed from the backend:** the `X-Admin-Token`, `X-Reviewer-Token` and `X-Actor` headers, the `CLAIMGUARD_ADMIN_TOKEN` and `CLAIMGUARD_REVIEWER_TOKENS` settings, and the "Local Reviewer" shortcut that let reviews through without a token in development. `api_app/security.py` is now about 90 lines.
- **Removed from the frontend:** the "Admin token" bar on the Admin page (typing in it replaced the real sign-in on admin requests), `api/admin.ts` and every leftover header.
- **Test-only no-login mode is now explicit.** It used to switch on silently whenever the app was built with its own audit log path; now a test must ask for it, and it still needs a sign-in for anything that records who acted.
- **Demo loader fixed.** `load_demo_documents.py` had been refused since every route required a sign-in. It now signs in with a one-off token; `--verify` passes all 6 scenarios.
- **Tests migrated** to sign-in tokens across 10 test files; tests that checked a client-supplied actor now check that it is ignored.
- **Docs updated:** README, `.env.example`, `API_REFERENCE.md`, `AUDIT_LOG.md`, `DATA_FLOW.md`, `RULE_ENGINE.md`, `RULE_PIPELINE.md`.

### Setup for teammates after pulling

The backend will not start until steps 1 and 2 are done; nobody can sign in until step 3.

1. Add a checkpoint key to your own `backend/.env` (never commit it):
   - generate one with `python -c "import secrets; print(secrets.token_urlsafe(48))"`
   - add the line `CLAIMGUARD_AUDIT_CHECKPOINT_KEY=<the value>`
2. If you already have an audit log in `backend/outputs/`, anchor it once, from `backend/src`, with the key set in your shell: `python -m audit.recover_checkpoint --ledger ../outputs/audit_log.jsonl --evidence-dir ../outputs/audit_recovery_<date> --confirm-current-chain`. A brand-new empty log instead uses `CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE=true` once.
3. Create your first administrator: `python src/create_user.py --email you@example.org --name "Your Name"`. Add everyone else from Admin > Users.
4. Delete `CLAIMGUARD_ADMIN_TOKEN` and `CLAIMGUARD_REVIEWER_TOKENS` from your `.env`; nothing reads them now.
5. Reinstall dependencies (`pip install -r requirements.txt`) and restart the backend.

### Files changed

47 files: 7 new, 2 deleted, 38 modified, plus this change log (`docs/CHANGELOG.md`).

| Area | New | Modified | Deleted |
| --- | --- | --- | --- |
| Backend code | `api_app/accounts.py`, `api_app/user_routes.py`, `create_user.py` | `api_app/main.py`, `routes.py`, `security.py`, `services.py`, `schemas.py`, `AI_agent/llm_adapter.py`, `load_demo_documents.py`, `requirements.txt` | `AI_agent/prompt_injection_safety.txt` |
| Backend tests | `test_user_accounts.py` | `__init__.py`, `test_api.py`, `test_audit_hardening.py`, `test_authentication_roles.py`, `test_confidence.py`, `test_evidence_genericity.py`, `test_evidence_rag.py`, `test_evidence_retrieval.py`, `test_explanation_validation.py`, `test_fhir.py`, `test_ingest_and_workflow_fixes.py`, `test_review_workflow.py`, `test_rule_authoring.py`, `test_storage_and_deletion.py` | |
| Frontend | `api/users.ts`, `components/UserManager.tsx` | `App.tsx`, `api/client.ts`, `api/audit.ts`, `api/claims.ts`, `api/rules.ts`, `api/workflow.ts`, `pages/AdminPanel.tsx`, `pages/Login.tsx`, `styles/admin.css` | `api/admin.ts` |
| Docs and config | `docs/AI_GUARDS.md` | `README.md`, `backend/.env.example`, `docs/API_REFERENCE.md`, `AUDIT_LOG.md`, `DATA_FLOW.md`, `RULE_ENGINE.md`, `RULE_PIPELINE.md` | |

`backend/.env` and `backend/outputs/` (databases, audit log, checkpoint) are ignored by git and never pushed.

### Testing and checks

| Check | Result |
| --- | --- |
| Backend suite (`python -m unittest discover -s tests -t .`) | 454 tests, 1 failure: the local R016 rule, not in this push |
| New tests added | 32 (422 before, 454 now): accounts and sessions, roles, sign-in limit, audit of deletes and saves, reference-file checks, clinical filter, removed headers |
| Route matrix (every route x anonymous / auditor / reviewer / admin) | Only health, `/api`, `/` and sign-in answer anonymous callers; roles enforced everywhere |
| Frontend type-check and build | Pass |
| Browser, against a throwaway backend | Sign-in, Remember me, password toggle, profile page, Users tab, confirmations, reference-data save and Audit Trail all work |
| Demo loader `--verify` | 6 of 6 scenarios pass, audit ledger verified |
| Real audit log | Verifies after anchoring |

Browser checks ran against throwaway copies on ports 8001 and 8444, so the real `outputs/` data was not touched.

### Known limitations and what is left out

Left out of this push on purpose:

- the R016 "New Rule" test entry in `backend/rules/rules.json`, which is why one test fails;
- the deletion of the three `design-preview/*.html` files.

Still open, to state in the Privacy and Security Note:

- Refused requests (401/403) are not logged; only failed sign-ins are.
- The sign-in limit is in memory, so a restart clears it; behind a reverse proxy, uvicorn must be told to trust forwarded addresses.
- Plain HTTP and no security headers (`Content-Security-Policy` and others). Needed before any use outside localhost, more so because Remember me keeps a token in local storage.
- SQLite files are not encrypted, and file permissions are not enforced on Windows.
- The checkpoint key sits on the same machine as the audit log, so someone with full access to that machine could rewrite both.
- The clinical-advice filter is a pattern list, not a guarantee; the deterministic fallback is the safety net.
- Explanations call the model even for passing findings, and rule drafting sends example claims to the model. Fine with this synthetic data, not with real patient data.
- No self-service password change or email reset.
