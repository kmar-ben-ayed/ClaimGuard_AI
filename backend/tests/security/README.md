# Security regression tests

Each file attacks the real app or database the way the security review of 2026-10-22 did (its
scripts `t1`–`t9`), or proves one control of the security plan. They run on throwaway
PostgreSQL databases, as part of the whole suite and in CI. Every finding the review reported is
now fixed, so every test here passes; a test marked `@open_finding` (none today) describes a
planned fix and fails until it lands (pytest reports it as `xfailed`).

The test apps connect as an ordinary login like production's `cg_app`, so row-level security
applies to everything the suite does, not only to the tests in this folder.

## Running them

From `backend/`, against a throwaway database (its name must end in `_test` or `_ci`):

```bash
TEST_DATABASE_URL=postgresql://postgres:<pw>@127.0.0.1:55432/claimguard_test python -m pytest tests/security
```

The Docker test image holds `backend/` only, so tests that read `docker-compose.yml` or
`frontend/` skip there; they run in a full checkout and in CI.

## What each file proves

| File | Attack or control | Plan item | Before | Now |
|---|---|---|---|---|
| `test_t8_claim_workflow.py` | A second reviewer re-uploads an approved claim with every amount tripled | Finding 1 / P0.1, E1 | Claim went from 420 to 1,260 SAR and stayed approved; the log named nobody | `409 claim_under_review`; replacements audited with the uploader; approvals record what they cover |
| `test_t5_audit_cost.py`, `bench_audit_growth.py` | Rows read and time taken by one audited action as the log grows | Finding 2 / P0.3, G5 | Whole log re-read every time | Only the new tail; full checks in the background and on demand, fail closed |
| `test_t8d_upload_size.py` | 1,001 claims in one upload; reading them back | Finding 3 / P1 | Accepted; one 38 MB response | `413`; pages of at most 500 with a cursor; one row per claim |
| `test_secrets_and_config.py` | Default secrets, weak keys, break-glass tokens, dependency floors, raw HTML, token storage | Findings 4, 6, 7 / P0.2, P0.4, P4.2, E2 | Six defaults in compose, any 32 characters accepted as a key, tokens always on, vulnerable packages, token in Web Storage | None of these; break-glass off by default, expiring and audited |
| `test_t1_t2_database_privileges.py` | The API's own login in direct SQL, each role, payer scoping, the schema owner | Finding 5 / P3.1–P3.3 | Every row visible and writable with no identity; owner was the superuser | No identity, no rows; each role limited; payers can be scoped; owner is an ordinary role |
| `test_t3_t7_api_surface.py` | Every write route as outsider and auditor, CORS, errors, headers, docs, `/explanations`, blocked sign-ins | Findings 7, 8, 9, 13 / P2.4, P4.1, P4.4 | No headers, public docs, forged claim explained under a real id, raw IP in the log | Headers on every answer, docs off, the stored claim explained, keyed hashes only |
| `test_t4_hostile_pdfs.py` | Deflate bomb, deep nesting, looping page tree, fake page count, truncated file, garbage | E7 | Handled in-process | Handled, in a separate process with time, memory and CPU limits and no network |
| `test_p2_passwords.py` | Password hash cost | P2.5 | scrypt N=2^14 | N=2^17; old hashes upgraded at the next sign-in |
| `test_p2_encryption.py` | What a database dump and the read cache reveal; moved ciphertexts; wrong key; key rotation; pepper rotation and lockouts; migrating old rows, interrupted and resumed; refusing plaintext; the encrypted key file; key backup and its k-of-n shares | P2.1, P2.3, G3, G6, E5 | Everything readable | Nothing sensitive readable; old hashes still match after a rotation; backups restore and decrypt a stored claim; 3 of 5 shares rebuild, 2 do not |
| `test_p2_audit_stamps.py` | Edit, cut, reorder, drop stamps, re-sign a past stamp with today's key, swap an epoch key, forge with the root key, a different master key, a stamp stored late, a crashed epoch, epoch keys on disk, two writers and a restart | P2.2, G1, G2, G5 | Only an HMAC head, checkable with the secret key alone | Each attack caught with public keys; the root is pinned; digests are published automatically; no epoch key is ever stored |
| `test_p6_p7_operations.py` | Alerts and what they carry, an infected or unscannable upload, the database's TLS and access rules, connection limits | Phases 6, 7, E7, P3.1 | No alerts; uploads unscanned; database open to any address without TLS | One alert per kind per quiet period, counts only; infected files refused, scanner down refuses uploads; TLS-only access from the backend network |
| `test_p4_web.py` | Session cookie and CSRF, budgets per account and per address, the sign-in throttle, refused-request counts, model endpoint allowlist, drafting pseudonyms, model call counts and cap | P4.2, P4.3, E4, E6 | Token readable by scripts, no budgets, refusals unlogged, any endpoint, model use invisible | HttpOnly cookie + CSRF, 429 with Retry-After, counted refusals, allowlisted HTTPS endpoints, pseudonyms, `ai_model_calls` and an hourly cap |
| `test_e3_sessions_and_two_step.py` | A password alone once two-step is on, wrong and replayed codes, recovery codes, an idle session, signing out everywhere, administrators without two-step | E3 | Password only; sessions lived 8 hours whatever happened | Codes required and never reused; idle sessions end; administrators need two-step for admin actions |
| `test_p5_permissions.py` | The web app's permission map against the API, role by role | Phase 5 | The UI offered admin actions to everyone | The map matches the API (tested) |

Checked by hand on the full Docker stack (2026-10-25), not by these tests: the compose layout
(secrets generated, owner not a superuser, restarts, non-root containers), the encrypted
`pg_dump`, the browser sign-in with the cookie and CSRF, the CSP with self-hosted fonts, the
role-aware pages, encrypted backups restored into a scratch database, and image scans (0 fixable
high or critical issues in either image).

## Before and after: audit write cost

`python -m tests.security.bench_audit_growth 1000 10000 50000 100000`, on the development laptop with PostgreSQL 16 in Docker.

| events in the log | before (2026-10-24) | after P0.3 |
|---:|---:|---:|
| 1,000 | 18 ms | 3 ms |
| 10,000 | 139 ms | 4 ms |
| 50,000 | 750 ms | 4 ms |
| 100,000 | 1,396 ms (0.7 audited actions per second for the whole app) | 3 ms (about 300 per second) |
