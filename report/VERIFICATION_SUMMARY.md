# Technical verification summary: ClaimGuard technical report

Written 31 October 2026, against branch `learning-loop` at commit `455cdcc`.

## Files

| File | What it is |
|---|---|
| `ClaimGuard_Technical_Report.tex` | LaTeX source, IEEEtran `peerreview` template. Diagrams are TikZ and pgfplots inside the file |
| `ClaimGuard_Technical_Report.pdf` | Compiled report, 19 pages |
| `VERIFICATION_SUMMARY.md` | This file |

The bibliography is hand-made (`thebibliography`), as in the supplied template, so there is no `references.bib`. Screenshots are read from `../demo-assets/screenshots/`.

**Compilation.** The report compiles with MiKTeX `pdflatex` (run twice, or `latexmk -pdf`): 0 errors, 0 undefined references, 1 overfull box (4 pt, inside a code listing).

## What was inspected

- **Docs:** the README and all of `docs/` (evaluation, limitations, rule engine and pipeline, findings schema, AI guards, audit, security).
- **Backend code:**
  - ingestion: `normalisation/`
  - rules: `rule_engine/` (engine_core, interpreter, track_record)
  - AI: `AI_agent/llm_adapter.py`, `AI_agent/confidence.py`
  - evidence: `evidence_rag/` (extract, chunk, retrieve, sanitize)
  - learning: `learning/service.py`
  - audit: `audit/` (chain, checkpoint, epochs)
  - API: `api_app/services.py` (workflow), `schemas.py`, `accounts.py`, `security.py`
  - database: migration `0001` (audit triggers)
- **Configuration:** `.env.example` and `compose.env`, where the model ids were read.
- **Evidence:** benchmark outputs in `backend/outputs/`, the Git history (113 commits, 12 branches), the screenshots, and the challenge handbook (pages 1–6).

## Confirmed implemented, with code read and tests present

- Ingestion of FHIR R4, CSV and JSONL, with malformed records quarantined.
- 15 rules stored as data, five statuses, and confidence from each rule's track record (Wilson lower bound).
- Structured findings.
- Explanations that are checked by guards, with a deterministic fallback.
- Escalation and review priority.
- The review workflow, its approval guard, and overrides.
- An audit log built as a SHA-256 hash chain, with database triggers, an HMAC checkpoint and Ed25519 epoch stamps.
- Accounts, roles and scrypt password hashing.
- PDF evidence retrieval: text layer and BM25.
- AI rule drafting with checks and administrator confirmation.
- The learning loop.
- Realtime updates.

## Partial, optional or not done

- **OCR:** an optional dependency, not installed by default.
- **Embedding re-ranking:** optional and never evaluated.
- **Field encryption:** off by default.
- **AI-drafted official rules:** which version runs depends on the rule database.
  - A fresh install runs the hand-written reference specs.
  - The team's local `backend/outputs/rules.sqlite3` (last modified 20 Oct) runs 13 AI-drafted revisions, all drafted by Nemotron 3 Super. R009 and R010 still run the reference specs.
  - Scored on 31 Oct, that set also gives F1 = 1.00 and status accuracy 1.00 on all three splits.
  - The PostgreSQL database could not be checked, because Docker was off.
- **Learning loop:** barely used yet.
- **Not done:**
  - Evaluation on the 200 claims the mentor holds back.
  - Frontend tests.
  - Measurement of explanation quality and of retrieval quality.
  - A usability study.
  - Production deployment.
  - Any regulatory assessment.

## Test results actually found

- **Detection metrics reproduced independently** with `run_baseline.py` and `evaluate.py` on validation, development and stress. All three splits gave TP/FP/FN/TN counts identical to `docs/EVALUATION_REPORT.md` (F1 = 1.00, false-alarm rate = 0).
- **pytest, run locally without PostgreSQL** (Docker was not running): 767 tests collected, 362 passed, 405 skipped (they need PostgreSQL), 0 failed.
- **Not re-run:**
  - The full PostgreSQL suite, so it is not verified here.
  - CI status: `gh` is not installed, so it could not be checked.
  - Latency: the report quotes the team's measurement from 20 October.
- **Drafting benchmarks:** taken from `backend/outputs/*.json` (10–11 Oct). These files do not record which model produced them, and the report says so.

