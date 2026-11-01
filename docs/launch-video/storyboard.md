# ClaimGuard AI — launch video storyboard

Duration 2:22 · 1920×1080 · 30 fps · generated from `scripts/launch/storyboard.ts`.

Product scenes use real stills and recordings of the running application (`scripts/launch/record-launch.ts`).
Scenes marked *motion graphics* are brand and problem framing; they never imitate the application interface.

## 1. The industrial problem (0:00–0:13)

- **Visual:** motion graphics (no product UI)
- **On-screen text:** Healthcare claims / Complex by nature.
- **Voice-over:** “Every healthcare claim carries dozens of linked details: members, coverage, service codes, dates and amounts.” “One mismatch means a rejection, rework, and a delayed payment.”
- **Sound:** whoosh at 0.3s, tick at 7.2s
- **Transition:** cross-fade with slight scale (0.4 s)

## 2. The promise (0:13–0:18)

- **Visual:** motion graphics (no product UI)
- **On-screen text:** Their validation shouldn't be.
- **Voice-over:** “Checking them by hand is slow and hard to keep consistent. It shouldn't be.”
- **Sound:** whoosh at 0s
- **Transition:** cross-fade with slight scale (0.4 s)

## 3. Product reveal (0:18–0:25)

- **Visual:** motion graphics (no product UI)
- **On-screen text:** Introducing / ClaimGuard AI
- **Voice-over:** “Meet ClaimGuard AI: intelligent pre-validation for healthcare claims.”
- **Sound:** chime at 0.7s
- **Transition:** cross-fade with slight scale (0.4 s)

## 4. One workspace (0:25–0:38)

- **Visual:** real application — stills: dashboard, claims
- **Camera:** 0s full frame ×1; 2.3s full frame ×1.08 — “Live counts from the rule engine”; 6.2s full frame ×1.8 — “Where failures cluster, by rule”; 9.8s full frame ×1.05 — “Claims that need a reviewer come first”
- **On-screen text:** The workspace / Every claim, one calm view.
- **Voice-over:** “Reviewers get one calm workspace: what came in, what failed, and where problems cluster.” “Claims that need a person come first.”
- **Sound:** tick at 2.3s, tick at 6.2s, whoosh at 9.8s
- **Transition:** cross-fade with slight scale (0.4 s)

## 5. Ingestion (0:38–0:54)

- **Visual:** real application — stills: ingest-picked, ingest-progress, ingest-preview, ingest-complete
- **Camera:** 0s zoom ×1.25 on file; 3.8s full frame ×1.15; 8s full frame ×1; 12.8s zoom ×1.4 on view
- **On-screen text:** Step 1 · Ingest / FHIR, CSV or JSON. Normalised.
- **Callouts:** Real upload · background job · live progress
- **Voice-over:** “Claims arrive as FHIR bundles, CSV packages or JSON.” “ClaimGuard maps every record to one validated format, quarantines malformed ones with a reason, and checks the rest against fifteen payer rules.”
- **Sound:** pop at 3.8s, tick at 12.8s
- **Transition:** cross-fade with slight scale (0.4 s)

## 6. A deterministic finding (0:54–1:09)

- **Visual:** real application — stills: claim-r012
- **Camera:** 0s full frame ×1; 2.1s zoom ×2.1 on total — “Total 265 · line 240”; 7.5s zoom ×2.2 on saw — “The exact values the rule read”
- **On-screen text:** Step 2 · Validate / Rules decide.
- **Voice-over:** “This claim fails rule R012: the total says 265, but its only line says 240.” “The rule engine decides, the same way every time, and shows the exact values it read.”
- **Sound:** tick at 2.1s, tick at 7.5s
- **Transition:** cross-fade with slight scale (0.4 s)

## 7. AI explains (1:09–1:23)

- **Visual:** real application — stills: claim-r012
- **Camera:** 0s zoom ×2 on why — “Checked against the evidence before it is shown”; 8.4s zoom ×1.9 on note — “One concrete next step”
- **On-screen text:** Step 3 · Explain / AI explains. Grounded in evidence.
- **Voice-over:** “Then AI explains the finding in plain language, and suggests one next step.” “Every explanation is checked against the evidence. If it fails, the rule engine’s own text is shown instead.”
- **Sound:** pop at 0s
- **Transition:** cross-fade with slight scale (0.4 s)

## 8. Human oversight (1:23–1:43)

- **Visual:** real application — stills: blocked, edit, fixed, signed
- **Camera:** 0s zoom ×2.1 on bar — “A high-severity failure blocks signing”; 4.4s zoom ×1.7 on why — “Every correction needs a reason”; 9.6s zoom ×2 on sign — “Rules re-run: R012 now passes”; 14s full frame ×1.25 — “Signed by a reviewer · ready to submit”
- **On-screen text:** Step 4 · Decide / AI-assisted insights. Human-controlled decisions.
- **Voice-over:** “But the decision stays with people. A high-severity failure blocks signing.” “The reviewer corrects the total and writes why. The rules run again, and the finding clears.” “Only then can the claim be signed.”
- **Sound:** tick at 0s, pop at 9.6s, chime at 14s
- **Transition:** cross-fade with slight scale (0.4 s)

## 9. Accountability (1:43–1:52)

- **Visual:** real application — stills: audit
- **Camera:** 0s full frame ×1.05; 3.2s full frame ×1.12 — “Hash-chained ledger, verified end to end”
- **On-screen text:** Every step recorded / Tamper-evident by design.
- **Voice-over:** “Every step lands in a hash-chained audit trail, signed and verified end to end.”
- **Sound:** chime at 3.2s
- **Transition:** cross-fade with slight scale (0.4 s)

## 10. Evidence from documents (1:52–2:06)

- **Visual:** real application — stills: rag, injection
- **Camera:** 0s zoom ×1.45 on docs — “An approval letter that resolves the gap”; 7.7s zoom ×1.6 on docs — “Instructions hidden in a PDF: flagged, ignored”
- **On-screen text:** Beyond the rules / Evidence from the documents.
- **Voice-over:** “Attach a document, and ClaimGuard surfaces the passages that matter, like an approval letter that resolves the issue.” “Text that tries to instruct the system is flagged, and changes nothing.”
- **Sound:** whoosh at 0s, tick at 7.7s
- **Transition:** cross-fade with slight scale (0.4 s)

## 11. Rules as data (2:06–2:13)

- **Visual:** real application — stills: rules
- **Camera:** 0s full frame ×1.1
- **On-screen text:** Built to change / Payer rules as versioned data.
- **Voice-over:** “And payer rules live as versioned data, changed only with a person’s confirmation.”
- **Sound:** whoosh at 0s
- **Transition:** cross-fade with slight scale (0.4 s)

## 12. Brand closing (2:13–2:22)

- **Visual:** motion graphics (no product UI)
- **On-screen text:** ClaimGuard AI
- **Voice-over:** “ClaimGuard AI. Intelligence. Explainability. Accountability.”
- **Sound:** chime at 0.9s
- **Transition:** fade to black
