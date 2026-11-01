# Privacy and security note

Threat model, access control, encryption, keys and auditability. ClaimGuard handles
**synthetic** claims only and never makes clinical or payment decisions; the controls below are
built as they would be for real health data. Each control has a test in
[`backend/tests/security/`](../backend/tests/security/README.md), which also records the attack
it answers and the numbers before and after.

## What is protected

| Asset | Why it matters |
|---|---|
| Claim packages (patient, coverage, diagnoses, line items) | Personal health information in a real deployment |
| Review decisions and rule results | Drive what is submitted to a payer |
| The audit log | Proof of who did what, when, and on what basis |
| Rules and reference data | Change what every future claim is checked against |
| Accounts, passwords, sessions, keys | Give access to all of the above |

## Who we defend against

| Attacker | Can | Main controls | What is left (honest limit) |
|---|---|---|---|
| Outside attacker on the network | Send requests, guess passwords, run scripts in a page | Sign-in on every route, roles checked on the server, HttpOnly cookie + CSRF token, CSP, rate limits, sign-in throttle, security headers, TLS proxy | A stolen password works for accounts without two-step sign-in (administrators must have it) |
| Someone with a copy of the database or a backup | Read every table | Claims, notes, reasons, messages and evidence are encrypted (AES-256-GCM); emails, addresses and free text are keyed hashes; backups are encrypted with their own key | Lookup ids (`claim_id`, `payer_id`, `provider_id`, `policy_id`) stay readable on purpose |
| Someone with SQL access as the app's login | Run any query the login allows | Row-level security on every app table (no identity, no rows); append-only audit tables; the login cannot alter tables or switch triggers off | A compromised app can claim any role: RLS stops app bugs, not a taken-over app |
| Full takeover of the server | Read memory and the running keys | Epoch keys live in memory only and are dropped hourly, so past audit epochs cannot be re-signed; published daily digests pin history; the owner and superuser passwords are not in the API container | The open epoch and anything in memory; data the app can decrypt |

Reviewers are trusted: four-eyes approval and "undo by the original decider only" are out of scope
by decision. Keys and data are never shredded (see the compliance section for the production path).

## Threats and controls

