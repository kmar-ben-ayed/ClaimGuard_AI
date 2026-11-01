# Real-time updates

ClaimGuard pushes small events to signed-in browsers instead of making them poll: a draft
moved on, a job made progress, a claim changed, the audit log grew. One WebSocket per tab
carries every topic; a Server-Sent Events stream offers the same events to clients that cannot
open a WebSocket.

**Status:** the hub is in place (sign-in, topics, replay, limits, multi-process fan-out, outage
handling, the `system` topic) with its producers: **rule drafting** (the Rules page), **jobs**
(Ingest, the queue's explanations), the **review queue and workflow**, **presence** on a claim, and
the **audit tail**. The header shows whether the page is Live, Reconnecting or Paused.

Try it from a terminal: `python src/ws_demo.py --email reviewer@example.org --topics queue`
signs in, gets a ticket, subscribes and prints every event as a JSON line (`--sse` for the
stream, `--resume <seq>` to replay, reconnects by itself).

Code: `backend/src/api_app/realtime/` (`events.py` schemas and topics, `hub.py` fan-out,
`routes.py` endpoints, `tickets.py`). Migration: `backend/db/migrations/0010_realtime.sql`.
Tests: `backend/tests/realtime/`.

## What an event may carry

```json
{"seq": 4212, "type": "workflow.changed", "ts": "2026-10-25T10:12:03.511+00:00", "claim_id": "CG-1", "data": {...}}
```

`seq` orders all stored events (it is `null` for a hub's own `system.*` messages); `claim_id`
and `job_id` appear when they apply.

**Events carry ids, statuses, counts and hashes only.** Never a patient or member id, a note, a
reviewer's reason, explanation or rule text, an email or a name. The client refetches any detail
over the authenticated REST API. This is enforced in code, not left to each producer:

- every event type has a schema (`events.py`) that forbids undeclared fields;
- a schema field can only be an id (`^[A-Za-z0-9._:-]{1,128}$`: no spaces, no `@`), a SHA-256,
  a number, a flag, or one of a fixed set of lowercase words;
- an event that does not fit, is on a wrong topic, or is larger than 2 KB is refused before it
  is stored;
- a test checks every registered schema for free-text fields, and another scans every stored
  event and every frame sent during real use (sign-ins, uploads of real claims, sign-outs,
  role changes) for personal data and secrets.

## Signing in

Browsers cannot put an `Authorization` header on a WebSocket, and the session cookie must not
be enough on its own (another site's page could open a socket with it).

1. The signed-in app asks `POST /api/v1/auth/ws-ticket` (cookie + CSRF token, or Bearer):
   `{"ticket": "...", "expires_at": "...", "url": "/api/v1/ws"}`. The ticket is random (32
   bytes), valid **30 seconds**, usable **once**, and bound to the account and the session it
   came from. Only its SHA-256 is stored (`app.ws_tickets`). Break-glass tokens get none:
   live updates need an account session. Budget: 120 tickets per 10 minutes per account and
   per address.
2. The app opens `wss://<api>/api/v1/ws`. The server refuses a handshake whose `Origin` is not
   one of `CLAIMGUARD_CORS_ORIGINS` (API clients send no Origin and still need a ticket).
3. Its first message, within 5 seconds, is `{"op": "auth", "ticket": "..."}`. The ticket is
   never read from the URL, so it never reaches a log.

An open socket re-checks its session every 25 seconds, and at once when a session ends
anywhere (sign-out, sign out everywhere, password reset, role change, deactivation): it then
closes with **4401**. The check does not touch the session's idle clock, so an open tab does not
keep an idle session alive.

## Protocol

Client to server (one JSON object per message, at most 4 KB, at most 20 per second):

| Message | Answer |
|---|---|
| `{"op": "auth", "ticket": "..."}` | `{"op": "welcome", "seq": 4211, "role": "reviewer", "topics": ["system"], "live": true}` |
| `{"op": "subscribe", "topics": ["queue", "claim:CG-1"], "id": "1"}` | `{"op": "ack", "id": "1", "topics": [...granted], "refused": [{"topic", "code"}]}` |
| `{"op": "unsubscribe", "topics": ["queue"]}` | `ack` |
| `{"op": "resume", "last_seq": 4180}` | the stored events after 4180 on the subscribed topics, then live ones; or `resync` |
| `{"op": "ping"}` | `{"op": "pong"}` |

Server control messages: `welcome`, `ack`, `pong`, `error {code}` (`bad_message`,
`unknown_op`), and `resync {reason, last_seq}`: refetch over REST, then carry on. Reasons:
`too_old` (the missed events were pruned), `too_many` (more than 1,000 to replay),
`backpressure` (this socket fell behind), `database_unavailable`.

Close codes: **4401** not signed in, ticket invalid, or session ended · **4403** origin refused or
role changed · **4429** too many sockets for this account (the oldest closes) · **1008** too many
messages · **1009** message too large · **1012** server restarting · **1013** too many sockets on
this server, or the database is unavailable: try again later.

### SSE fallback

`GET /api/v1/events/stream?topics=queue,claim:CG-1` signs in like any GET (session cookie with
`withCredentials`, or Bearer), or with a ticket: `...&ticket=<ticket>`, because an `EventSource`
cannot send headers. The ticket is the same single-use, 30-second one; ask for a new one before
each reconnect. Uvicorn's own access log, which prints full URLs, is turned off; the app's
structured access log records route groups only, so a ticket never reaches a log. It sends the
same events (`id: <seq>`, `event: <type>`,
`data: <envelope>`; control messages as `event: control`), a `: ping` comment every 15 seconds,
and `retry: 3000`. It resumes from the `Last-Event-ID` header the browser sends by itself, and
ends after `CLAIMGUARD_REALTIME_SSE_MAX_SECONDS` (300) so the session is re-checked on reconnect.
A topic the role may not read refuses the whole request (403).

## Topics

| Topic | Who may subscribe | Notes |
|---|---|---|
| `system` | every role (always subscribed) | the hub's own state |
| `queue` | auditor, reviewer, administrator | review queue changes |
| `claim:<id>` | auditor, reviewer, administrator | one claim |
| `jobs` | reviewer, administrator | only the subscriber's **own** jobs |
| `audit` | auditor, reviewer, administrator | as `GET /audit/events` |
| `rules.drafts` | administrator (with two-step when `CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP` is on) | rule drafting |
| `_internal` | nobody | the hubs' own signals |

A refused subscription answers `forbidden`, `two_step_required`, `unknown_topic` or
`too_many_topics` (at most 50 per socket).

## Message catalogue

Every event is `{seq, type, ts, claim_id?, job_id?, data}`. **Who may subscribe** is the topic's
rule (enforced by the hub at subscribe time, re-checked when a session or role changes); `?` marks
a field that may be left out. Every field is an id, a SHA-256, a number, a flag or one of the
listed words: a schema test refuses any event type that could hold text.

| Topic | Event type | `data` fields | Who may subscribe | Stored (replayable) |
|---|---|---|---|---|
| `system` | `system.heartbeat` | `live` (false while the hub cannot reach PostgreSQL); every 25 s | every signed-in role (always subscribed) | no (`seq: null`) |
| `system` | `system.database_unavailable` | none | every signed-in role | no |
| `system` | `system.database_available` | none | every signed-in role | no |
| `system` | `system.server_restarting` | none (the socket then closes 1012) | every signed-in role | no |
| `_internal` | `session.ended` | `user_id?`, `session_hash?` | nobody (the hubs' own signal) | yes |
| `queue`, `claim:<id>` | `claim.ingested` | `state`, `review_priority`, `failed`, `unable`, `replaced` | auditor, reviewer, administrator | yes |
| `queue`, `claim:<id>` | `claim.evaluated` | `state`, `review_priority`, `failed`, `unable` | auditor, reviewer, administrator | yes |
| `queue`, `claim:<id>` | `workflow.changed` | `state`, `previous?`, `review_priority?`, `failed?`, `unable?` | auditor, reviewer, administrator | yes |
| `queue` | `queue.bulk_changed` | `count` (an upload of more than 100 claims) | auditor, reviewer, administrator | yes |
| `claim:<id>` | `explanation.stage` | `claim_id`, `rule_id`, `source` (`fallback`, `llm`), `job_id?` | auditor, reviewer, administrator | yes |
| `claim:<id>` | `presence.changed` | `viewers` (a count) | auditor, reviewer, administrator | yes |
| `jobs` | `job.state` | `job_id`, `kind`, `state`, `total`, `processed`, `accepted`, `rejected`, `explained_llm`, `explained_fallback`, `failure?` | reviewer, administrator: **their own jobs only** | yes |
| `jobs` | `job.progress` | `job_id`, `index`, `claim_id?`, `outcome`, `failed`, `unable`, `passed`, `reason?` (a reject code) | reviewer, administrator: their own jobs only | yes |
| `audit` | `audit.appended` | `index`, `event_type`, `entry_hash` (envelope `claim_id`) | auditor, reviewer, administrator | yes |
| `audit` | `audit.batch_appended` | `first_index`, `last_index`, `count` | auditor, reviewer, administrator | yes |
| `audit` | `audit.verified` | `status` (`verified`, `invalid`, `unavailable`), `first_broken_index?` | auditor, reviewer, administrator | yes |
| `rules.drafts` | `draft.state` | `draft_id`, `rule_id`, `state`, `previous?`, `round`, `open_questions` | administrator (two-step when required) | yes |
| `rules.drafts` | `draft.step` | `draft_id`, `rule_id`, `round`, `turn`, `action`, `ok`, `problems` | administrator | yes |
| `rules.drafts` | `draft.check_result` | `draft_id`, `rule_id`, `round`, `check`, `passed` | administrator | yes |
| `rules.drafts` | `draft.question_waiting` | `draft_id`, `question_id` | administrator | yes |
| `rules.drafts` | `draft.choice_waiting` | `draft_id`, `question_id` | administrator | yes |
| `rules.drafts` | `learning.proposal` | `proposal_id`, `rule_id`, `state` | administrator | yes |

The words each field may take are listed in its section: [Rule drafting](#rule-drafting),
[Jobs](#jobs), [Queue and workflow](#queue-and-workflow), [Presence](#presence),
[Audit tail](#audit-tail). **Never in any event:** patient or member ids, notes, names, emails,
reasons, explanation or rule text, anything a model wrote, tokens or tickets
(`tests/realtime/test_payload_safety.py` and `test_end_to_end.py` run every producer and scan for them).

## Rule drafting

Topic `rules.drafts`: **administrators only** (with two-step sign-in when
`CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP` is on), as the drafting endpoints are. Code:
`api_app/realtime/drafting.py`.

| Type | When | `data` fields |
|---|---|---|
| `draft.state` | every state change, committed in the same transaction as the draft | `draft_id`, `rule_id`, `state`, `previous` (left out for a new draft), `round`, `open_questions` |
| `draft.step` | each drafter turn | `draft_id`, `rule_id`, `round`, `turn`, `action`, `ok`, `problems` |
| `draft.check_result` | each plain-code check, after the checker runs | `draft_id`, `rule_id`, `round`, `check`, `passed` |
| `draft.question_waiting` | a new question for the admin | `draft_id`, `question_id` |
| `draft.choice_waiting` | drafting stopped: the admin chooses what next | `draft_id`, `question_id` |
| `learning.proposal` | a revision proposed from reviewers' dismissals changed state ([LEARNING.md](LEARNING.md)) | `proposal_id`, `rule_id`, `state` |

Values:

- `state`, `previous`: `queued`, `drafting`, `checking`, `awaiting_author`,
  `awaiting_confirmation`, `active`, `rejected`, `cancelled`.
- `action`: `check`, `try`, `ask_author`, `propose`, `unsupported`, or `invalid` (a reply that
  broke the protocol). `ok` is the turn's tool result; `problems` is how many problems it
  reported (a count, never the problems themselves).
- `check`: `fields_and_types`, `author_examples`, `independent_reading`, `not_constant`,
  `dataset_dry_run` (a test fails when a new check is added to `checks.py` without its name here).
- `round` is the draft's round; `turn` counts the drafter's turns within one session;
  `open_questions` is how many questions wait for an answer.

**Never** in these events: the rule's text, example claims, question text or options, answers,
corrections, the drafted rule, or anything the model wrote. The Rules page fetches those over
the existing REST endpoints (`GET /api/v1/rules/drafts/{draft_id}`) when an event arrives.

A failure to publish is logged and never stops or fails drafting; the page's fallback polling
covers the gap.

### On the Rules page

`frontend/src/hooks/useRealtime.ts` keeps one WebSocket per tab: it asks for a ticket, signs in,
subscribes to the topics the open components need, resumes from the last `seq` after a
reconnect (backoff 1 s to 30 s), refetches on `resync`, treats 70 s without a message as a dead
socket, and stops on 4401/4403 or sign-out. It reports `live`, `connecting`, `paused` or
`offline`.

- The open draft refetches itself when one of its events arrives and lists the events as
  **Live activity**. Its header shows "Live", or why not and that it is checking every 2 s.
- **Polling is the fallback**: it runs only while the status is not `live`. Events and polling
  share one loader with at most one request in flight and the newest answer kept, so they never
  both render.
- A **notice** appears anywhere on the Rules page when a question or a choice is waiting, with a
  button to open that draft; the rule list refreshes when a draft starts or ends.

## Jobs

Uploads and explanations can run in the background (`api_app/jobs.py`, migration 0012). A job is
a row in `app.jobs`, so it survives a page reload; worker threads in every API process take
queued jobs from PostgreSQL (`FOR UPDATE SKIP LOCKED`: never twice) and work **as the job's
creator**, so row-level security and the audit log see who asked.

| Method | Path | Who | Answer |
|---|---|---|---|
| POST | `/api/v1/ingest/jobs` | reviewer, administrator | `{format: "jsonl" \| "csv" \| "fhir", text \| files, sidecar_split?}`, the same content as the synchronous `/ingest/{format}` (unchanged) → **202**, `Location: /api/v1/jobs/{job_id}`, the job |
| POST | `/api/v1/explanations/jobs` | reviewer, administrator | `{claim_ids: [...]}` (1–200 stored claims) → **202**, `Location`, the job |
| GET | `/api/v1/jobs/{job_id}[?result=true]` | the owner, administrators, auditors | state, counts (`total`, `processed`, `accepted`, `rejected`, `explained_llm`, `explained_fallback`), `rejected_reasons` (code → count), `failure` and `failure_message`; with `result=true`, a finished upload's full result (the synchronous endpoint's answer) |
| GET | `/api/v1/jobs?active=true&kind=ingest&mine=true` | everyone (reviewers see their own) | jobs, newest first: the page reattaches with this |
| GET | `/api/v1/claims/{claim_id}/explanations` | everyone | stored explanations: `rule_id`, `source` (`fallback` \| `llm`), `current` (same claim and rules), the explanation as `POST /explanations` answers it |
| GET | `/api/v1/explanations/summary?claim_ids=a,b` | everyone | `{claim_id: {llm, fallback}}`, for the queue's badges |

Auditors cannot create jobs (403), as for every change; another reviewer's job is a 404.

- **Idempotent.** The same upload from the same account under the same rules returns its
  existing job (`reused: true`, no new job, no audit event). The ingestion cache answers identical
  content without evaluating or auditing it again, synchronous endpoint or job alike. The same
  claims to explain, unchanged and under the same rules, return the earlier job too.
- **Audit.** `job_created` is written before the job exists (audit-before-apply: 503 otherwise),
  `job_finished` when it ends, both as the signed-in creator. Each explanation is audited as
  `ai_decision` before it is stored.
- **Restarts.** A queued job keeps its request (encrypted) and runs after a restart. A job whose
  process stopped mid-run is marked `failed` with `failure: "interrupted"` once its heartbeat is
  60 s old, and the page says so: never left running, never silently lost.
- **Limits.** `CLAIMGUARD_JOBS_PER_ACCOUNT` (2) queued or running per account, `CLAIMGUARD_JOBS_MAX`
  (10) overall: past either, **429 `too_many_jobs`**. Uploads also use the upload budget, and each
  model explanation the account's explanation budget (past it, the fallback stays).

### Events

| Type | `data` fields |
|---|---|
| `job.state` | `job_id`, `kind` (`ingest`, `explain`), `state` (`queued`, `running`, `succeeded`, `failed`), `total`, `processed`, `accepted`, `rejected`, `explained_llm`, `explained_fallback`, `failure?` |
| `job.progress` | `job_id`, `index`, `claim_id?`, `outcome` (`accepted`, `rejected`, `explained`), `failed`, `unable`, `passed` (status counts), `reason?` (a reject code: `invalid_record`, `envelope_invalid`, `duplicate_claim_id`, `parse_error`, `fhir_invalid`, `fhir_malformed`, `claim_not_found`, `other`) |
| `explanation.stage` | `claim_id`, `rule_id`, `source` (`fallback`, `llm`), `job_id` |

Job events go to the owner's account only. An upload reports every record as it is decided (claims
are evaluated 25 at a time; each claim on its own, so results are the same as the synchronous
path), then the terminal `job.state`. The rejected reasons' wording comes over REST.

### Explaining findings: fallback first, then the upgrade

For every FAIL and UNABLE_TO_ASSESS finding of each claim:

1. The rule engine's own text is stored (audited first) and `explanation.stage` with
   `source: "fallback"` is published: the claim page can show something at once.
2. The configured model is asked once, with a **20 s timeout** for jobs
   (`CLAIMGUARD_JOB_EXPLANATION_TIMEOUT_SECONDS`; the interactive `POST /explanations` keeps its own
   40 s), through the same guards as ever (`validate_explanation`, the endpoint allowlist, the
   hourly AI call cap). Only when its explanation passes are they audited, stored, and
   `source: "llm"` published.
3. If the model is unavailable, times out or fails the guards, the fallback stays: the job still
   succeeds, and `explained_fallback` says how many.

**No explanation text is ever in an event**; the page fetches it from
`/api/v1/claims/{claim_id}/explanations`.

### On the pages

- **Ingest** runs every upload as a job: a live progress bar, accepted and rejected counters and
  the rejected records by reason, then the usual results screen. Reloading the page reattaches to
  an upload still running.
- **Claim review** shows an explanation's source (AI-validated or Fallback), uses a current
  AI-validated stored explanation instead of asking the model again, and refetches a note when
  `explanation.stage` says it was upgraded.
- **Review queue** has "Explain open findings" (reviewers, administrators) with live progress, and a
  source badge per claim that has stored explanations.

All of them poll while the live connection is down, through one loader, so nothing renders twice.

## Queue and workflow

Code: `api_app/realtime/queue.py`. Published **in the transaction that stores the change** (the
outbox): an upload's claims and their events commit together, and so does a workflow save. A
refused transition (409) stores nothing, so it publishes nothing.

| Type | When | `data` (and the envelope's `claim_id`) |
|---|---|---|
| `claim.ingested` | an upload stored the claim (new, or replaced) | `state`, `review_priority`, `failed`, `unable`, `replaced` |
| `claim.evaluated` | a reviewer's edit or rerun (or undoing an edit) gave it new rule results | `state`, `review_priority`, `failed`, `unable` |
| `workflow.changed` | every workflow save: decision, undo, information request, physician response, edit, rerun, an approval found stale, an upload sending a claim back to review | `state`, `previous`, `review_priority?`, `failed?`, `unable?` |
| `queue.bulk_changed` | one upload stored more than 100 claims: one event instead of one per claim | `count` |

States are the workflow's own, lowercased (`pending_review`, `waiting_for_information`,
`information_received`, `ready_to_submit`, `rejected`). `review_priority` is the queue's own
ordering, `failed * 100 + unable` (absent for a development-set claim that was never uploaded).

The **Review queue** applies these in place: a claim's stage, counts and tab totals change where it
stands, the list keeps its priority order, and the row is briefly highlighted; a quiet reload a
moment later fills in the details (last action, a new claim). **Claim review** updates its state
when another reviewer moves the claim, and says so. Both poll only while not Live.

## Presence

Code: `api_app/realtime/presence.py`, `api_app/presence_routes.py`, migration 0013. **Advisory
only (soft locks):** having a claim open never blocks anything, and never allows anything either.
The workflow's own checks (the workflow lock, `409 invalid_transition`) decide, exactly as before.

| Method | Path | Who | What |
|---|---|---|---|
| PUT | `/api/v1/claims/{claim_id}/presence` | reviewer, administrator | "I have this claim open"; repeated every `refresh_seconds` (20) while the reviewer is active |
| DELETE | `/api/v1/claims/{claim_id}/presence` | reviewer, administrator | "I closed it" (sent with `keepalive` when the tab closes) |
| GET | `/api/v1/claims/{claim_id}/presence` | everyone | `{viewers: [{display_name, role, since, you}], refresh_seconds, ttl_seconds}` |

Who is announced comes from the signed-in account's session, never the request; the display name
is the account's. Auditors read presence but never announce it. `presence.changed` on
`claim:<id>` carries **`{viewers}` (a count) only**: no name, no user id. The page fetches the names
over REST and shows "<name> is reviewing this claim".

Presence expires when the page leaves (DELETE); when it stops refreshing for
`CLAIMGUARD_PRESENCE_TTL_SECONDS` (60), because the tab is hidden or the reviewer has done nothing
for five minutes; and when the session's last socket on that API process disconnects. Each hub
sweeps expired rows every 15 s and announces the new counts.

## Audit tail

Code: `api_app/realtime/audit_tail.py`. Every write to the audit log is announced on `audit`:

| Type | `data` (and the envelope's `claim_id`) |
|---|---|
| `audit.appended` | `index`, `event_type`, `entry_hash` (one per entry, for a write of up to 20) |
| `audit.batch_appended` | `first_index`, `last_index`, `count` (one write of more: an upload's rule runs) |
| `audit.verified` | `status` (`verified`, `invalid`, `unavailable`), `first_broken_index?`: after `GET /audit/verify`, and `invalid` at once when any check finds the history altered |

An event carries only fields that `GET /api/v1/audit/events` shows for the same entry, with the
same values, and only its ids and hashes: never the actor (an email) or the payload. The **Audit
Trail** page fetches the new entries with `GET /api/v1/audit/events?after=<index>`, through the
same allowlisted projection (no `prev_hash`, no full payloads), and slides them in at the top.
`audit.verified` updates the page's verification state; its status is `AuditService.verify`'s own,
which says `verified` only against the trusted checkpoint, so the page never shows Verified
without it, as before.

The tail publishes after the audit write committed, from a thread of its own: a slow publish never
holds the chain lock and never fails a write. One lost in a crash is caught up when the page
refetches (on every subscribe and resync).

## Streaming validation (integrations)

`WebSocket /api/v1/ws/validate` (`api_app/realtime/validate.py`) is optional and meant for
integrations (Velodoc, for example): the client sends a normalised claim and receives each rule's
result as soon as that rule has run, then a summary. It is `POST /api/v1/claims/evaluate` over a
socket:

- **Same checks, same engine, unchanged.** `ClaimService.validate_claim` refuses an invalid claim
  (`invalid_claim`); the engine's `baseline` runs one active rule at a time, so the streamed
  results equal the REST answer, in the same order (a test compares them).
- **Same audit.** One `rule_execution` event per result, actor `system`, the same payload as
  `POST /claims/evaluate`, and each result is **audited before it is sent**: if the write fails,
  the client gets `audit_unavailable` and nothing more for that claim.
- **Reviewers and administrators only**, signed in with a single-use ticket from
  `POST /api/v1/auth/ws-ticket`; the `Origin` is checked as for `/api/v1/ws`; the session is
  checked again before every claim (signed out: closed `4401`; role changed: `4403`).
- **Limits:** `CLAIMGUARD_WS_VALIDATE_PER_MINUTE` (30) claims per minute per connection (more
  answer `rate_limited` with `retry_after`; 20 refusals in a row close it, `1008`),
  `CLAIMGUARD_WS_VALIDATE_MAX_BYTES` (256 KB) per message (larger closes it, `1009`),
  `CLAIMGUARD_WS_VALIDATE_MAX_SOCKETS` (20) per API process and 2 per account (`1013`).

Unlike the live-update topics, this is a request and its answer, sent only to the socket that
asked: nothing is stored in `app.realtime_events` or sent to anyone else, and a result carries
exactly what the REST answer carries (rule messages included), never more.

| Direction | Message |
|---|---|
| client | `{"op": "auth", "ticket"}` first (within 5 s), then `{"op": "validate", "id", "claim": {...}}` or `{"op": "ping", "id"}` |
| server | `{"op": "welcome", "role", "max_message_bytes", "claims_per_minute"}` |
| server | `{"op": "rule", "id", "evaluation_id", "claim_id", "index", "total", "result"}` per rule, `result` as in `POST /claims/evaluate` |
| server | `{"op": "summary", "id", "evaluation_id", "claim_id", "total", "counts": {status: n}, "rules_version"}` |
| server | `{"op": "error", "id", "code", "message"}`: `invalid_claim`, `rate_limited` (+ `retry_after`), `audit_unavailable`, `database_unavailable`, `bad_message`, `unknown_op` |

Claims on one connection are validated one after another; open a second connection (at most two
per account) to validate in parallel.

## Header status

The top bar shows **Live** (events arriving), **Reconnecting**, **Paused · database outage**
(`system.database_unavailable`, or a heartbeat with `live: false`) or **Offline**. Pages poll
whenever it is not Live, so nothing is missed either way.

## Fan-out, replay and retention

- **Outbox.** A producer calls `events.publish(db, ...)` inside the transaction of the change it
  describes: the event row and the change commit together or not at all, and `pg_notify` wakes
  every API process at commit. An advisory lock makes commits follow `seq` order, so a hub that
  reads "every row after the last seq I saw" never skips one.
- **Hub.** Each process keeps one connection LISTENing on a thread (`claimguard-realtime` in
  `pg_stat_activity`), reads new rows on every wake-up and every 2 seconds, and hands each to
  the sockets whose topic, role and account match. No Redis or broker.
- **Replay.** `resume {last_seq}` (or `Last-Event-ID`) sends the stored rows after it for the
  socket's topics, before any live event, without duplicates.
- **Retention.** Events older than `CLAIMGUARD_REALTIME_RETENTION_HOURS` (24), or beyond the
  newest `CLAIMGUARD_REALTIME_MAX_EVENTS` (100,000), are pruned every 5 minutes, as are expired
  tickets. A client further behind gets `resync`.

## Outage

When the listener loses PostgreSQL, every socket gets `system.database_unavailable` (the web app
shows "Live updates paused"). The listener retries with backoff (1 s up to 30 s), reads every
event it missed, then sends `system.database_available`. Nothing is lost: an event commits only
with its change, and changes fail during an outage. Open sockets stay open; new tickets cannot
be issued (503), so clients back off and retry.

## Limits

| Limit | Default | Setting |
|---|---|---|
| Sockets per process (WebSocket + SSE) | 200 | `CLAIMGUARD_REALTIME_MAX_SOCKETS` |
| Sockets per account (per process) | 5, the oldest closes (4429) | `CLAIMGUARD_REALTIME_MAX_PER_ACCOUNT` |
| Queue per socket | 256 messages, then dropped and replaced by one `resync` | `CLAIMGUARD_REALTIME_QUEUE` |
| Message in / event out | 4 KB / 2 KB | fixed |
| Messages in | 20 per second | fixed |
| Session re-check | 25 s, and at once when a session ends | `CLAIMGUARD_REALTIME_SESSION_CHECK_SECONDS` |
| `system.heartbeat` | every 25 s | `CLAIMGUARD_REALTIME_HEARTBEAT_SECONDS` |
| Ping (WebSocket protocol) | every 25 s, closed after 20 s without an answer | uvicorn |

Uvicorn counts every open socket against `limit_concurrency`, so `docker/start.py` sets it to
`CLAIMGUARD_MAX_CONCURRENCY` (HTTP) **plus** the socket cap: open sockets never crowd out
ordinary requests (`api_app.realtime.server_options`).

## Deployment

- **Local Docker:** the browser reaches the API directly on `:8000`, so a WebSocket goes
  straight to uvicorn; nginx serves only the web app and needs no upgrade headers. The web
  app's CSP `connect-src` lists the socket's origin, `CG_API_WS_ORIGIN`
  (`ws://localhost:8000` by default; set `CG_PUBLIC_WS_URL=wss://<domain>` behind HTTPS).
- **HTTPS proxy (Caddy, `--profile tls`):** Caddy upgrades WebSockets on `/api/*` by itself.
  Phase 1 adds `flush_interval -1` for the SSE path and checks long-lived sockets through it.
- **Same-origin nginx (optional):** a `location /api/` with `proxy_http_version 1.1`,
  `proxy_set_header Upgrade $http_upgrade`, `proxy_set_header Connection "upgrade"`,
  `proxy_read_timeout 1h`, and `proxy_buffering off` for the SSE stream.
