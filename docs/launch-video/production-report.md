# ClaimGuard AI launch video: production report

## Deliverables

| Deliverable | Location |
|---|---|
| Final video (music and effects, kinetic on-screen text, no narration) | `dist/launch/claimguard-launch.mp4` |
| Scratch-voice version (local Windows voice + burned-in subtitles), timing reference only | `dist/launch/claimguard-launch-scratch-vo.mp4` |
| Storyboard, scene by scene | `docs/launch-video/storyboard.md` |
| Voice-over script with timings | `docs/launch-video/voiceover-script.md` |
| Subtitles | `docs/launch-video/subtitles.srt` |
| Recording plan | `docs/launch-video/recording-plan.md` |
| Editable project (Remotion), recorder, audio generators | `scripts/launch/` (see its README) |
| Real recording, stills, timeline, audio | `demo-assets/launch/` |

`scripts/` and `demo-assets/` are excluded from Git by this checkout's `.git/info/exclude`, as the
earlier demo tooling was; copy them with the video if the project must travel.

## Approach

A product launch structure (problem, promise, reveal, workspace, end-to-end demonstration,
oversight, accountability, differentiators, brand close) built in **Remotion** over **real
recordings**. A Playwright script drove the running application through the whole workflow and
captured 3840×2160 stills plus the on-screen position of every element worth framing. The
composition then animates a camera over those stills (zooms, focus rings, dimming, callouts) instead
of showing raw screen recordings. Remotion was chosen because the project already used it, the
result is code that can be re-rendered after any UI change, and every scene's timing and text come
from one storyboard file that also generates the subtitles and the script.

Scenes 1–3 and the closing are motion graphics: abstract claim fields and the real ClaimGuard logo
and palette. They never imitate the application's interface. Every product scene uses real stills.

**Audio.** The music and effects are original, synthesised in code (`audio/make-audio.ts`), so there
is no licensing. Only legacy desktop voices are installed on this machine, too robotic for a launch
film, so the main cut carries the story in on-screen text, and the scratch-voice cut uses the local
voice for timing. The script and subtitles are ready for a human recording, which drops in without
re-editing.

## Feature inventory

| Feature | Status | In the video |
|---|---|---|
| Ingestion of JSONL with background job and live progress | Implemented | Shown (real upload of 150 claims: 150 valid, 0 invalid) |
| FHIR R4 and CSV ingestion | Implemented | Named in narration, not shown |
| Quarantine of malformed records with a reason | Implemented | Named in narration, not shown |
| Deterministic rule engine, 15 rules, five statuses | Implemented | Shown (R012 fail on a real claim) |
| Structured finding: evidence paths, corrective action, confidence | Implemented | Shown (*What the rule saw*, *What to do*, 91% confidence) |
| AI explanation with guards and deterministic fallback | Implemented | Shown, labelled *AI-validated* (live model output) |
| Escalation: high-severity failure blocks signing | Implemented | Shown (*R012 blocks signing*) |
| Claim edit with required reason, rules re-run | Implemented | Shown (total 265 → 240) |
| Signing (hold to sign), *ready to submit* | Implemented | Shown |
| Hash-chained audit trail with verification | Implemented | Shown (*Ledger integrity verified*, this take's events) |
| Evidence retrieval from attached PDFs with signals | Implemented | Shown (authorization letter) |
| Prompt-injection flag on document text | Implemented | Shown (injection PDF) |
| Payer rules as versioned data | Implemented | Shown (Policy & Rules) |
| Rule drafting from plain English | Implemented; drafting model currently unavailable on the free endpoint | Not shown |
| OCR for scanned PDFs | Optional dependency, not installed | Not shown |
| Active learning from reviewer overrides | Implemented, little real use | Not shown |
| Real-time updates, roles, analytics, FHIR export | Implemented | Not shown (time) |

## Accuracy

- ClaimGuard is presented as **human-supervised administrative pre-validation**. The video never
  says it approves payment, makes clinical decisions, guarantees error-free validation or complies
  with any regulation. *Ready to submit* is shown as a reviewer's signed, administrative state.
- The closing line states it plainly: *Human-supervised claim pre-validation · Synthetic data*.
- Narration claims checked against the product: fifteen payer rules; deterministic results with the
  values read; AI explanations checked against the evidence, with the engine's text as fallback; a
  high-severity failure blocks signing; every correction needs a reason; a hash-chained audit trail
  verified end to end; document passages surfaced and injection attempts flagged without effect;
  rules as versioned data changed only with a person's confirmation.
- No metrics are shown that the footage does not contain.
- All data is synthetic. No credentials appear on screen; sign-in happens before the first beat.

## Issue found during production

NVIDIA's free endpoint no longer served the configured models to the project's key: Llama 3.2 11B
Vision returned HTTP 404 for explanations, and Nemotron 3 Super did the same for rule drafting.
Explanations were therefore always falling back to the rule engine's text. With the team's
agreement, the explanation model was switched by configuration to
`nvidia/nemotron-3.5-lightning-30b-a3b` with thinking off: `backend/compose.env`,
`backend/.env.example`, the local `backend/.env`, the README and `docs/RUNNING.md`. It passed every
guard on real findings in 1–2 s, and the technical report was updated to match. The drafting model
has not been replaced yet.