| Threat | Control |
|---|---|
| Someone without an account reads or changes data | Every `/api` route needs a sign-in; only health checks, sign-in and invitation acceptance are public |
| A user acts beyond their job | Three roles with least privilege (below), checked on the server for every route, again by row-level security in the database, and mirrored in the web app (it hides what a role cannot do) |
| Password guessing | scrypt (N=2^17, about 128 MB per hash; older hashes upgraded at the next sign-in); lockout per account **and** client (5 failures, 15 minutes); 50 failures from anywhere lock the account; 20 failures per address in 10 minutes block it, counted in PostgreSQL so a restart does not reset it |
| Finding out which emails have accounts | One message for every sign-in failure; every outcome costs one password hash |
| Stealing the session from a page script | The session is an HttpOnly, SameSite=Strict cookie (Secure over HTTPS); no token is ever in Web Storage |
| A stolen password | Two-step sign-in (TOTP from any authenticator app; the secret encrypted at rest, codes never accepted twice, one-time recovery codes stored hashed); required for administrators before any admin action (`CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP`, on by default); an administrator can reset it for a lost phone |
| A session left open | Ends after 30 minutes without use (`CLAIMGUARD_SESSION_IDLE_MINUTES`) and after 8 hours in any case; Profile lists one's sessions and signs out everywhere |
| Cross-site request forgery | Writes signed by the cookie must echo a CSRF token derived from the session (HMAC); SameSite=Strict as well |
| Injected scripts and framing | Content-Security-Policy (`script-src 'self'`, `frame-ancestors 'none'`), `nosniff`, `Referrer-Policy: no-referrer`, fonts served from the site itself |
| Stolen database copy reused to sign in | Only hashes of session and invitation tokens are stored |
| Forged identity in the audit log | The acting person always comes from the sign-in; request bodies cannot even name an actor |
| An approved claim changed afterwards | A changed re-upload of a claim past review is refused (`409 claim_under_review`); every replacement is audited with the uploader; an approval records the claim's hash and the rules' version, and the claim page says when either changed |
| Flooding the API or the paid model | Budgets per caller (writes, uploads, explanations, rule drafting), shared by every process; at most 1,000 claims per upload; claim lists come in pages of at most 500 |
| Break-glass tokens as a permanent back door | Off unless `CLAIMGUARD_ALLOW_BREAK_GLASS=true`; each token needs an `expires` date; every use is logged and audited |
| Default or weak secrets | No secret in the repository or `docker-compose.yml`: random ones are generated on first start; a readable phrase is refused as a key |
| Leaking health data to the model provider | Only allowlisted model hosts over HTTPS (`CLAIMGUARD_AI_ALLOWED_HOSTS`); explanations get the finding and its evidence, with people's identifiers pseudonymised; rule drafting sees pseudonyms too; no model is needed at all |
| Hostile PDFs | Parsed in a separate process with time, memory and CPU limits and no network; a crash or hang gives a clean refusal |
| The AI invents advice or contradicts a rule | Output guards; a deterministic explanation replaces any refused output; the AI never changes a status ([AI_GUARDS.md](AI_GUARDS.md)) |
| An explanation recorded under a real claim id for a forged copy | The server explains the stored claim (or the reviewer's edited version), never the copy the client sends |
| Tampering with the audit history | Hash chain, append-only triggers, chain-guard trigger, HMAC-signed head, and Ed25519 epoch stamps checked with public keys only ([AUDIT_LOG.md](AUDIT_LOG.md)) |
| Vulnerable dependencies and images | Hash-checked lock file; `pip-audit`, `npm audit`, `gitleaks` and `trivy` in CI; Dependabot; base images pinned by digest |
| Container escape and lateral movement | No capabilities beyond the few needed, `no-new-privileges`, read-only filesystems, memory and process limits, non-root nginx and API, the database on an internal network |
| Database outage | Reads continue from a local cache (still encrypted); every change answers `503` |
| **Realtime:** a stolen socket ticket | Tickets are random, single use, expire in 30 s, are stored only as SHA-256, and are bound to the account and session that asked; a used, expired or other-session ticket is refused (`4401`). A socket re-checks its session every 25 s and at once on sign-out, deactivation or a role change, and closes |
| **Realtime:** cross-site WebSocket hijacking | A browser always sends `Origin` on a WebSocket upgrade: anything not in `CLAIMGUARD_CORS_ORIGINS` is refused before the handshake completes (`4403`). The socket also needs a ticket, which only a signed-in page can ask for (a CSRF-protected POST), so a cookie alone opens nothing |
| **Realtime:** connection exhaustion | At most 200 sockets per API process and 5 per account (the oldest is closed), a 5 s window to sign in, 4 KB per message, 20 messages per second, 50 topics per socket, a bounded queue per socket (a slow client is told to resync), event retention of 24 h / 100,000 rows; nginx limits connections per address. Background jobs: 2 per account, 10 overall (`429`) |
| **Realtime:** event data leakage | Events carry ids, statuses, counts and hashes only: every event type's schema can hold nothing else (a test checks every field), `publish` refuses what does not fit, and a test runs every producer and scans every stored and sent event for patient and member ids, notes, names, emails, reasons, explanation and rule text, tokens and tickets. Topics mirror the REST read rules (jobs to their owner only, rule drafting to administrators); presence and the audit tail send counts and hashes, never names or actors |

## Access control and least privilege

| Role | Can do |
|---|---|
| Auditor | Read claims, results, rules and the audit trail. Every write is refused (`403`) |
| Reviewer | Everything an auditor can, plus upload and evaluate claims, review decisions and evidence |
| Administrator | Everything a reviewer can, plus rules, reference data, claim deletion and accounts |

- Nobody can sign themselves up. Invitations grant reviewer or auditor only. The last active
  administrator cannot be demoted or disabled. A role change, deactivation or password reset ends
  that person's sessions at once.
- Database: the API logs in as `cg_app` (no superuser, no `BYPASSRLS`, cannot create or alter
  anything). Migrations run as `cg_owner`, which is **not** a superuser either; the PostgreSQL
  superuser only creates the database on the first start. Row-level security (migration 0004)
  applies to every app table, the owner included, and is ready to scope claims by payer.
- The web app's permission map (`frontend/src/api/permissions.ts`) is checked against the API by a test.

## Encryption and keys

Everything is derived from one master secret (`CLAIMGUARD_MASTER_KEY`, or the
passphrase-encrypted `CLAIMGUARD_MASTER_KEY_FILE`) with HKDF-SHA256, one label per job, so no key
does two jobs. The app depends only on the `KeyProvider` protocol (`keys/provider.py`): a Vault,
cloud KMS or HSM provider can replace the local one without changing the rest.

| Key | Algorithm | Purpose | Where it lives | Rotation |
|---|---|---|---|---|
| Record data keys | AES-256-GCM, random 96-bit nonce, aad = record and field | One per stored record: claims, evaluations, workflow notes, evidence text and file names, upload responses | Wrapped (AES-256-GCM, aad = record + KEK id) inside each sealed value | New with every write |
| KEK (`claimguard/kek/v1`) | AES-256-GCM | Wraps the data keys | Derived in memory from the master key | Rotate the master key; `python -m keys.reencrypt` rewraps the data keys only |
| Pepper (`claimguard/pepper/v1`) | HMAC-SHA256 | Emails, reasons, notes, findings; client addresses with a key per day | Derived in memory | With the master key; hashes carry the pepper's id |
| Audit root (`claimguard/audit-root/v1`) | Ed25519 | Certifies each audit epoch key | Derived in memory; its public key pinned in `CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY` | With the master key; pin the new public key |
| Audit epoch keys | Ed25519 | Sign audit stamps for one hour | Generated in memory, dropped at the epoch's end, never stored | Every hour and every restart |
| Backup key (`claimguard/backup/v1`) | AES-256-GCM | Encrypts database backups | Derived in memory | With the master key |
| Audit checkpoint key | HMAC-SHA256 | Signs the chain head on every append | `CLAIMGUARD_AUDIT_CHECKPOINT_KEY`, outside the database | See [AUDIT_LOG.md](AUDIT_LOG.md) |

**Rotation schedule (review G3).** Rotate the master key once a year, and at once when a leak is
suspected or a keeper leaves: set the new key, keep the old one in `CLAIMGUARD_MASTER_KEY_PREVIOUS`,
run `python -m keys.reencrypt` (it rewraps the small data keys only), take a new key backup, then
remove the old key after 30 days. The audit root pin follows by itself: started with both keys,
the app retires the old root (it keeps vouching for earlier epochs only) and pins the new one;
update `CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY` to `new,old@<time>` where it is kept off the server. During that window, keyed hashes made
under the old pepper still match; sign-in lockouts move to the new pepper on their next failure,
and client-address hashes are per day, so all live hashes are on the new pepper within a day.
Hashes in the audit log are never rewritten: keep the old key's backup to check them later.

**Where each encrypted field is read (review G4).** Every read goes through one store method that
looks the row up by its key and decrypts it in memory; no query filters, sorts or searches on
an encrypted column, so encrypting them removed no search from any screen.

| Field (table.column) | Read by | Looked up by | Screens |
|---|---|---|---|
| `claims.claim`, `claims.evaluation`, `claims.fhir_findings` | `services.py` `IngestionStore.latest` / `claim` / `stored_claims` | claim id, upload order (keyset cursor) | Claims list, claim review, explanation, evidence search |
| `ingestion_fingerprints.response`, `ingestion_state.response` | `services.py` `IngestionStore.get_cached` / `save` / `latest` | file fingerprint; the single state row | Upload (repeat upload answered from the stored result) |
| `claim_workflow.record` | `services.py` `ReviewWorkflowStore.get` / `save` | claim id | Claim review (state, notes, history) |
| `evidence_documents.filename`, `evidence_passages.text` | `evidence_rag/store.py` `list_documents` / `passages_for_claim` / `find` | claim id, then matched in memory | Evidence panel; evidence search matches passages after decryption |
| `users.totp_secret`, `users.totp_pending` | `accounts.py` two-step enrolment and sign-in | user id | Sign-in, two-step setup |

Keyed hashes (emails, reasons, notes, client addresses) are compared, never searched by prefix.
A **pepper rotation** (review G3) keeps the old master key in `CLAIMGUARD_MASTER_KEY_PREVIOUS`:
new hashes use the new pepper, a hash written under the old one still matches
(`keys.hashing.keyed_hash_matches`), and a sign-in lockout recorded under the old pepper still
holds and moves to the new hash on the next failure. Audit hashes are never rewritten, so keep the
old key available to verifiers that need to test a value against old events.

Back up the master key before anything is encrypted (`python -m keys.backup export`, then
`drill`), keep the backup apart from database backups, and split it between two keepers
(`split`, Shamir k-of-n: `--shares 5 --threshold 3`). Losing it loses the encrypted data. This is protection **at rest**: the running app
decrypts in memory.

## Auditability

Recorded for every action: rule executions, AI explanations (source, checks and a keyed hash of
the finding), decisions, overrides, information requests, claim replacements, rule changes,
evidence uploads and searches, sign-ins and their failures (counted per window for unknown
emails), refused requests (counted per window), break-glass use and account changes. Free text is
stored as keyed hashes; the audit API returns an allowlisted projection per event type. The
Audit Trail page shows **Verified** only when the chain, its signed head and the epoch stamps
check out. Details: [AUDIT_LOG.md](AUDIT_LOG.md).

## Compliance statement

All data in this project is synthetic. In a real deployment, privacy law (the GDPR, Tunisia's
law on personal data protection) gives people a right to erasure, which an append-only log must
respect. The design allows it without breaking the chain: personal data lives only in the
encrypted records, never in audit events (they hold ids and keyed hashes), so erasing a person
means destroying their records' data keys (crypto-erasure). That step is designed but not built:
keys and data are never shredded today, by decision.

## OWASP mapping

| Standard | Items addressed here |
|---|---|
| OWASP ASVS 4 | V2 authentication (scrypt, lockout, throttling), V3 sessions (HttpOnly cookie, CSRF, revocation), V4 access control (server roles, RLS), V5 validation (strict schemas, size and count limits), V6 cryptography (AES-GCM, HKDF key separation, key backup), V7 logging (audit chain, refusals, access logs without personal data), V8 data protection (encryption at rest), V9 communications (TLS proxy, HSTS), V12 files (isolated PDF parsing), V14 configuration (headers, no default secrets, pinned images) |
| OWASP API Security Top 10 (2023) | API1/API5 object and function authorization (roles, RLS, the claim lookup on the server), API2 authentication, API3 property-level (no client actor), API4 resource consumption (budgets, caps, paging), API8 misconfiguration (headers, docs off), API9 inventory (`/docs` development only), API10 unsafe consumption (model endpoint allowlist) |
| OWASP Top 10 for LLM applications (2025) | LLM01 prompt injection (sanitised documents, guards), LLM02 sensitive information disclosure (pseudonyms, minimisation, allowlist), LLM05 improper output handling (validated JSON, deterministic fallback), LLM06 excessive agency (the AI never changes a decision), LLM10 unbounded consumption (daily budgets) |

## Rules for new features (review E11)

The realtime updates are built to these rules ([REALTIME.md](REALTIME.md)); the active-learning
ideas are not built yet and follow them too:

- Every new table gets row-level security policies and minimal grants for `cg_app_rw` in its own migration, like migration 0004 (the realtime tables: migrations 0010 to 0013).
- No personal data or free text in events or feedback rows: ids, statuses and keyed hashes only, with a test that scans the payloads (`tests/realtime/test_payload_safety.py`, `test_end_to_end.py`).
- WebSocket connections check the `Origin` header and use short-lived single-use tickets; connections, messages and job creation are capped.
- The live audit view shows **Verified** only from the full check (`GET /audit/verify`: the chain, the signed head and the epoch stamps), never from the HMAC head alone; `audit.verified` carries that check's own status.

## Operations (Phases 6 and 7)

- **Database** (P3.1): TLS only, from the internal network only, only the API's and the owner's
  logins (`backend/docker/pg_hba.conf`); connections, disconnections and schema changes logged.
  Sign-in and session checks use narrow identities (`signin`, `session`, migration 0007) and a
  `SECURITY DEFINER` lookup instead of the all-seeing `system` identity (P3.2).
- **Limits** (Phase 6): per-address connection and request limits in nginx, a concurrency cap per
  API process, request budgets per account **and** per address (P4.3).
- **Alerts** (Phase 7): `CLAIMGUARD_ALERT_WEBHOOK` (`api_app/alerts.py`); a scheduled, checked,
  encrypted backup service (`--profile backup`).
- **AI use** (E6): calls counted by feature and model into `ai_model_calls`, and an hourly cap.
- **Uploads** (E7): isolated parsing, optional ClamAV scan that fails closed. Network isolation:
  the PDF parser's process has its sockets disabled before parsing; the database network has no route out; only the API's
  front network reaches the model provider, and only allowlisted HTTPS hosts.
- **Supply chain** (E8): pinned actions and images, scans and SBOMs, and signed images on `main`.

## Known limits

- Tamper-evident, not tamper-proof: someone with superuser access to the database **and** the
  keys could rebuild history; publishing the daily digest is what catches that.
- The newest audit events after the last stamp are covered by the HMAC head only.
- No single sign-on. Two-step sign-in is optional for reviewers and auditors.
- The local Docker setup turns the administrators' two-step requirement off for testers (`CG_REQUIRE_ADMIN_TWO_STEP`); keep it on for a server.
- Row-level security trusts the identity the API sets: it limits app bugs, not a compromised API.
- The AI call cap and the concurrency cap count per API process, not across processes. So do
  the realtime socket caps (per process; the per-account cap of 5 too).
- Live events are a convenience, not a record: one lost in a crash between an audit write and its
  publish is not resent (the page refetches on reconnect), and presence is advisory, never a lock.
- The PDF parser's network block is in Python (sockets disabled in its process), inside the API
  container, which can reach the model provider. A separate parser container on an internal-only
  network (review E7) would also stop native code; it is not built.
- The database certificate is self-signed: it encrypts traffic on the internal network but the
  API does not verify it (`sslmode=require`, not `verify-full`). With a CA-issued certificate,
  use `verify-full`.
- No statement-level audit inside PostgreSQL: the default image has no `pgaudit`, so the database
  logs connections, disconnections and schema changes only; every app action is in the audit chain.
  Adding pgaudit is described in DEPLOYMENT_SECURITY.md.
- Break-glass tokens are administrator-only; branch protection and signed commits are GitHub
  settings, not enforced by this repository.
- Physician messaging is not connected: information requests are recorded, not sent.
