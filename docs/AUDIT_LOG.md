# Audit ledger security

The application records audit events in PostgreSQL, in the append-only table `audit.events`. Each event keeps the existing format and canonicalization: SHA-256 of compact, sorted-key JSON containing `index`, `timestamp`, `event_type`, `claim_id`, `actor`, `payload`, and `prev_hash`. The genesis link is 64 zeroes. `payload_canonical` stores the exact JSON that was hashed; the `payload` jsonb column is a queryable copy only (jsonb may reorder keys and renormalise numbers, so it is never used to verify). Do not change these fields or JSON encoding without a versioned migration.

The JSONL ledger (`audit.store.AuditStore`) is still available to tools: `python -m audit.audit` verifies an exported or legacy JSONL file, and `python -m db.import_sqlite` moves a legacy `audit_log.jsonl` into PostgreSQL (verifying it first).

## Threat model and limits

The ledger supports traceability of claim evaluations, reviewer decisions, rule changes, evidence operations, account changes and AI explanation activity. AI events record whether an explanation was produced, its source/quality assessment, and a finding hash; they do not store explanation text. Event payloads are minimized and API responses use event-specific allowlists. Free-text AI explanations, rule rejection text, clinical records, reviewer reasons, physician messages, and tokens are not returned in the audit list. Hashes of low-entropy text are not encryption and may be guessable.

The chain detects changed event data, broken links, malformed entries, reordered or missing interior records, and bad hashes. An unkeyed chain alone does not prevent an attacker who can write the table from rebuilding hashes. It cannot detect a deleted suffix or a full reconstruction if no independent head is available. A valid hash is not proof of actor identity.

The database adds three guards of its own:

- **Append-only.** Triggers refuse `UPDATE`, `DELETE` and `TRUNCATE` on `audit.events` and `audit.anchors` for every role, the schema owner included. Only a superuser who disables triggers can rewrite history, and the hash chain and signed head then show it.
- **One chain.** A trigger refuses any event that does not extend the chain (wrong index or wrong `prev_hash`), under the same advisory lock the application takes, so concurrent writers cannot fork it.
- **Least privilege.** The API logs in as `cg_app`, which can insert and read audit rows but never alter tables. Migrations run as the separate owner login.

`AuditLogger` rereads and checks the complete chain inside one locked transaction before each append. It refuses malformed, broken, or checkpoint-mismatched histories and never repairs hashes automatically. New events and the signed head that covers them commit in the same transaction: either both are stored or neither is.

## Independent checkpoint

For truncation and reconstruction detection, configure:

- `CLAIMGUARD_AUDIT_CHECKPOINT_KEY`: at least 32 characters of high-entropy secret, injected by the deployment secret manager. Never commit it. It never enters the database.
- `CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT=true`: the default for the running application. (Apps built for tests pass an `audit_log_path` and default to false.)
- `CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE=true`: one-time explicit first-run initialization, accepted only when the chain is empty. Remove this setting after initialization.

The signed head is stored as append-only rows of `audit.anchors` (event count, head hash, HMAC-SHA-256); the newest row is the current head. Because the key stays outside the database, someone who can write to the database still cannot produce a head that verifies. Without a configured key and a trusted anchor, the API reports verification as unavailable and the UI must not show `Verified`.

The anchor detects deletion, replacement, and complete chain reconstruction relative to its trusted last head. It does not protect against someone with superuser access to the database *and* the HMAC key. Keep protected backups of the key separately. Key loss makes the anchor unverifiable; restore the backed-up key where possible. If it cannot be recovered, only an explicit incident-reviewed re-anchoring can establish a new baseline.

### Initialization, backup, and recovery

1. Migrate an empty database (`python -m db.migrate`).
2. Inject a random 32+ character checkpoint key through the runtime secret manager (for local development, `backend/.env`, which is gitignored). Generate one with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Back it up separately under the deployment's key-recovery policy.
3. Set the one-time initialization flag, start the service, confirm verification succeeds, then remove the flag.
4. Back up the database with `backend/scripts/backup.ps1` and prove each backup with `backend/scripts/restore_drill.ps1` (it restores into a scratch database and verifies the chain there).
5. On any integrity failure, stop writers and preserve a backup. Do not delete anchors. Restore a trusted backup, or after incident review run `python -m audit.recover_checkpoint --database --evidence-dir <new-incident-directory> --confirm-current-chain` from `backend/src`. It refuses an invalid chain and a matching anchor, exports the events into the evidence directory, records the old head/count/status, and only then appends a new anchor (earlier anchors are kept). The key must be in the environment with the same value the service uses. Restrict this command to authorized operators and retain the evidence directory. For a JSONL ledger, use `--ledger <file>` instead of `--database`.

The application refuses to append if the chain does not match the newest anchor. No application API can edit or delete historical audit events.

## During a PostgreSQL outage

The audit log is never cached. While PostgreSQL is unreachable, nothing that writes an audit event can run (evaluations, decisions, uploads, account changes, evidence search), and those requests are answered `503 database_unavailable`. Reading the audit trail answers 503 as well. See [POSTGRES_SETUP.md](POSTGRES_SETUP.md#when-postgresql-is-down).

## API authorization and response minimization

`GET /api/v1/audit/events` and `GET /api/v1/audit/verify` require a signed-in account of any role (auditor, reviewer or administrator); anonymous requests get 401. The event endpoint returns only an allowlisted projection and the stored event hash; it does not return `prev_hash` or full payloads. Verification returns the state and first broken index only; no raw records, tokens, or full medical details are returned.

Deploy behind TLS, restrict token distribution, and configure an upstream network access policy. A reverse proxy is not assumed to enforce authorization.

## UI verification states

- **Verified** means the complete chain was read, its structure and all event hashes/links passed, and the signed head/count matched the newest HMAC anchor.
- **Integrity failure** means the backend confirmed an invalid chain or anchor mismatch. The first broken index is shown when known. The UI does not label individual event hashes as verified.
- **Verification unavailable** means the check could not be completed (including while PostgreSQL is down) or there is no usable trusted anchor. This is distinct from a confirmed integrity failure and from a failure to load the event list.
- An empty chain can be verified only after an explicit first-run anchor has been initialized.

## Terms

**Tamper-evident** means alterations break the available hash checks. **Independently anchored** means the chain head is compared with an HMAC signature made with a key held outside the database. **Tamper-proof** is not a guarantee this design can make.