## Research behind the model choice

- **Official model cards:** Hugging Face pages for Llama-3.2-11B-Vision-Instruct and NVIDIA-Nemotron-3-Super-120B-A12B-BF16.
- **NVIDIA API Catalog pages for both models.** The Llama page lists structured output as "Not supported". The Nemotron page says the trial service is governed by the NVIDIA API Trial Terms.
- **No official rate-limit figures were found** for the free tier, so the report gives none.
- **Papers cited for the main ideas:** RAG (Lewis et al., 2020), indirect prompt injection (Greshake et al., 2023), the Nemotron 3 family paper (arXiv:2512.20856), and the Llama 3 herd paper.

## Second pass: claims checked against the code (31 Oct)

**Confirmed in the code:**
- Envelope keys, reject codes, FHIR resources, and the CSV numeric columns.
- `MAX_OPERATIONS`, the Wilson z = 1.959964, and the 0.40 cap on UNABLE_TO_ASSESS.
- The explanation call settings: temperature 0, JSON mode, 20 s timeout, call cap. Rule text and notes are never sent, and identifiers are pseudonymised.
- The escalation reasons, the 0.5 thresholds and the priority formula.
- The BM25 settings (k1 = 1.5, b = 0.75, boosts 8 and 4, top 5), 150/25-word chunks, the 20-character scanned-page test, the 3 MB upload limit and the six demo PDFs.
- That retrieved passages are never sent to the model.
- The four finding actions and six dismissal reasons, the workflow transitions, the approval guard, the claim and rules hashes on approval, and that the claim ID cannot be overridden.
- The audit hash fields, triggers, advisory lock, anchors table, 100-event stamps and `/audit/verify`.
- Session token stored as SHA-256, the 30-minute idle timeout, and row-level security in 0004.
- The learning thresholds (5 claims, 2 reviewers, 0.3), the drafting gate (0.95 / 0.98) and the 20 drafts per hour.
- Per-rule failure counts on every split, and the rule severities.
- Python 3.12 in the image, and the frontend package versions.

**Fixed in the report:**
1. PDF parsing runs in a separate child process with time, memory and CPU limits and its sockets disabled. The report had said it runs inside the API process.
2. The audit event for an explanation stores the model name, a keyed hash of the *finding*, the fallback flag and the quality assessment. It does not store a hash of the explanation text.
3. The dock pages are Overview, Claims, Runs, Audit Trail, Ingest Data, Policy & Rules, System Admin and Analytics. There is no separate Review queue page; Claims opens on the claims that need review.
4. Field encryption uses AES-256-GCM with a per-record key. Fernet is used only for invitation links.
5. `/ingest/{fhir|csv|jsonl}` answer synchronously. The background job (`202` + `Location`) is `POST /ingest/jobs`.
6. On a fresh install the hand-written rules run, but the team's local database runs 13 AI-drafted rules (see above).

**Where the project's own docs are out of date:**
- The README's frontend table still lists a "Review Queue" page.
- `LIMITATIONS.md` says the PDF network block is "not by a separate isolated worker", but a child process exists now; what's missing is container-level isolation.
- `.claude/CLAUDE.md` says 518 tests; there are 767 now.

## Third pass: checks on the live Docker stack (31 Oct)

**Live rules.** The live PostgreSQL database runs all 15 rules from the hand-written reference specs (revision 1, origin `reference`). The AI-drafted rules exist only in the old local SQLite file. The report says so.

**Full test suite against PostgreSQL** (`docker compose --profile test run --rm --build tests`): 759 passed, 8 skipped, 0 failed, 637 subtests, 4 min 18 s. The 8 skips are tests that need files outside `backend/`, which the test image doesn't contain.

**Latency**, re-measured in the backend container with the same method as before: median 0.57–0.66 ms per claim, p95 1.14–1.34 ms. That is faster than the 20 Oct figures; both are now in the report.

**Encryption at rest:** on in the Docker deployment, because the secrets service generates a master key. It is off only in a manual setup. The report previously said "off by default"; this is fixed.

**Explanation timeout:** 40 s when a reviewer asks for an explanation (`EXPLANATION_TIMEOUT_SECONDS`), 20 s in background jobs. The report previously said 20 s; this is fixed.

