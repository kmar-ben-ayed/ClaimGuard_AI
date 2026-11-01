# ClaimGuard AI : Trustworthy Agentic Copilot for Healthcare Claim Pre-Validation

[![Tests](https://github.com/kmar-ben-ayed/CSTAM_HealthTech/actions/workflows/postgres.yml/badge.svg?branch=main)](https://github.com/kmar-ben-ayed/CSTAM_HealthTech/actions/workflows/postgres.yml)

Challenge **CSTAM-VELODOC** (CSTAM 3.0 x Velodoc)

ClaimGuard AI ingests **synthetic** healthcare claim packages (FHIR R4 JSON, CSV, normalised JSONL), validates them against a fictional payer-rule catalogue (R001-R015), explains each finding with evidence-grounded AI, routes uncertain or high-severity cases to a human reviewer, and records everything in a tamper-evident audit log.

> Synthetic data only. The system never makes clinical decisions or approves payment.

**Key idea: rules decide, AI explains, humans approve.** The LLM cannot change a verdict, a severity or the human-review flag. Invalid AI output is replaced by a deterministic fallback, and every decision lands in a hash-chained audit log.

## Quick start

Needs only **Git** and **Docker Desktop**.

```bash
git clone https://github.com/kmar-ben-ayed/CSTAM_HealthTech.git
cd CSTAM_HealthTech
docker compose up --build
```

Open **http://localhost:8443** and sign in with `admin@example.org` / `ChangeMe-Admin-2026`.
Run the test suite with `docker compose --profile test run --rm tests`.

**AI features (optional).** The app runs fully without an LLM, using deterministic fallback explanations. To turn on model explanations and rule drafting, add these lines to `backend/.env` (create it if needed; Git ignores it, and Docker Compose reads it):

```
OPENAI_API_KEY=<your key>
OPENAI_BASE_URL=https://integrate.api.nvidia.com/v1
OPENAI_MODEL=nvidia/nemotron-3.5-lightning-30b-a3b
OPENAI_THINKING=off
```

then run `docker compose up --build` again. Rule drafting defaults to the tested setup (`RULE_DRAFTER_MODEL=nvidia/nemotron-3-super-120b-a12b`, `RULE_FULL_LANGUAGE_FALLBACK=false`). Any OpenAI-compatible endpoint works; with a provider other than NVIDIA, also set `RULE_DRAFTER_MODEL` to one of its models. Details: [docs/RUNNING.md](docs/RUNNING.md).
Step-by-step guide (Windows PowerShell, manual setup, troubleshooting): [docs/RUNNING.md](docs/RUNNING.md). Every command (accounts, keys, backups, audit, rules, tests): [docs/CLI.md](docs/CLI.md).

> The built-in passwords and keys are for local testing only. Ports 8443 or 8000 taken? Set `CG_WEB_PORT` / `CG_API_PORT` first (see [docs/RUNNING.md](docs/RUNNING.md)).

---

## Contents

1. [Quick start](#quick-start)
2. [Feature status at a glance](#feature-status-at-a-glance)
3. [Architecture](#architecture)
4. [Phase 1: Core MVP](#phase-1-core-mvp)
5. [Phase 2: Integration and testing](#phase-2-integration-and-testing)
6. [Bonus features](#bonus-features)
7. [Installation and run](#installation-and-run)
8. [Project structure](#project-structure)
9. [Documentation index](#documentation-index)
10. [Team](#team)

---

## Feature status at a glance

| Phase | Requirement | Status |
|---|---|---|
| 1 | Data ingestion & normalisation | ✅ Done |
| 1 | Deterministic & AI rule engine | ✅ Done |
| 1 | Explainability & structured output | ✅ Done |
| 1 | Audit log engine |  ✅ Done |
| 2 | Detection quality & benchmark performance |  ✅ Done (F1 = 1.00 on every split) |
| 2 | Human-in-the-loop & escalation logic |  ✅ Done |
| 2 | Privacy, security & safety guards | ✅ Done |
| 3 | Quality of interface / usability | ✅ React reviewer UI (see [Frontend](#frontend)) |
| Bonus | Multi-format attachment parsing (OCR / RAG for PDFs) | ✅ Done |
| Bonus | Dynamic payer-rule management GUI / API | ✅ Done |
| Bonus | Cryptographic / local ledger audit log security | ✅ Done |
| Bonus | Real-time async streaming (live queue, jobs, rule drafting, presence, audit tail) | ✅ Done (see [Real-time](#-real-time-async-streaming)) |
| Bonus | Active learning feedback loop from human overrides | ✅ Done (see [Active learning](#-active-learning-feedback-loop-from-human-overrides)) |


```mermaid
mindmap
  root((ClaimGuard AI))
    Phase 1
      Ingestion FHIR / CSV / JSONL
      Rule engine R001-R015
      Structured findings + AI explanation
      Hash-chained audit log
    Phase 2
      Benchmark: F1 1.00, 0 false alarms
      Human review workflow + escalation
      Accounts, roles, AI guards
    Bonus
      PDF evidence retrieval RAG + OCR
      Rule authoring in plain English
      HMAC checkpoint for the ledger
      Rule track record from author corrections
      Active learning from reviewer overrides
```

---

## Architecture

```mermaid
flowchart LR
    subgraph Client
        UI["React + TypeScript<br/>reviewer UI"]
    end

    subgraph API["FastAPI (/api/v1)"]
        AUTH["Sign-in + roles<br/>auditor / reviewer / admin"]
        NORM["Normalisation<br/>FHIR R4 · CSV · JSONL"]
        RULES["Deterministic rule engine<br/>R001-R015 + authored rules"]
        CONF["Escalation + review priority<br/>rule track-record confidence"]
        AI["Grounded AI explanation<br/>guards + deterministic fallback"]
        HITL["Review workflow<br/>approve · reject · request info · override"]
        RAG["Evidence retrieval<br/>PDF extract · OCR · BM25"]
        AUTHOR["Rule authoring agent<br/>drafter + independent checks"]
    end

    subgraph Storage["PostgreSQL (system of record)"]
        SQL[("claims · workflow · rules<br/>users · evidence")]
        LEDGER[("Append-only audit chain<br/>+ HMAC-signed head")]
    end

    LLM["OpenAI-compatible LLM<br/>(optional, mock offline)"]

    UI --> AUTH --> NORM --> RULES --> CONF --> AI
    AI -.-> LLM
    AUTHOR -.-> LLM
    CONF --> HITL
    UI --> HITL
    UI --> RAG
    UI --> AUTHOR
    AUTHOR --> RULES
    RULES --> SQL
    RAG --> SQL
    HITL --> SQL
    RULES --> LEDGER
    AI --> LEDGER
    HITL --> LEDGER
    AUTHOR --> LEDGER
```

### End-to-end claim journey

```mermaid
sequenceDiagram
    autonumber
    actor R as Reviewer
    participant UI as React UI
    participant API as FastAPI
    participant N as Normaliser
    participant E as Rule engine
    participant X as AI explainer
    participant A as Audit log

    R->>UI: Upload FHIR / CSV / JSONL package
    UI->>API: POST /ingest/{fhir|csv|jsonl}
    API->>N: Parse + normalise
    N-->>API: Claims + rejected records (with reasons)
    API->>E: Evaluate R001-R015
    E-->>API: Findings (status, severity, evidence, confidence)
    API->>A: claim_evaluated (hash-chained)
    R->>UI: Open a FAIL / UNABLE_TO_ASSESS finding
    UI->>API: POST /explanations
    API->>X: Finding only (minimised, no free text)
    X-->>API: Explanation (validated) or fallback
    API->>A: explanation event (hash, no text)
    R->>UI: Approve / reject / request info / override
    UI->>API: POST /claims/{id}/workflow/decision
    API->>E: Re-check blocking high-severity findings
    API->>A: reviewer decision (reason hashed)
    API-->>UI: New workflow state + audit index
```

More: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/DATA_FLOW.md](docs/DATA_FLOW.md).

---

## Phase 1: Core MVP

### 1. Data ingestion & normalisation 

- Accepts **FHIR R4 bundles** (JSON), **CSV packages** (claims, lines, coverage, authorizations, attachments) and **normalised JSONL**.
- Every input is mapped to one internal claim shape (`backend/schemas/`); malformed records are rejected with a reason instead of crashing the batch.
- Round trip: claims can be exported back to FHIR (`POST /fhir/export`).

Code: `backend/src/normalisation/`, `backend/src/api_app/services.py` · Docs: [docs/INGESTION.md](docs/INGESTION.md)

```mermaid
flowchart LR
    F["FHIR R4 bundle"] --> FA["fhir_adapter.py"]
    C["CSV package<br/>claims · lines · coverage<br/>authorizations · attachments"] --> CJ["csv_to_jsonl.py"]
    J["JSONL"] --> SS
    FA --> SS["schema_subset.py<br/>validate shape"]
    CJ --> SS
    SS -->|valid| OK["Normalised claim"]
    SS -->|invalid| REJ["Rejected record + reason"]
```

### 2. Deterministic & AI rule engine 

- 15 payer rules (R001-R015): missing fields, inconsistent dates, duplicates, coverage, authorization, unsupported codes, and more.
- **Rules are data, not code**: each one is a JSON spec run by a small interpreter, so a rule can be added or changed without a deployment.
- Five statuses: `PASS`, `FAIL`, `UNABLE_TO_ASSESS`, `NOT_APPLICABLE`, `NOT_IMPLEMENTED`.

Code: `backend/src/rule_engine/` · Docs: [docs/RULES_CATALOGUE.md](docs/RULES_CATALOGUE.md), [docs/RULE_ENGINE.md](docs/RULE_ENGINE.md)

### 3. Explainability & structured output 

Each finding is machine-readable JSON: claim ID, rule ID, status, severity, evidence paths and values, affected lines, confidence, and a suggested corrective action. The AI layer adds a plain-language explanation that is **checked against the evidence** before it is shown.

Docs: [docs/FINDINGS_SCHEMA.md](docs/FINDINGS_SCHEMA.md), [docs/AI_GUARDS.md](docs/AI_GUARDS.md)

### 4. Audit log engine 

An append-only PostgreSQL table where every event stores the SHA-256 of the previous one; database triggers refuse edits, deletions and any event that does not extend the chain. Evaluations, AI explanations, reviewer decisions, rule changes and evidence uploads are all recorded. `GET /audit/verify` checks the whole chain.

Code: `backend/src/audit/` · Docs: [docs/AUDIT_LOG.md](docs/AUDIT_LOG.md)

---

## Phase 2: Integration and testing

### 1. Detection quality & benchmark performance 

The rule engine is scored per (claim, rule) pair against the gold labels with `src/evaluate.py`. A `FAIL` is the positive class.

| Split | Claims | Pairs scored | Precision | Recall | Issue F1 | Macro F1 | False-alarm rate | Status accuracy |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Validation | 150 | 2,250 | 1.00 | 1.00 | **1.00** | **1.00** (15 of 15 rules) | **0.00** | 1.00 |
| Development | 400 | 6,000 | 1.00 | 1.00 | **1.00** | **1.00** (15 of 15 rules) | **0.00** | 1.00 |
| Stress | 52 (50 labelled) | 750 | 1.00 | 1.00 | **1.00** | **1.00** (6 of 15 rules) | **0.00** | 1.00 |

- **Macro F1 is the mean of the per-rule F1 scores.** Every rule has expected failures in validation and development, so their macro F1 covers all 15 rules. The stress labels contain failures for only 6 rules; the other 9 have nothing to detect there and are left out of the stress average (stress still checks them for false alarms and exact status).
- **No valid claim is flagged** (0 false positives on 8,538 non-issue pairs), and no missed or false abstentions.
- **Latency**: median **0.92 ms** per claim for all 15 rules (p95 2.10 ms, in-process, validation split, Docker image).
- Full report: [docs/EVALUATION_REPORT.md](docs/EVALUATION_REPORT.md).
- The same metrics are live in the UI (**Analytics** page) through `GET /api/v1/quality/{split}`, which scores the current engine, including rules added at runtime.
- The rule-authoring agent has its own reliability benchmark (`src/run_rule_benchmark.py`): it drafts ~35 rules from English text and checks each draft against the reference behaviour ([docs/RULE_ENGINE.md §6](docs/RULE_ENGINE.md)).

Reproduce:

```bash
cd backend
python src/run_baseline.py --input data/validation/claims.jsonl --output outputs/predictions.jsonl
python src/evaluate.py --gold data/validation/expected_results.jsonl --pred outputs/predictions.jsonl --claims data/validation/claims.jsonl --output outputs/eval_validation.json
```

### 2. Human-in-the-loop & escalation logic 

Every `FAIL` or `UNABLE_TO_ASSESS` finding sets `requires_human_review`. On top of that, each finding gets **escalation reasons** and a **review priority** (severity × status × number of affected lines), so the riskiest claims come first. The Claims icon in the dock counts the claims that need a reviewer.

```mermaid
flowchart TD
    F["Rule finding"] --> S{"Status?"}
    S -->|PASS / NOT_APPLICABLE| NOREV["No review needed"]
    S -->|FAIL / UNABLE_TO_ASSESS| REV["requires_human_review = true"]
    REV --> CHK{"Escalation checks"}
    CHK -->|"severity high / critical"| E1["high_severity"]
    CHK -->|"no evidence"| E2["no_evidence"]
    CHK -->|"evidence completeness < 0.5"| E3["low_evidence_completeness"]
    CHK -->|"AI reply refused"| E4["ai_explanation_failed"]
    CHK -->|"grounding < 0.5"| E5["weak_grounding"]
    CHK -->|"text contradicts status"| E6["explanation_contradicts_status"]
    E1 & E2 & E3 & E4 & E5 & E6 --> Q["Claims needing review<br/>sorted by review_priority"]
```

On each finding the reviewer makes a call: **Confirm** in one click, or **Dismiss** by choosing what the rule should have said and why (one of six reason categories). No comment has to be typed: the recorded reason is written from those choices, so every decision still carries a reason, stored in the audit chain as a hash. These calls also feed the [active learning loop](#-active-learning-feedback-loop-from-human-overrides).

The claim then follows a persisted workflow. Each step needs a signed-in reviewer and is written to the audit chain. Rejecting a claim, requesting information and editing it still ask for a written reason or justification (stored as a hash).

```mermaid
stateDiagram-v2
    [*] --> PENDING_REVIEW: claim evaluated
    PENDING_REVIEW --> READY_TO_SUBMIT: approve (blocked while a high-severity FAIL remains)
    PENDING_REVIEW --> REJECTED: reject with reason
    PENDING_REVIEW --> WAITING_FOR_INFORMATION: request information
    WAITING_FOR_INFORMATION --> INFORMATION_RECEIVED: record response
    WAITING_FOR_INFORMATION --> REJECTED: reject
    INFORMATION_RECEIVED --> PENDING_REVIEW: re-evaluate rules
    INFORMATION_RECEIVED --> REJECTED: reject
    PENDING_REVIEW --> PENDING_REVIEW: manual override (edit + justification) then revalidate
    READY_TO_SUBMIT --> PENDING_REVIEW: undo approval
    REJECTED --> PENDING_REVIEW: undo
```

- **Manual overrides**: a reviewer can correct claim values with a justification; the claim ID is immutable and the rules must be re-run before approval.
- **Approval guard**: approval re-runs the current rules and is refused while a mandatory high-severity finding fails.
- **Feedback logging**: decisions, overrides, information requests and responses are kept in the claim's history and in the audit log.

Code: `backend/src/api_app/services.py` (review workflow), `backend/src/AI_agent/confidence.py` · UI: **Claims** and **Claim Review** pages.

### 3. Privacy, security & safety guards 

```mermaid
flowchart LR
    U["User"] -->|"email + password<br/>(scrypt hash)"| LOGIN["Sign-in"]
    LOGIN --> TOK["Session token<br/>(server keeps SHA-256 only)"]
    TOK --> RBAC{"Role check"}
    RBAC -->|auditor| RO["Read only"]
    RBAC -->|reviewer| RV["Ingest · evaluate · review · evidence"]
    RBAC -->|admin| AD["+ rules · reference data · accounts"]
    RV --> MIN["Data minimisation<br/>finding only to the LLM"]
    MIN --> LLM["LLM"]
    LLM --> G["Output guards<br/>no clinical advice · no invented values<br/>valid JSON · status not contradicted"]
    G -->|refused| FB["Deterministic fallback"]
    G -->|ok| OUT["Explanation shown"]
```

| Area | What we do |
|---|---|
| Access control | Every `/api` route needs a sign-in; three roles with least privilege (auditor read-only, reviewer, administrator). All 60+ routes were checked for each role. |
| Accounts | No self sign-up: an administrator creates the account or sends a one-time email invitation (the invitee sets their own password). Salted scrypt passwords; the server stores only a hash of the session token. Lockout is per account *and* client address, so nobody can lock someone else out. Identity in the audit log always comes from the sign-in, never a client header. |
| Database | PostgreSQL with two logins: the API's login cannot alter tables or rewrite the audit log. During a database outage, claims and evidence stay readable from a local cache and every change is refused (`503`). |
| Data minimisation | The LLM receives the finding, not the full clinical record. Audit events store hashes of free text (reasons, explanations), and API responses use per-event allowlists. |
| Prompt / AI guards | Clinical advice, invented values, malformed JSON and contradictions of the rule status are refused and replaced by a deterministic fallback. PDF text used as evidence is sanitised and flagged for injection attempts. |
| Malformed FHIR | Bad records are rejected with a reason; the rest of the batch continues. |
| Error handling | Typed API errors (`401`, `403`, `409 invalid_transition`, `422`, `503`) with readable messages, no stack traces to the client. |

Docs: [docs/AI_GUARDS.md](docs/AI_GUARDS.md), [docs/AUDIT_LOG.md](docs/AUDIT_LOG.md) (threat model), [docs/CHANGELOG.md](docs/CHANGELOG.md) (access control and accounts).

### Phase 2 deliverables

| Deliverable | Where |
|---|---|
| Test evaluation report (detection metrics, F1, false-positive rate, latency, limitations) | [docs/EVALUATION_REPORT.md](docs/EVALUATION_REPORT.md), live **Analytics** page |
| Privacy & security note (threat model, access control, encryption and keys, auditability, OWASP mapping) | [docs/SECURITY_NOTE.md](docs/SECURITY_NOTE.md), with details in [docs/AUDIT_LOG.md](docs/AUDIT_LOG.md), [docs/AI_GUARDS.md](docs/AI_GUARDS.md) and [docs/DEPLOYMENT_SECURITY.md](docs/DEPLOYMENT_SECURITY.md); attack tests in [backend/tests/security](backend/tests/security/README.md) |
| Automated tests | 766 backend tests in `backend/tests/`, run against PostgreSQL (no real model calls); CI on every push |

---

## Bonus features

### ✅ Multi-format attachment parsing (OCR / RAG for PDF clinical notes)

When a reviewer opens a `FAIL` or `UNABLE_TO_ASSESS` finding, the inspector searches **that claim's own** attached PDFs and shows the most relevant passages with factual signals: patient match, service-date relation, identifiers found, a status hint (approved / denied / final) and a prompt-injection flag. Retrieval **never changes** a rule result, severity or score, and works offline.

```mermaid
flowchart LR
    PDF["Claim PDF"] --> EX["Text extraction<br/>pypdf"]
    EX -->|"scanned page"| OCR["OCR<br/>(optional Tesseract)"]
    EX --> CH["Chunk + sanitise"]
    OCR --> CH
    CH --> ST[("evidence.sqlite3")]
    FND["Finding + claim"] --> QRY["Query from rule evidence<br/>IDs · dates · codes"]
    QRY --> RANK["BM25 + identifier / date boosts<br/>(optional embedding re-rank)"]
    ST --> RANK
    RANK --> SIG["Signals: patient match, date relation,<br/>status hint, injection flag"]
    SIG --> UIP["Supporting passages in the UI"]
```

- Attach PDFs on the claim page (**Documents** panel) or via `POST /api/v1/claims/{claim_id}/documents`; search with `POST /api/v1/claims/evidence`.
- Six demo PDFs cover the tricky cases (authorization letter, draft vs final, wrong patient, prompt injection, scanned image, unrelated note): `python src/load_demo_documents.py`.

Docs: [docs/EVIDENCE_RAG.md](docs/EVIDENCE_RAG.md)

### ✅ Dynamic payer-rule management GUI / API

Administrators write a new rule **in plain English** on the **Rules** page. A drafting agent turns it into a JSON spec, and plain code checks it against an independent reading and generated edge cases before it can run. Rules can be activated, revised and deactivated at runtime, with every change audited.

```mermaid
flowchart LR
    A["Admin writes rule<br/>in English"] --> D["Drafting agent<br/>JSON spec"]
    D --> C["Code checks<br/>edge cases · independent reading"]
    C -->|"missing data?"| Q["Questions to the author"]
    Q --> D
    C --> RB["Readback for confirmation"]
    RB -->|confirm| ACT["Active rule<br/>(audited)"]
    RB -->|correct| D
```

API: `/api/v1/rules`, `/api/v1/rules/drafts/*` (admin only). Docs: [docs/RULE_PIPELINE.md](docs/RULE_PIPELINE.md), [docs/RULE_ENGINE.md](docs/RULE_ENGINE.md)

### ✅ Cryptographic / local ledger audit log security

- SHA-256 hash chain over canonical JSON (index, timestamp, event, claim, actor, payload, previous hash).
- **HMAC-SHA-256 signed head** (`audit.anchors`), made with a key that never enters the database, detects truncation and full chain rebuilds that a plain chain cannot.
- Append-only tables enforced by database triggers (even for the owner), a trigger that refuses forks, a full re-check before each append, and events committed in the same transaction as the head that covers them; a mismatch blocks writes instead of silently repairing.
- The **Audit Trail** page shows the verification state and never shows "Verified" without a trusted checkpoint.

Docs: [docs/AUDIT_LOG.md](docs/AUDIT_LOG.md)

### ✅ Real-time async streaming

Pages update as others work, without polling: one WebSocket per tab (an SSE stream for clients that
cannot open one), fed by PostgreSQL. **Rules decide, AI explains, humans approve** still holds: the
channel only *announces* changes; every detail is fetched over the authenticated REST API.

- **Background jobs:** uploads and "explain all open findings" run as jobs (`202` + `Location`) with
  live per-claim progress; they survive a reload, and a restart marks an interrupted job `failed`.
- **Fallback first, then the upgrade:** each finding's deterministic explanation is announced at
  once; the model's explanation replaces it only after the guards pass (shown as Fallback / AI-validated).
- **Live review:** the queue updates in place in priority order; Claim review follows changes
  made elsewhere and shows who else has the claim open (advisory: the server's `409` still decides).
- **Rule drafting** streams each state, turn and check to the administrator.
- **Audit tail:** new audit entries slide in on the Audit Trail, and a chain check run anywhere
  updates its verification state (never "Verified" without the trusted checkpoint).
- **Header status:** Live / Reconnecting / Paused (database outage); pages poll whenever not Live.
- **Streaming validation for integrations:** `WebSocket /api/v1/ws/validate` returns each rule's
  result as it completes, then a summary; audited like `POST /claims/evaluate`.

```mermaid
flowchart LR
    subgraph Producers["Producers (in the API, same transaction as the change)"]
        ING["Uploads / jobs<br/>job.*, claim.ingested"]
        WF["Workflow<br/>workflow.changed"]
        EXP["Explanations<br/>explanation.stage"]
        DR["Rule drafting<br/>draft.*"]
        PR["Presence<br/>presence.changed"]
        AU["Audit log<br/>audit.* (own thread)"]
    end
    OUT[("PostgreSQL<br/>app.realtime_events<br/>(outbox: ids and counts only)")]
    HUB["Realtime hub (one per API process)<br/>LISTEN cg_realtime, topics x roles,<br/>replay, limits, outage state"]
    subgraph Clients
        WS["Browser tab<br/>WebSocket /api/v1/ws<br/>(single-use ticket, Origin check)"]
        SSE["Other clients<br/>SSE /api/v1/events/stream"]
    end
    REST["Authenticated REST<br/>(details: names, text, results)"]
    ING & WF & EXP & DR & PR & AU -->|"insert + pg_notify"| OUT
    OUT -->|"notify, then read new rows"| HUB
    HUB -->|"events the role may see"| WS
    HUB --> SSE
    WS -.->|"refetch what changed"| REST
```

Events carry ids, statuses, counts and hashes only, checked by schema before they are stored; a
test runs every producer and scans every event for personal data, text and secrets. Try it:
`python src/realtime_demo_check.py` from `backend/` (a headless scenario, PASS/FAIL per step), or
`python src/ws_demo.py` against a running server. Docs: [docs/REALTIME.md](docs/REALTIME.md)



### ✅ Active learning feedback loop from human overrides

Reviewers' calls on findings teach the system. When several reviewers keep dismissing the same
rule's finding for the same reason, ClaimGuard proposes a better version of that rule; when an edit
to a claim keeps resolving the same finding, it tells the next reviewer which field usually fixes
it. Nothing changes on its own: **rules decide, AI explains, humans approve.**

```mermaid
flowchart LR
    R["Reviewer: Confirm, or Dismiss<br/>should have said + why"] --> A[("Audit log (first)")]
    A --> F[("learning_feedback")]
    F --> S["Per rule revision: min claims,<br/>2+ reviewers, Wilson lower bound"]
    S -->|"the rule's problem"| P["Proposal"]
    P -->|"implementation mismatch"| D["Revision drafted at once<br/>(rule authoring checks + comparison)"]
    P -->|"too strict / missing exception"| T["Administrator writes new text"] --> D
    D --> C{"Administrator confirms?"}
    C -->|yes| L["New audited rule revision"]
    C -->|no| X["Rejected, recorded"]
    S -->|"the data's problem"| H["No rule change"]
    O["Edit that turned FAIL into PASS,<br/>then approved"] --> FP[("Fix patterns: field paths only")]
```

- **Your call** on each finding (Claim review): *Confirm finding* in one click, or *Dismiss…* with
  what the rule should have said and why (six reason categories: the rule's implementation, too
  strict, a missing exception, the claim's data, reference data, other).
- **Proposals** open only with enough claims, from two or more reviewers, above a 95% Wilson lower
  bound, on the rule's running revision. An implementation mismatch is redrafted at once through
  rule authoring with the disputed claims (redacted) as examples; the 15 official rules only ever
  get a new implementation, never new text. An administrator confirms or rejects in
  **System admin › Rules › Suggestions from reviewers**.
- **Often fixed by**: edits that resolved a finding are counted as field paths (no values) and
  shown in the finding note; clicking one opens that field's edit.
- **Analytics › Rule learning**: agreement per rule and per revision, the last 30 days, why
  findings were dismissed (the rule's problem vs the data's), proposals by state, what a confirmed
  revision changed (before → after), and the most common fixes.
- **Blobby, the copilot**: on an account's first sign-in it gives a short welcome tour of the
  main screens ([docs/ONBOARDING.md](docs/ONBOARDING.md)); afterwards it says what the system learned on each page (proposals for
  administrators, dismissal patterns on the claim's rules, the claims to review first because
  their results are least certain), each with one button. It never acts by itself.
- Every threshold and weight is a setting; no rule ids in code. Live `learning.proposal` events
  carry ids and states only.

Code: `backend/src/learning/`, `backend/src/api_app/learning_routes.py`, migration
`0014_learning_loop.sql` · Try it: `python src/learning_demo.py --check` (headless) or
`--live` (seeds demo reviews) · Docs: [docs/LEARNING.md](docs/LEARNING.md)

---

## Installation and run

### Tech stack

Python 3.12+, FastAPI, Pydantic, Uvicorn, PostgreSQL 16 (psycopg 3), OpenAI-compatible client (works with NVIDIA NIM / OpenAI), pypdf · React, TypeScript, Vite · Docker Compose.

### With Docker (recommended)

See [Quick start](#quick-start). `docker compose up --build` starts PostgreSQL, the API (http://localhost:8000, docs at `/docs`) and the web app (http://localhost:8443). On first start the API creates the tables, its database login, the audit chain and the first administrator. `docker compose down -v` deletes all data.

### Without Docker

Prerequisites: Python 3.12+, Node.js 20+, and a PostgreSQL 16 server (the repository's `backend/docker-compose.db.yml` starts one). The full sequence, with Windows PowerShell commands, is in [docs/RUNNING.md](docs/RUNNING.md); in short:

```bash
cd backend
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt                   # the app's requirements plus test tools
cp .env.example .env                                  # set the passwords and keys (see docs/RUNNING.md)
docker compose -f docker-compose.db.yml up -d --wait
PYTHONPATH=src python -m db.migrate                   # then create the cg_app login (docs/RUNNING.md, step 3c)
python src/create_user.py --email admin@example.org --name "Admin"
python src/api.py
```

```bash
cd frontend
npm ci
npm run dev                                           # http://localhost:8443
```

Without `OPENAI_API_KEY` the explanation layer uses the deterministic mock provider, so everything works offline.

<details>
<summary><code>backend/.env</code> variables</summary>

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL URL of the application login (`cg_app`). Required |
| `MIGRATION_DATABASE_URL` | PostgreSQL URL of the schema owner, used only by `python -m db.migrate` and admin tools |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_PORT` | Settings for the local database container |
| `CLAIMGUARD_AUDIT_CHECKPOINT_KEY` | HMAC key for the audit chain's signed head: random, at least 32 bytes as base64 or hex (a phrase is refused); required. See [docs/AUDIT_LOG.md](docs/AUDIT_LOG.md) |
| `CLAIMGUARD_MASTER_KEY` | Encryption at rest, keyed hashes, audit epoch stamps and backups: random, at least 32 bytes. Back it up first: [docs/DEPLOYMENT_SECURITY.md](docs/DEPLOYMENT_SECURITY.md) |
| `CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE` | `true` only for the very first start on an empty audit chain |
| `INVITATION_OUTBOX_KEY` | Encrypts invitation links until they are emailed (Fernet key) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, `SMTP_USERNAME`, `SMTP_PASSWORD` | Email delivery for invitations |
| `FRONTEND_BASE_URL` | Where invitation links point (default `http://localhost:8443`) |
| `CLAIMGUARD_CACHE_REFRESH_SECONDS` | How often the outage read cache is refreshed (default 60) |
| `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL` | LLM provider (optional) |
| `CLAIMGUARD_CORS_ORIGINS` | Comma-separated allowed origins (also the WebSocket's Origin check) |
| `CLAIMGUARD_REALTIME_*`, `CLAIMGUARD_JOBS_*`, `CLAIMGUARD_JOB_*`, `CLAIMGUARD_PRESENCE_TTL_SECONDS` | Live updates, background jobs and presence (all optional): [docs/REALTIME.md](docs/REALTIME.md#limits) |
| `CLAIMGUARD_AUTH_TOKENS` | Optional break-glass Bearer tokens: JSON object of token (16+ characters) to `{actor, role}` |
| `RULE_DRAFTER_MODEL`, `RULE_ORACLE_MODEL` | Models for rule drafting and the independent reading (default `OPENAI_MODEL`) |
| `RULE_REQUIRE_AUTHOR_CONFIRMATION` | `true` (default): a checked rule waits for the author to confirm its readback |
| `RULE_DRAFTS_PER_HOUR` | Rate limit on rule drafts (default 20) |
| `EVIDENCE_EMBEDDINGS`, `EVIDENCE_EMBEDDING_MODEL` | Optional embedding re-ranking of evidence passages |

</details>

Optional OCR for scanned PDFs: `pip install pytesseract pdf2image` (or `pymupdf`) plus the Tesseract binary. Without it, scanned pages get an `ocr_unavailable` warning.

#### Frontend

| Page | Purpose |
|---|---|
| Dashboard / Analytics | Workload, workflow states, live detection metrics per split |
| Ingest | Upload FHIR / CSV / JSONL as a background job with live progress, see accepted and rejected records |
| Review Queue | Claims needing review, ordered by priority; updates live; explain all open findings |
| Claim Review | Findings, AI explanation, evidence passages, documents, decisions and overrides |
| Rules | Rule catalogue and plain-English rule authoring (admin) |
| Audit Trail | Event list (new entries arrive live) and chain verification |
| Admin | Users, roles and reference data |

### Command-line tools

Run from `backend/` with the virtual environment active.

```bash
python src/run_baseline.py --input data/development/claims.jsonl --output outputs/predictions.jsonl
python src/evaluate.py --help
python src/run_rule_benchmark.py --set all                    # rule-authoring reliability (uses model calls)
python src/load_demo_documents.py                             # load the six evidence-retrieval demo PDFs
python src/load_demo_documents.py --verify                    # check the six demo scenarios in a scratch database
PYTHONPATH=src python -m db.migrate                           # apply database migrations
PYTHONPATH=src python -m db.import_sqlite                     # move data from an older SQLite install (dry run; add --apply)
PYTHONPATH=src python -m audit.recover_checkpoint --help      # operator recovery for the audit chain's signed head
```

Backups (PowerShell): `scripts/backup.ps1` and `scripts/restore_drill.ps1` (restores into a scratch database and verifies the audit chain).

### Tests

```bash
docker compose --profile test run --rm tests
```

Or against any throwaway PostgreSQL whose database name ends in `_test`:

```bash
cd backend
TEST_DATABASE_URL=postgresql://postgres:testpw@127.0.0.1:55432/claimguard_test python -m pytest -q
```

Each app built by a test gets its own database, dropped at the end of the run. The tests never call a real model (they use scripted ones) and never modify `backend/rules/`. Without `TEST_DATABASE_URL`, the tests that need PostgreSQL are skipped.

### Quick check

```bash
curl http://127.0.0.1:8000/api/v1/health
curl -H "Authorization: Bearer <token>" http://127.0.0.1:8000/api/v1/audit/verify
```

All endpoints: [docs/API_REFERENCE.md](docs/API_REFERENCE.md).

---

## Project structure

```
docker-compose.yml         # the whole app for testers: database, API, web app (+ test profile)
backend/
  src/
    api.py                 # uvicorn launcher
    api_app/               # FastAPI app, routes, schemas, services, accounts, invitations, read cache, security
    db/                    # PostgreSQL connection, migration runner, SQLite import
    normalisation/         # fhir_adapter, csv_to_jsonl, schema_subset
    rule_engine/           # rule language, interpreter, spec store, track record, engine_core
    rule_authoring/        # drafter agent, edge cases, oracle, checks, workflow
    rule_benchmark/        # authoring reliability benchmark (+ run_rule_benchmark.py)
    AI_agent/              # llm_adapter (guards), confidence / escalation, explain_rule_results
    audit/                 # hash-chained audit log (PostgreSQL) + signed head
    evidence_rag/          # PDF extract, OCR, chunk, sanitise, store, query, rank, signals
    review/                # review thresholds
    run_baseline.py, evaluate.py, create_user.py, load_demo_documents.py, ...
  db/migrations/           # SQL schema
  docker/                  # container start-up (migrate, logins, first admin)
  scripts/                 # backup and restore drill
  rules/  schemas/  data/  # rule catalogue, claim schema, datasets (development / validation / stress), demo PDFs
  tests/
frontend/
  src/{api,components,hooks,pages,styles}
docs/                      # documentation; docs/assets holds the design brief
samples/test-pdfs/         # sample PDFs for evidence retrieval
```

---

## Documentation index

| Topic | Document |
|---|---|
| Architecture, data flow | [ARCHITECTURE.md](docs/ARCHITECTURE.md), [DATA_FLOW.md](docs/DATA_FLOW.md) |
| Ingestion | [INGESTION.md](docs/INGESTION.md) |
| Rules | [RULES_CATALOGUE.md](docs/RULES_CATALOGUE.md), [RULE_ENGINE.md](docs/RULE_ENGINE.md), [RULE_PIPELINE.md](docs/RULE_PIPELINE.md) |
| Findings and AI | [FINDINGS_SCHEMA.md](docs/FINDINGS_SCHEMA.md), [AI_GUARDS.md](docs/AI_GUARDS.md) |
| Evidence retrieval | [EVIDENCE_RAG.md](docs/EVIDENCE_RAG.md) |
| Learning from reviewer overrides | [LEARNING.md](docs/LEARNING.md) |
| Blobby's welcome tour (first sign-in) | [ONBOARDING.md](docs/ONBOARDING.md) |
| Known limitations | [LIMITATIONS.md](docs/LIMITATIONS.md) |
| Real-time streaming | [REALTIME.md](docs/REALTIME.md) |
| Audit and security | [AUDIT_LOG.md](docs/AUDIT_LOG.md), [SECURITY_NOTE.md](docs/SECURITY_NOTE.md), [DEPLOYMENT_SECURITY.md](docs/DEPLOYMENT_SECURITY.md), [CHANGELOG.md](docs/CHANGELOG.md) |
| API | [API_REFERENCE.md](docs/API_REFERENCE.md) |
| Running the project | [RUNNING.md](docs/RUNNING.md) |
| Phase 2 reports | [EVALUATION_REPORT.md](docs/EVALUATION_REPORT.md), [SECURITY_NOTE.md](docs/SECURITY_NOTE.md) |
| PostgreSQL, outages, backups | [POSTGRES_SETUP.md](docs/POSTGRES_SETUP.md) |

---


## Team

- Marwen Agrebi
- Aya Gaha
- Ines Mtibaa
- Kmar Ben Ayed
