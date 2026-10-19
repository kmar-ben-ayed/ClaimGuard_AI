# Audit ledger security

The application records audit events in append-only JSONL at `CLAIMGUARD_AUDIT_LOG` (default `backend/outputs/audit_log.jsonl`). Each event keeps the existing format and canonicalization: SHA-256 of compact, sorted-key JSON containing `index`, `timestamp`, `event_type`, `claim_id`, `actor`, `payload`, and `prev_hash`. The genesis link is 64 zeroes. Do not change these fields or JSON encoding without a versioned migration.

## Threat model and limits

The ledger supports traceability of claim evaluations, reviewer decisions, rule changes, evidence operations, and AI explanation activity. AI events record whether an explanation was produced, its source/quality assessment, and a finding hash; they do not store explanation text. Event payloads are minimized and API responses use event-specific allowlists. Free-text AI explanations, rule rejection text, clinical records, reviewer reasons, physician messages, and tokens are not returned in the audit list. Hashes of low-entropy text are not encryption and may be guessable.

The chain detects changed event data, broken links, malformed entries, reordered or missing interior records, and bad hashes. An unkeyed chain alone does not prevent an attacker who can write the file from rebuilding hashes. It cannot detect a deleted suffix or a full reconstruction if no independent head is available. A valid hash is not proof of actor identity.

`AuditLogger` rereads and checks the complete ledger under the cross-process lock before each append. It refuses malformed, broken, or checkpoint-mismatched histories. It never repairs hashes automatically. Append data is flushed and fsynced before the checkpoint update. A crash between those steps intentionally leaves a mismatch and blocks later writes until an operator investigates.

## Independent checkpoint

For deployments requiring truncation and reconstruction detection, configure all of:

- `CLAIMGUARD_AUDIT_CHECKPOINT_KEY`: at least 32 characters of high-entropy secret, injected by the deployment secret manager. Never commit it or place it beside the writable JSONL file.
- `CLAIMGUARD_AUDIT_CHECKPOINT_PATH`: optional checkpoint location. Place it on separately permissioned storage or a separately protected mount. If omitted, the checkpoint is adjacent to the ledger and offers weaker separation.
- `CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT=true`: required when a production ledger path is passed explicitly to `create_app`. The default application audit path requires an anchor automatically.
- `CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE=true`: one-time explicit first-run initialization, accepted only when the ledger is empty and the checkpoint does not exist. Remove this setting after initialization.

The checkpoint stores version, event count, head hash, and HMAC-SHA-256. It is atomically replaced after each successful ledger append. The same secret is required to verify it after restart. Without a configured key and trusted checkpoint, the API reports verification as unavailable and the UI must not show `Verified`. Production deployments should require a key and protect the checkpoint separately from the ledger.

The checkpoint detects deletion, replacement, and complete chain reconstruction relative to its trusted last head. A local checkpoint does not protect against an administrator with unrestricted write access to both files and access to the HMAC key. Keep protected backups of the checkpoint and key separately. Key loss makes the checkpoint unverifiable; restore the backed-up key where possible. If it cannot be recovered, only an explicit incident-reviewed re-anchoring can establish a new baseline.

### Initialization, backup, and recovery

1. Choose a new empty audit path and a checkpoint path on storage with restrictive service-account permissions.
2. Inject a random 32+ character checkpoint key through the runtime secret manager. Back it up separately under the deployment's key-recovery policy.
3. Set the checkpoint path and the one-time initialization flag, start the service, confirm verification succeeds, then remove the initialization flag.
4. Back up the checkpoint and key using protected storage and record backup timestamps outside the application host.
5. On any integrity failure, stop writers, preserve read-only copies of the ledger, checkpoint, and logs, and verify copies. Do not reset or overwrite the checkpoint. Restore a mutually consistent trusted ledger/checkpoint backup, or after incident review run `python src/audit/recover_checkpoint.py --ledger <ledger> --evidence-dir <new-incident-directory> --confirm-current-chain`. The command refuses invalid JSONL/hash chains and matching checkpoints, copies the pre-recovery ledger/checkpoint into a new evidence directory, records the old head/count/status, and only then establishes a new checkpoint. Restrict this command to authorized operators and retain the evidence directory. If the key was lost, use this re-anchoring path only after an explicit review of the preserved records; it cannot prove that the new baseline was previously trusted.

The application refuses to append if the current ledger does not match the checkpoint. Checkpoint updates happen only as part of append after the full chain verifies. No application API can edit or delete historical audit events.

## API authorization and response minimization

`GET /api/v1/audit/events` and `GET /api/v1/audit/verify` require either a valid server-mapped `X-Reviewer-Token` or configured `X-Admin-Token`. The reviewer enters the provisioned token at sign-in; the browser holds it in session storage and sends it as a header. The reviewer identity is derived from the server token map; `X-Actor` is ignored for audit-read authorization. Without configured reviewer tokens, audit reads fail closed. The event endpoint returns only an allowlisted projection and the stored event hash; it does not return `prev_hash` or full payloads. Verification returns the state and first broken index only; no raw records, tokens, or full medical details are returned.

This is bearer-token access control, not user login or per-claim authorization. Deploy behind TLS, restrict token distribution, and configure an upstream network access policy. A reverse proxy is not assumed to enforce authorization.

## UI verification states

- **Verified** means the complete JSONL chain was read, its structure and all event hashes/links passed, and the signed head/count matched the configured HMAC checkpoint.
- **Integrity failure** means the backend confirmed an invalid chain or checkpoint mismatch. The first broken index is shown when known. The UI does not label individual event hashes as verified.
- **Verification unavailable** means the check could not be completed or there is no usable trusted checkpoint. This is distinct from a confirmed integrity failure and from a failure to load the event list.
- An empty ledger can be verified only after an explicit first-run checkpoint has been initialized. An empty file with no checkpoint is not shown as verified.

## Terms

**Tamper-evident** means alterations break the available hash checks. **Independently anchored** means the chain head is compared with a separately protected checkpoint. **Tamper-proof** is not a guarantee this local-file design can make.
