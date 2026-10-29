# Known limitations

What we know does not work yet, works only partly, or was not verified, as of 29 October 2026
(branch `learning-loop`). Each item says where it shows and, when there is one, how to lift it.
This list comes from the work and checks done so far; it is not the result of a full audit.

## Security and data

| Limitation | Where it shows | How to lift it |
|---|---|---|
| Field encryption is off: claims, notes and evidence are stored unencrypted | Backend log: `CLAIMGUARD_MASTER_KEY is not set` | Set `CLAIMGUARD_MASTER_KEY` in `backend/.env` ([DEPLOYMENT_SECURITY.md](DEPLOYMENT_SECURITY.md)) |
| A restart of the computer or of Docker leaves the audit log's daily signing period closed uncleanly | Alert `audit_epoch_closed_uncleanly` at startup | Stop the stack with `docker compose stop` before shutting down |
| The network block for uploaded PDFs is enforced in Python, not by a separate isolated worker | `evidence_rag` parsing | Run the parser in its own container with no network |
| Demo records are permanent: 22 demo reviews ("Demo Reviewer A/B"), the R011 suggestion and three corrected R012 totals | Analytics › Rule learning, System admin › Rules, the audit trail | Use a fresh database for a clean demo; the audit log is append-only by design |

## Learning from reviewer overrides ([LEARNING.md](LEARNING.md))

| Limitation | Where it shows | How to lift it |
|---|---|---|
| Drafting a rule revision needs a working AI model key; without one a draft stops and waits | The R011 suggestion: "The drafter has a question for you" | Configure `OPENAI_API_KEY` / `RULE_DRAFTER_MODEL` |
| A proposal opens only after 5 claims dismissed the same way by 2 or more reviewers, so a small team sees few | Suggestions from reviewers stays empty | Lower `CLAIMGUARD_LEARNING_MIN_SUPPORT` (and the other thresholds) |
| "Before → after" agreement has never been shown with real data | Analytics › Rule learning, "What confirmed revisions changed" | Confirm one drafted revision |
| The 15 official rules can only get a new implementation, never new rule text | Policy proposals are not opened for official rules | By design: their text is the rulebook's |
| No machine learning: proposals are counting (Wilson bound) plus the rule drafter | — | A deliberate choice |
| "Often fixed by" records field names only and counts a fix only once the claim is approved; one pattern exists today (R012, total amount) | Finding notes, Blobby, Analytics | More reviewed edits |

## Rules and policies

| Limitation | Where it shows | How to lift it |
|---|---|---|
| Rules are not tied to policies: every rule applies to every policy | Policy & Rules: "All policies", "15 rules apply" | Add a policy scope to the rule catalogue |
| Detection quality (F1 = 1.00) is measured on the project's synthetic datasets only | [EVALUATION_REPORT.md](EVALUATION_REPORT.md) | Measure on real, labelled claims |

## Blobby, the welcome tour and Help ([ONBOARDING.md](ONBOARDING.md))

| Limitation | Where it shows | How to lift it |
|---|---|---|
| Tour steps find what to point at by CSS selectors; a redesign can lose a target (Blobby then explains from the middle) | `STEPS` in `frontend/src/components/BlobbyTour.tsx` | Keep the selectors in step with the pages |
| The tour was walked through as an administrator only; the reviewer (9 steps) and auditor (7 steps) versions and phone width were not checked on screen | — | Walk it with each role and at phone width |
| No support contact is configured | Help › Contact support shows a note | Set `CLAIMGUARD_TECH_CONTACT_EMAIL` |
| Claim review's keyboard shortcuts were not pressed by hand after moving to the shared list | `frontend/src/shortcuts.ts` | Try J, K, N, F, E, I, X, A, Shift+R, Esc |

## Design and interface

| Limitation | Where it shows | How to lift it |
|---|---|---|
| The full design and UI check was not run (an automatic page checker is written but unused) | — | Run it on every page, both themes, phone width |
| An audit event shows its internal name | Dashboard › Recent activity: "onboarding tour finished on account" | Give `onboarding_tour_finished` a proper label |
| Dark mode was fixed on Ingest only; other pages may keep fixed light colours | — | Same token pass as Ingest |
| Not seen on screen: the reviewed-claim stamp in dark mode and on a Rejected card, the Ingest FHIR tab and upload results | — | Check by eye |
| Headings use Outfit, a free stand-in for velodoc.ai's paid Lufga | All headings | License Lufga if an exact match is wanted |
| Unused packages are still installed: `three` and the old fonts (Geist, Newsreader, Manrope) | `frontend/package.json` | Remove them |
| The frontend has no automated tests (the backend has 766) | — | Add component or end-to-end tests |

## Documentation and branches

| Limitation | Where it shows | How to lift it |
|---|---|---|
| Two benchmark reports exist only on `origin/HITL_feature` | `DETECTION_QUALITY_BENCHMARK.md`, `STRESS_DETECTION_QUALITY_REPORT.md` | Copy them into `docs/` |
| `learning-loop` has no pull request into `main`, so `main` lacks this work | GitHub | Open the pull request |
| The team's design PDF still says reviewers must type a reason | "System Architecture Diagram & Data Flow" PDF | Update the PDF (the reason is now written from the reviewer's choices) |

## Running it locally

| Limitation | Where it shows | How to lift it |
|---|---|---|
| After a computer restart, Docker Desktop must be started by hand, or sign-in fails (the backend is down) | Login page | Start Docker Desktop at login |
| A Vite dev server also listens on port 8443 next to Docker's frontend, so `localhost:8443` can show an old page | Browser | Stop the dev server, or use `127.0.0.1:8443` |
| The test database container loses its `max_wal_size` setting on restart, and the suite then fails with "disk full" | `cg-sectest` | `ALTER SYSTEM SET max_wal_size='256MB'` after each restart |
