# ClaimGuard AI : Trustworthy Agentic Copilot for Healthcare Claim Pre-Validation

Challenge **CSTAM-VELODOC** (CSTAM 3.0 x Velodoc)

ClaimGuard AI ingests **synthetic** healthcare claim packages (FHIR R4 JSON, CSV, normalised JSONL), validates them against a fictional payer-rule catalogue (R001-R015), explains each finding with evidence-grounded AI, routes uncertain / high-severity cases to a human reviewer, and records everything in a tamper-evident audit log.

> Synthetic data only. The system never makes clinical decisions or approves payment.

## Phase 1 coverage

| Requirement (points) | Where |
|---|---|
| Data ingestion & normalisation (15) | `backend/src/normalisation/`, `api_app/services.py` -> [docs/INGESTION.md](docs/INGESTION.md) |
| Deterministic & AI rule engine (15) | `backend/src/rule_engine/`, `backend/src/rule_authoring/`, `backend/src/AI_agent/` -> [docs/RULES_CATALOGUE.md](docs/RULES_CATALOGUE.md), [docs/RULE_ENGINE.md](docs/RULE_ENGINE.md) |
| Explainability & structured output (10) | [docs/FINDINGS_SCHEMA.md](docs/FINDINGS_SCHEMA.md) |
| Audit log engine (10) | `backend/src/audit/` -> [docs/AUDIT_LOG.md](docs/AUDIT_LOG.md) |
| Architecture & data flow | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/DATA_FLOW.md](docs/DATA_FLOW.md) |

## Architecture in one picture

```mermaid
flowchart LR
    UI["React reviewer UI"] --> API["FastAPI"]
    API --> NORM["FHIR / CSV / JSONL<br/>normalisation"]
    NORM --> RULES["Deterministic rule engine<br/>R001-R015"]
    RULES --> AI["Grounded AI explanation<br/>validated + fallback"]
    RULES --> AUDIT[("Hash-chained audit log")]
    AI --> AUDIT
    UI -->|"review decision"| AUDIT
```

Key idea: **rules decide, AI explains.** The LLM cannot change a verdict, severity or the human-review flag; invalid output is replaced by a deterministic fallback.

Rules are data, not code: each one is a JSON spec evaluated by the server. New rules are written in English. A drafting agent proposes a spec, and code checks it against an independent reading and generated edge cases before the rule can run ([docs/RULE_ENGINE.md](docs/RULE_ENGINE.md)).

## Tech stack

Python 3.11+, FastAPI, Pydantic, Uvicorn, SQLite, OpenAI-compatible client (works with NVIDIA NIM / OpenAI) - React, TypeScript, Vite.

## Prerequisites

- Python 3.11+
- Node.js 18+ and npm

## Installation and run

### Backend

```bash
cd backend
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install fastapi uvicorn pydantic openai python-dotenv httpx pytest   # or: pip install -r requirements.txt
cp .env.example .env             # optional: add your API key
python src/api.py --host 127.0.0.1 --port 8000
```

API docs: http://127.0.0.1:8000/docs - health: `GET /api/v1/health`.

Without `OPENAI_API_KEY` the explanation layer uses the deterministic mock provider, so everything works offline.

`.env` variables:

| Variable | Purpose |
|---|---|
| `OPENAI_API_KEY` | LLM key (optional) |
| `OPENAI_BASE_URL` | OpenAI-compatible endpoint (e.g. `https://integrate.api.nvidia.com/v1`) |
| `OPENAI_MODEL` | Model name |
| `CLAIMGUARD_AUDIT_LOG` | Audit log path (default `outputs/audit_log.jsonl`) |
| `CLAIMGUARD_CORS_ORIGINS` | Comma-separated allowed origins |
| `CLAIMGUARD_ADMIN_TOKEN` | Admin token (16+ characters) required to change rules or reference data; unset = admin changes disabled |
| `CLAIMGUARD_ENV` | Set to `production` to require reviewer tokens for every workflow action; defaults to local development mode |
| `CLAIMGUARD_REVIEWER_TOKENS` | Optional JSON object mapping reviewer access tokens (16+ characters) to server recorded reviewer names; required in production |
| `RULE_DRAFTER_MODEL`, `RULE_ORACLE_MODEL` | Models for rule drafting and the independent reading (default `OPENAI_MODEL`; use two different models) |
| `RULE_REQUIRE_AUTHOR_CONFIRMATION` | `true` (default): a checked rule waits for the author to confirm its readback |
| `RULE_DRAFTS_PER_HOUR` | Rate limit on rule drafts (default 20) |
| `EVIDENCE_EMBEDDINGS` | `true` re-ranks evidence passages with embeddings (needs `OPENAI_API_KEY`); default off, lexical retrieval only |
| `EVIDENCE_EMBEDDING_MODEL` | Embedding model when `EVIDENCE_EMBEDDINGS=true` (default `text-embedding-3-small`) |

### Frontend

```bash
cd frontend
npm install
echo "VITE_API_BASE_URL=http://127.0.0.1:8000" > .env.local
npm run dev
```

Open http://localhost:5173.

### Command-line tools

