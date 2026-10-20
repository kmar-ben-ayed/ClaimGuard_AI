# Privacy and security note

Phase 2 deliverable: threat model, access control, least privilege and auditability.
ClaimGuard handles **synthetic** claims only and never makes clinical or payment decisions;
the controls below are built as they would be for real health data.

## What is protected

| Asset | Why it matters |
|---|---|
| Claim packages (patient, coverage, diagnoses, line items) | Personal health information in a real deployment |
| Review decisions and rule results | Drive what is submitted to a payer |
| The audit log | Proof of who did what, when, and on what basis |
| Rules and reference data | Change what every future claim is checked against |
| Accounts, passwords, session tokens, keys | Give access to all of the above |

## Threat model

| Threat | Control |
|---|---|
| Someone without an account reads or changes data | Every `/api` route needs a sign-in; only health checks, sign-in and invitation acceptance are public |
| A user acts beyond their job | Three roles with least privilege (below), checked on the server for every route |
| Password guessing | Salted scrypt hashes; lockout per account **and** client address (5 failures, 15 minutes) so nobody can lock someone else out; 50 failures from anywhere lock the account; 20 failures per address in 10 minutes block that address |
| Finding out which emails have accounts | One message for every sign-in failure, and every outcome costs one password hash, so timing gives nothing away |
| Stolen database copy reused to sign in | Only SHA-256 hashes of session tokens and invitation tokens are stored |
| Forged identity in the audit log | The acting person always comes from the sign-in, never from a header or request field |
| An administrator handling other people's passwords | Email invitations: the invitee sets their own password from a one-time link (24 hours); the link waits in the outbox encrypted and is erased once sent |
| The AI invents clinical advice or values, or contradicts a rule | Output guards refuse clinical advice, values not in the evidence, malformed JSON and status contradictions; a deterministic explanation replaces any refused output. The AI never changes a status, severity or review flag ([AI_GUARDS.md](AI_GUARDS.md)) |
| Prompt injection through uploaded PDFs | Document text is sanitised, injection attempts are flagged, and retrieved text never feeds rule results |
| Leaking health data to the model provider | Data minimisation: the model receives the finding and its evidence, not the full record; no model is needed at all (deterministic fallback) |
| Malformed or hostile FHIR / CSV input | Each record is validated; bad records are rejected with a reason while the rest of the batch continues; request size is capped (5 MB) |
| A bug or injection in the API damaging the database | The API logs in as `cg_app`, which can read and write data but cannot alter tables or rewrite the audit log; migrations use a separate owner login |
| Tampering with the audit history | Hash chain, append-only tables enforced by triggers, chain-guard trigger, HMAC-signed head (below) |
| Database outage | Reads continue from a local read-only cache; every change, sign-in and audit write is refused (`503`) instead of being lost or forked |
| Leaked internal errors | Typed error responses (`401`, `403`, `409`, `422`, `503`) with plain messages; no stack traces reach the client |

## Access control and least privilege

| Role | Can do |
|---|---|
| Auditor | Read claims, results, rules and the audit trail. Every write is refused (`403`) |
| Reviewer | Everything an auditor can, plus ingest and evaluate claims, review decisions and evidence uploads |
| Administrator | Everything a reviewer can, plus rules, reference data, claim deletion and accounts |

- Nobody can sign themselves up. Invitations grant reviewer or auditor only; an administrator is
  made by another administrator. The last active administrator cannot be demoted or disabled.
- A role change, deactivation or password reset ends that person's sessions at once.
- Database least privilege: `cg_app` (the API) has no right to create, alter or drop anything,
  and the audit tables refuse `UPDATE`, `DELETE` and `TRUNCATE` for every role, the owner included.
- The database port is published on `127.0.0.1` only. Secrets live in `backend/.env`, which is
  never committed.

## Auditability

Recorded for every action: rule executions, AI explanations (source, quality checks and a hash of
the finding, not the text), reviewer decisions, overrides, information requests, rule changes,
evidence uploads and searches, sign-ins (including failures), sign-outs and account changes.

- Each event stores the SHA-256 of the previous one; a database trigger refuses any event that
  does not extend the chain, so concurrent writers cannot fork it.
- The chain head is signed with HMAC-SHA-256 using a key that never enters the database, so a
  truncated or rebuilt chain is detected even by someone who can write to the database.
- New events and the head that covers them commit in one transaction.
- Free text (reasons, notes, messages, typed emails of failed sign-ins) is stored as hashes;
  the audit API returns an allowlisted projection per event type.
- The Audit Trail page shows **Verified** only when the whole chain and its signed head check out.

Details: [AUDIT_LOG.md](AUDIT_LOG.md).

## Known limits

- Tamper-evident, not tamper-proof: someone with superuser access to the database *and* the HMAC
  key could rebuild the chain.
- No single sign-on. Any use beyond a local machine needs HTTPS in front of the API and the web app.
- The Docker setup's built-in passwords and keys are for local testing only.
- Hashes of short free text are not encryption and may be guessable.
- Physician messaging is not connected: information requests are recorded, not sent.
