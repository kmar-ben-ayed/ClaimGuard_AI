# API Reference (`/api/v1`)

Errors always have the shape `{"error": "...", "code": "..."}`. While PostgreSQL is unreachable, every change (and every read of data that is not cached) answers `503` with code `database_unavailable` and a `Retry-After` header; see [POSTGRES_SETUP.md](POSTGRES_SETUP.md#when-postgresql-is-down).

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness + version |
| POST | `/auth/login` | `{email, password}` -> `{token, expires_at, actor, display_name, role}`; the only `/api` route besides health that needs no token |
| POST | `/auth/logout` | Revoke the caller's session |
| GET | `/auth/me` | `{actor, role}` of the Bearer token |
| POST | `/auth/ws-ticket` | A single-use ticket (30 s) for the live-updates socket: `{ticket, expires_at, url}`. Signed-in accounts only. See [REALTIME.md](REALTIME.md#signing-in) |
| WebSocket | `/ws` | Live updates: first message `{"op": "auth", "ticket"}`, then `subscribe` / `unsubscribe` / `resume` / `ping`. Origin checked against `CLAIMGUARD_CORS_ORIGINS`. See [REALTIME.md](REALTIME.md#protocol) |
| WebSocket | `/ws/validate` | Streaming claim validation for integrations: send `{"op": "validate", "claim"}`, receive one `rule` message per rule, then a `summary`; audited like `POST /claims/evaluate`. Reviewer, administrator; ticket sign-in. See [REALTIME.md](REALTIME.md#streaming-validation-integrations) |
| GET | `/events/stream?topics=&ticket=` | The same events as Server-Sent Events (session or ticket); resumes from `Last-Event-ID` |
| GET | `/users` | All accounts, no password data. **Administrator** |
| POST | `/users` | Create an account `{email, display_name, role, password}` (201). **Administrator** |
| PATCH | `/users/{user_id}` | Change `display_name`, `role` or `active`. **Administrator** |
| POST | `/users/{user_id}/password` | Set a new password `{password}`. **Administrator** |
| GET | `/users/invitations` | Invitations with `status` (`pending`, `accepted`, `revoked`, `expired`) and `email_status`. **Administrator** |
| POST | `/users/invitations` | Invite `{email, display_name, role}` (`reviewer` or `auditor` only); the email is queued (201). **Administrator** |
| POST | `/users/invitations/{invitation_id}/resend` | A new link, valid 24 hours; the old one stops working. **Administrator** |
| POST | `/users/invitations/{invitation_id}/revoke` | The link stops working. **Administrator** |
| POST | `/auth/invitations/accept` | `{token, display_name?, password}` -> `{status, email, role}`; needs no sign-in. Any invalid, used, revoked or expired token gets the same `400 invitation_invalid` |
| GET | `/datasets/{split}?limit=` | Evaluate a built-in split (`development`, `validation`, `stress`), no audit write |
| GET | `/claims?limit=` | Accumulated ingested claims + evaluations |
| GET | `/claims/{claim_id}` | One ingested claim + its findings |
| POST | `/claims/evaluate` | Evaluate one claim `{claim}` (audited) |
| POST | `/claims/evaluate/batch` | Evaluate 1-100 claims `{claims}` |
| POST | `/ingest/jsonl` | `{text}` |
| POST | `/ingest/csv` | `{files: {"claims.csv": "..."}}` |
| POST | `/ingest/fhir` | `{text, sidecar_split?}` |
| POST | `/fhir/validate` | `{bundle}` or `{text}` |
| POST | `/fhir/export` | `{claim}` -> FHIR Bundle |
| POST | `/explanations` | `{claim, rule_id, provider: "mock"|"openai"}` |
| POST | `/ingest/jobs` | `{format, text \| files, sidecar_split?}`: an upload as a background job (202 + `Location`). Reviewer, administrator. See [REALTIME.md](REALTIME.md#jobs) |
| POST | `/explanations/jobs` | `{claim_ids}`: explain every FAIL / UNABLE finding in the background (202 + `Location`). Reviewer, administrator |
| GET | `/jobs/{job_id}` | A job's state and counts; `?result=true` adds a finished upload's result. Its owner, administrators, auditors |
| GET | `/jobs` | Jobs (`active`, `kind`, `mine` filters); reviewers see their own |
| GET | `/claims/{claim_id}/explanations` | Stored explanations with their source (`fallback` or `llm`) |
| GET | `/explanations/summary?claim_ids=` | Stored explanation sources per claim |
| PUT | `/claims/{claim_id}/presence` | I have this claim open (advisory; reviewers, administrators). See [REALTIME.md](REALTIME.md#presence) |
| DELETE | `/claims/{claim_id}/presence` | I closed it |
| GET | `/claims/{claim_id}/presence` | Who has it open: display names and roles |
| POST | `/claims/{claim_id}/documents` | Attach a PDF `{attachment_id, filename, content_base64}` (raw PDF up to 3 MB, 30 pages; 201, idempotent) |
| GET | `/claims/{claim_id}/documents` | Attached documents, metadata only |
| DELETE | `/claims/{claim_id}/documents/{document_id}` | Remove a document (audited) |
| POST | `/claims/evidence` | Supporting passages for a finding `{claim, rule_id}`, see [EVIDENCE_RAG.md](EVIDENCE_RAG.md) |
| POST | `/reviews` | Record human decision (201) |
| GET | `/review-workflows` | Unique claim counts and independent workflow/rule-result categories |
| GET | `/claims/{claim_id}/workflow` | Claim workflow state, request/response records, and review history |
| POST | `/claims/{claim_id}/workflow/decision` | Explicit `approve` or `reject` decision; rejection requires a reason |
| POST | `/claims/{claim_id}/information-requests` | Persist a request and move the claim to `WAITING_FOR_INFORMATION`; no delivery integration is configured |
| POST | `/claims/{claim_id}/overrides` | Persist a justified claim edit, rerun deterministic rules, and return the workflow to `PENDING_REVIEW` |
| POST | `/claims/{claim_id}/revalidate` | Rerun rules on the current claim and return it to pending review |
| POST | `/claims/{claim_id}/physician-responses` | Record an actually received response against the latest request and move the claim to `INFORMATION_RECEIVED`; sender is not externally authenticated |
| GET | `/audit/events?limit=&after=` | Recent audit events (allow-listed fields), newest first; `after` returns only those with a higher index (the live audit tail) |
| GET | `/audit/verify` | `{valid, first_broken_index}` |
| GET | `/config/{file}` | Read a reference file (`rules.json`, `policies.json`, ...) |
| POST | `/config/{file}` | Save a reference file. **Admin token required**; `rules.json` is read-only here (409) |
| GET / POST | `/rules`, `/rules/drafts`, ... | Rule catalogue and rule authoring, see [RULE_ENGINE.md](RULE_ENGINE.md#4-api) |

## Authentication and roles

Every `/api` route except `/health`, `/api/health`, `/api`, `/auth/login` and `/auth/invitations/accept` needs `Authorization: Bearer <token>`. The token is either a session from `/auth/login` or a server-configured token from `CLAIMGUARD_AUTH_TOKENS` (JSON object of token to `{actor, role}`, kept for break-glass access). Roles: `auditor` may only send GET requests; `reviewer` may also ingest, evaluate and record review decisions; `administrator` may also change rules, reference data and accounts.

Accounts are created by an administrator (Admin > Users): by email invitation, where the person sets their own password from a one-time link (stored only as a SHA-256; the raw link waits in the email outbox encrypted with `INVITATION_OUTBOX_KEY` until sent), or directly with a first password. The first one is made with `python src/create_user.py --email admin@example.org --name "Admin One"`. If nobody can sign in to reset a password (for example the only administrator is locked out), run `python src/create_user.py --reset-password --email <email>` on the server: it sets a new password, clears the lockout, ends that account's sessions and writes `user_password_reset` to the audit log. Passwords are at least 12 characters and stored as salted scrypt hashes; sessions last 8 hours and only their SHA-256 is stored. Five wrong passwords from one client address lock the account for that address only, for 15 minutes, so a stranger guessing at someone's email cannot lock them out; 50 failures across all addresses lock it everywhere. Every outcome (unknown email, locked, wrong password) checks one password hash, so response time tells nothing apart. Failed invitation tokens count toward the same per-address limit. Twenty failed sign-ins from one address within 10 minutes block sign-in from that address (429 `too_many_attempts`) until the window passes; the block is written to the audit log once (`login_rate_limited`). A role change, deactivation or new password ends that account's sessions at once. The last active administrator cannot be demoted or disabled. Sign-ins (successful and failed), sign-outs and account changes are written to the audit log under claim id `user:<user_id>`; a failed sign-in for an unknown email records only the SHA-256 of the address, and no password is ever logged.

Endpoints that change rules, reference data, claims or accounts require the administrator role. The acting person recorded in the audit log is always the signed-in account; no header or body field can set it.

All reviewer writes (`/reviews`, claim decisions, information requests, overrides, revalidation, and response intake) require the reviewer or administrator role; the audit identity is the signed-in account. The server supplies timestamps and previous state. The five persisted workflow categories are `PENDING_REVIEW`, `READY_TO_SUBMIT`, `REJECTED`, `WAITING_FOR_INFORMATION`, and `INFORMATION_RECEIVED`, independently of rule evaluation. Information requests use `delivery_status=recorded_not_sent`: they are not sent to a physician. Response intake records text and optional sender reference only after a reviewer reports that a response actually arrived; it does not authenticate the physician. The reviewer must explicitly re-evaluate the claim after receipt. Attachment upload, physician authentication, outbound delivery, and reviewer notifications require external integration.

Review body: `claim_id, rule_id (R + digits), action (confirm_issue | dismiss_with_reason | request_information | mark_corrected_for_recheck), actor, reason, created_at, original_status`.

Common error codes: `invalid_claim` 422, `request_validation_error` 422, `body_too_large` 413, `claims_not_found` 404, `rule_not_found` 404, `rule_not_active` 404, `dataset_not_found` 404, `draft_in_progress` 409, `too_many_drafts` 429, `audit_unavailable` 503, `audit_integrity_error` 503, `invalid_document` 422, `document_too_large` 422, `document_not_found` 404, `evidence_unavailable` 503, `authentication_required` 401, `login_failed` 401, `forbidden` 403, `weak_password` 422, `invalid_email` 422, `email_taken` 409, `last_administrator` 409, `user_not_found` 404, `too_many_attempts` 429.

Legacy routes under `/api/*` (health, datasets, fhir validate/ingest/export) are kept for the first static UI and need the same Bearer token as `/api/v1`.
