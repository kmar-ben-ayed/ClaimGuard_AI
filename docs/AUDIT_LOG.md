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

`AuditLogger` checks only what changed since it last looked, inside one locked transaction: the newest event must still be the one it verified, or extend it through events it then checks link by link; and the signed head must match. Opening checks the newest 256 events. The **whole** chain is checked in the background shortly after start, every 24 hours (`CLAIMGUARD_AUDIT_VERIFY_HOURS`), and on `GET /api/v1/audit/verify`. Any check that finds the history invalid refuses every later write (fail closed) and is logged as an error. It never repairs hashes. New events, the signed head and any epoch stamp commit in the same transaction: all are stored or none is.

One audited action used to re-read the whole log: 1.4 s at 100,000 events. It now takes 3 to 4 ms at any size (`tests/security/bench_audit_growth.py`). Failed sign-ins for unknown emails, which anyone can cause, are written once per five-minute window plus one count; refused requests (401, 403, 429) are counted the same way, so nobody can grow the log at will.

## Independent checkpoint

For truncation and reconstruction detection, configure:

- `CLAIMGUARD_AUDIT_CHECKPOINT_KEY`: a random key of at least 32 bytes, written as base64 or hex, injected by the deployment secret manager. A readable phrase is refused at startup. Never commit it. It never enters the database. Docker Compose generates one on the first start.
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

## Epoch stamps: checked with public keys only

The HMAC head needs the secret key to check, and whoever holds that key could re-sign. Epoch stamps (`audit/epochs.py`, migration 0003) add signatures anyone can check with public keys, and that a later server takeover cannot forge for the past:

- Each API process signs with an **epoch key**: a random Ed25519 key generated in memory and never written anywhere. It is dropped when its epoch ends: after `CLAIMGUARD_AUDIT_EPOCH_MINUTES` (60), at shutdown, and on restart a new epoch always starts (the old one shows as ended without a closing stamp).
- Opening an epoch records its public key in `audit.epoch_keys`, with a certificate from the **audit root** key (derived from the master key) and, when the previous epoch ended in the same process, a certificate from the previous epoch's key.
- A **stamp** signs `{stamp id, epoch, kind, event count, head hash, time, previous stamp hash}` when an epoch opens, every 100 events, and when it closes. Stamps link to each other, so a dropped or reordered stamp shows.
- Both tables are append-only (the same triggers as the events).

Check them with public keys only: `python -m audit.epochs verify` (pin the root with `CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY`; print it once with `python -m audit.epochs root`). The verification route and the scheduled check run the same test. The tamper suite (`tests/security/test_p2_audit_stamps.py`) edits, cuts, reorders, drops stamps, re-signs a past stamp with today's key and swaps an epoch key: each is caught.

**Publish the daily digest.** `python -m audit.epochs digest --day 2026-10-25` prints that day's stamps (ids, counts, head hashes, stamp hashes, key fingerprints): a few lines. Put them somewhere the server cannot edit (a signed git tag, an email to the auditors, a printout). `python -m audit.epochs verify --published digest-2026-10-25.jsonl` then proves the history still matches. This is the one check that catches someone who holds the master key and re-certified a forged past epoch.

**Publishing is automatic** (review G1). With `CLAIMGUARD_AUDIT_DIGEST_DIR` set (the Docker
setup uses the audit-digests volume), the scheduled check writes `digest-YYYY-MM-DD.jsonl` for
each finished day and posts it to `CLAIMGUARD_AUDIT_DIGEST_WEBHOOK`; every later check compares
the database with those files. The audit root's public key is pinned there on the first start
(`root_public_key.txt`) unless `CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY` pins it, and a different master
key is refused. Each successful check is itself written to the log (`audit_verified`), so a
check that stopped running shows as a gap.

**Clock checks** (P2.2): each stamp is compared with the database's own time when it was stored;
a stamp more than `CLAIMGUARD_AUDIT_MAX_SKEW_SECONDS` (120) away from its signed time is
reported, and the app logs an error when its clock and the database's drift apart.

**Unclean ends** (G2): at start, every earlier epoch with no closing stamp is recorded once as
`audit_epoch_closed_uncleanly` (and sent as an alert), so a crash or a killed process is visible
in the history itself.

**Two writers**: several API processes share one chain; each has its own epoch, and the stamps
interleave. Tested with two writers at once and a restart (`test_p2_audit_stamps.py`).

**Why the HMAC head stays.** The plan suggested replacing it with the stamps. It is kept on
purpose: it is checked on every append (the stamps every 100 events), so it covers the newest
events, and checking it needs no public-key work. The stamps add what it cannot give: proof
without the secret key, and forward security.

**Master key rotation.** The pin is a list: the current root first, then retired roots with the
time they were retired (`<hex>@<time>`). A retired root still vouches for epochs opened before
that time, never for later ones, so a stolen old master key cannot certify new history. Only an
app started with both the new and the old master key may add the new root to the pin file;
the new key alone is refused (tested in `test_p2_audit_stamps.py`).

**Where the epoch key lives** (G2): only in the API process's memory. In Docker the API container
gets no swap (`memswap_limit` equal to `mem_limit`), so the key cannot be paged out to disk; on a
server without Docker, turn swap off or encrypt it. It is never written to a file, a table or a
log (tested by searching every table and file for it), and a restart always opens a new epoch.

Limits: the open epoch can be cut (its newest events are covered by the HMAC head only); a full takeover can forge the open epoch, not earlier ones; Python cannot prove a dropped key's bytes are gone from memory, only that it is never stored.

## During a PostgreSQL outage

The audit log is never cached. While PostgreSQL is unreachable, nothing that writes an audit event can run (evaluations, decisions, uploads, account changes, evidence search), and those requests are answered `503 database_unavailable`. Reading the audit trail answers 503 as well. See [POSTGRES_SETUP.md](POSTGRES_SETUP.md#when-postgresql-is-down).

## API authorization and response minimization

`GET /api/v1/audit/events` and `GET /api/v1/audit/verify` require a signed-in account of any role (auditor, reviewer or administrator); anonymous requests get 401. The event endpoint returns only an allowlisted projection and the stored event hash; it does not return `prev_hash` or full payloads. Verification returns the state and first broken index only; no raw records, tokens, or full medical details are returned.

Deploy behind TLS, restrict token distribution, and configure an upstream network access policy. A reverse proxy is not assumed to enforce authorization.

## UI verification states

- **Verified** means the complete chain was read, its structure and all event hashes/links passed, the signed head/count matched the newest HMAC anchor, and (with a master key) every epoch stamp verified with public keys.
- **Integrity failure** means the backend confirmed an invalid chain or anchor mismatch. The first broken index is shown when known. The UI does not label individual event hashes as verified.
- **Verification unavailable** means the check could not be completed (including while PostgreSQL is down) or there is no usable trusted anchor. This is distinct from a confirmed integrity failure and from a failure to load the event list.
- An empty chain can be verified only after an explicit first-run anchor has been initialized.

## Terms

**Tamper-evident** means alterations break the available hash checks. **Independently anchored** means the chain head is compared with an HMAC signature made with a key held outside the database. **Tamper-proof** is not a guarantee this design can make.