```bash
cd backend
python src/run_baseline.py --input data/development/claims.jsonl --output outputs/predictions.jsonl
python src/evaluate.py --help
python src/AI_agent/explain_rule_results.py --input outputs/predictions.jsonl --output outputs/explanations.jsonl
python src/audit/audit.py --log outputs/audit_log.jsonl      # verify audit chain
python src/run_rule_benchmark.py --set all                    # rule-authoring reliability (uses model calls)
python src/load_demo_documents.py                             # load the six evidence-retrieval demo PDFs
python src/load_demo_documents.py --verify                    # check the six demo scenarios end to end (isolated)
```

### Tests

```bash
cd backend
python -m pytest tests          # or: python -m unittest discover -s tests -t .
```

The tests never call a real model (they use scripted ones) and never modify `backend/rules/`.

## Quick check

```bash
curl http://127.0.0.1:8000/api/v1/health
curl http://127.0.0.1:8000/api/v1/audit/verify
```
Then use the **Ingest** page of the UI (all endpoints are in [docs/API_REFERENCE.md](docs/API_REFERENCE.md)).

## Evidence retrieval (RAG)

**Rules decide, AI explains, retrieval helps humans find evidence.** When a reviewer opens a FAIL or
UNABLE_TO_ASSESS finding, the inspector searches that claim's own attached PDFs (and the claim's inline
attachment text) and shows the most relevant passages with deterministic consistency signals: patient match,
service-date relation, identifiers found, a status hint (approved / denied / final...) and an injection flag.
It never changes a rule status, severity, `requires_human_review` or any score, and it works offline:
lexical BM25 with identifier and date boosts is the baseline, embeddings are an optional re-ranker.

- Attach PDFs on the claim page (**Documents** panel) or via `POST /api/v1/claims/{claim_id}/documents`.
- Search runs on demand: `POST /api/v1/claims/evidence` with `{claim, rule_id}`; the finding is recomputed server-side.
- Install: `pypdf` (in `requirements.txt`). Optional OCR for scanned PDFs: `pip install pytesseract pdf2image`
  (or `pymupdf`) plus the Tesseract binary; without it, scanned pages get an `ocr_unavailable` warning.
  Dev-only, to regenerate the demo PDFs: `pip install reportlab`, then `python src/load_demo_documents.py --generate`.
- Demo: `python src/load_demo_documents.py`, then open the claims listed in `backend/data/demo_documents/manifest.json`.

Details, privacy model and the demo script: [docs/EVIDENCE_RAG.md](docs/EVIDENCE_RAG.md).

## Project structure

```
backend/
  src/
    api.py                 # uvicorn launcher
    api_app/               # FastAPI app, routes, schemas, services
    normalisation/         # fhir_adapter, csv_to_jsonl, schema_subset
    rule_engine/           # rule language, checks, interpreter, spec store, engine_core
    rule_authoring/        # drafter agent, edge cases, oracle, checks, workflow
    rule_benchmark/        # authoring reliability benchmark (+ run_rule_benchmark.py)
    AI_agent/              # llm_adapter, confidence, explain_rule_results
    audit/                 # hash-chained audit log
    evidence_rag/          # supporting-evidence retrieval: PDF extract, chunk, store, query, rank, signals
    run_baseline.py, evaluate.py, make_review.py
  rules/  schemas/  data/  # rule catalogue + reference_specs.json, claim schema, datasets, demo_documents/
  outputs/                 # runtime state: rules.sqlite3 (rule specs, drafts), audit log, ingestion, evidence.sqlite3
  tests/
frontend/
  src/{api,components,hooks,pages}
docs/
```

## Known limitations (Phase 1)

- Rules are deterministic only; AI explains but does not detect.
- Confidence scores are heuristic, not calibrated.
- In local development, reviewer actions are recorded as `Local Reviewer` without a token. In production, set `CLAIMGUARD_ENV=production` and configure `CLAIMGUARD_REVIEWER_TOKENS` (for example `{"long-random-token-value":"Reviewer One"}`); the server maps the token to the audit identity. This is a lightweight token map, not SSO or full RBAC. Protect the API and issue individual tokens through a proper identity service before production use. Rule and reference-data changes use a separate shared admin token.
- Physician messaging, delivery, physician authentication, and reviewer notifications are not configured. A request is persisted with `delivery_status=recorded_not_sent` and moves the workflow to `WAITING_FOR_INFORMATION`; the UI clearly tells the reviewer it was not sent. A reviewer can record a response that actually arrived through an external channel. That record moves the claim to `INFORMATION_RECEIVED`, displays it in the review screen, and requires an explicit deterministic re-evaluation before the claim returns to `PENDING_REVIEW`. The sender reference is reviewer supplied and is not externally verified. Attachment upload is not supported.
- Workflow categories are persisted independently from rule results: `PENDING_REVIEW` (Needs review), `READY_TO_SUBMIT`, `REJECTED`, `WAITING_FOR_INFORMATION`, and `INFORMATION_RECEIVED`. Legacy `REVALIDATION_REQUIRED` records are displayed as `PENDING_REVIEW`.
- Audit chain is tamper-evident, not tamper-proof.
- Evidence retrieval is lexical by default: it finds exact identifiers and dates well and paraphrases poorly. Status hints
  are keyword hints near an identifier, not verdicts. OCR is optional and only as good as the scan. Retrieved text is
  unverified and never feeds rule results or confidence.

## Team

-Marwen Agrebi
-Aya Gaha
-Ines Mtibaa
-Kmar Ben Ayed