**Operational evidence**, read from the database and audit log through the app's own login. This is a new report section (Section IX-E, Table XII):
- **Audit chain:** 9,515 events, the whole chain recomputes, and the HMAC head is verified. There are 91 Ed25519 stamps across 35 epochs, and 4 epochs were closed uncleanly.
- **Explanation jobs:** 566 findings, of which 256 (45%) were upgraded to an AI explanation and 310 kept the fallback.
- **Model calls:** 605 in total — 339 answered (56%), 195 errors (32%), 71 stopped by the hourly cap (12%). About 61 answered replies were refused by the guards; this figure is derived, so approximate.
- **Grounding of accepted explanations:** mean 0.77, median 1.00, with 23% below 0.5.
- **Reviewer decisions:** 22, of which 17 came from the seeded demo reviewers. The R011 learning proposal is stuck in "drafting" because the drafting calls failed.

**Also added:** Appendix C, a table of the main API endpoints with the roles allowed on each (checked against `require_role` in the code).

**Hard-coded code scan and fixes (31 Oct), reflected in the report** (Sections IV-C and VII, the limitations table, future work):
- **Rules:** no rule is hard-coded in validation. Rule IDs appear only in comments, in `legacy_rules.py` (not used at runtime; one test imports it), and in the demo and benchmark tools.
- **Secrets:** the NVIDIA key is only in the Git-ignored `backend/.env` and was never committed.
- **Fixed — landing page:** `Landing.tsx` is now a pure showcase. Removed: the invented rule list, version badges and counts, the fake claim (CLM-10482, Meridian Health Group), the "never hallucinates" badge, and the dead footer links and version.
- **Fixed — Ingest page:** the progress step counts the active rules from `GET /api/v1/rules` instead of saying "15 rules · v1.0.0".
- **Both fixes:** type check and build pass. The Docker frontend was rebuilt. The landing page was checked in the browser; the Ingest page was not, because it needs sign-in. Not committed.
- **Still open:**
  - The `CLM-` route guard in `App.tsx`.
  - The `gpt-4o-mini` fallback model names.
  - Analytics fixed to the development dataset, plus the development-dataset fallback on several pages.
  - The R009 text in the FHIR upload warning.

**Not done:**
- Fresh screenshots of the redesigned UI. The README's default admin password no longer works on this database, and I did not try other credentials.

## Restructure

**Section order** follows the required format: Abstract, Team Overview & Contributions, Problem Statement & Industrial Context, Proposed Solution, System Design, Mockups, Technologies, Development Milestones, Testing Results, Future Improvements, then Appendices A–G and the References. There is no separate Introduction or Conclusion; a short outlook closes Future Improvements.

**Requirements expanded:**
- **Functional requirements:** the eight required behaviours from the challenge brief, each with how ClaimGuard meets it and its status. Seven are met; FR8 is partly met, because the mentor-held set was not evaluated.
- **Quality (non-functional) requirements:** nine items, plus a new one, availability when the AI fails.

**Content changes:**
- **Shortened:** the user interface and model-choice parts. The model-choice part merges into Proposed Solution with one compact model table.
- **Removed:** the short-term future work and the dates in the Mockups section.

**Layout changes:**
- **Main sections:** small tables and screenshots are column-width and sit next to their text.
- **Moved to the appendices:** the large tables (contribution evidence, security controls, limitations, per-rule results, implementation status, API endpoints). They are printed in one column, pinned under their headings, and referenced from the text.

**Build:** 19 pages, 0 errors, 0 undefined references, one 4 pt overflow inside a code listing.

## Not verified, or worth checking before submission

- **Online references** were checked through web search and fetches on 31 Oct 2026. The classic papers and RFCs are cited from memory of well-known publications; spot-check their page numbers.
- **GPT-4o mini and Llama 3.1 8B rows** in the model table rest on vendor announcements that were not re-fetched.
- **Team profiles** contain only what the brief and the Git history support. Each member should review their own paragraph.
- **Contribution evidence:** the evidence column (Table II) reflects commit authorship only. For example, `evidence_rag/` was committed by M. Agrebi although it was assigned to K. Ben Ayed. The team should confirm the wording.
- **Screenshots** are from 20 Oct and predate the redesign of the claim review page. Recapture them if the current UI should be shown.
