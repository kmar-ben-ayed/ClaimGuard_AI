# ClaimGuard AI launch video: recording plan

The video's product shots come from one automated, real session against the running application.
`scripts/launch/record-launch.ts` performs every step below with real clicks and typing (Playwright,
1920×1080, light theme) and saves a 3840×2160 still and the on-screen position of the elements to
frame at each beat. Nothing is mocked: every state shown was produced by the application itself.

## Environment

- An **isolated demo stack**: Docker Compose project `claimguard-demo` (web `:18443`, API `:18000`),
  with its own volumes and subnets (`scripts/launch/docker-compose.demo.yml`), recreated empty for
  each take. Your own stack and data are never touched.
- **Synthetic data only**: the challenge's development split (400 claims) is loaded before recording;
  the validation split (150 claims) is uploaded on camera. Six purpose-built synthetic PDFs come from
  `backend/data/demo_documents/`.
- **Accounts**: a fresh administrator (random password at stack creation) and a reviewer created by
  `prepare-demo.ts`. Both are local test accounts for this throwaway stack; the welcome tour is marked
  as seen so it does not cover the footage.
- **AI**: explanations use the configured model, `nvidia/nemotron-3.5-lightning-30b-a3b` with
  thinking off, on NVIDIA's endpoint. Every explanation in the footage passed the guards (shown as
  *AI-validated*); the recorder waits for this and reports if the fallback is shown instead.

## Steps and expected states

| # | Screen | Interaction | Expected result (still) |
|---|---|---|---|
| 1 | Overview | Hover the KPI strip and *Where failures cluster* | 400 claims, issues detected, unable to assess, rule checks passed; failures by rule (`dashboard`) |
| 2 | Claims | Dock → Claims | Claims list opening on *Needs review* (`claims`) |
| 3 | Ingest Data | *Browse files* → `backend/data/validation/claims.jsonl` | File picked, 150 records (`ingest-picked`) |
| 4 | Ingest Data | *Validate & Preview* | Background job with live progress (`ingest-progress`), then 150 valid, 0 invalid, preview table (`ingest-preview`) |
| 5 | Ingest Data | *Start processing* | Import complete, *View claims* (`ingest-complete`) |
| 6 | Claim review | Search `CG-0820B93F0DEA`, open it, open note 1 (R012) | R012 fails: total 265 vs line 240; AI-validated *Why*; *What the rule saw*; 91% confidence; *R012 blocks signing* (`claim-r012`, `claim-evidence`, `blocked`) |
| 7 | Claim review | *Edit the claim* → Total amount 240, reason typed | Edit dialog with before/after and the required reason (`edit`) |
| 8 | Claim review | *Save 1 change and re-run* | R012 passes, *Hold to sign* enabled (`fixed`) |
| 9 | Claim review | Press and hold *Hold to sign* (1.7 s) | Approved · ready to submit, reviewer signature (`signed`) |
| 10 | Audit Trail | Dock → Audit Trail, *Verify chain* | Ledger verified; newest events: reviewer approval, claim override, rule re-evaluations (`audit`) |
| 11 | Claim review | Open `CG-B39790AC3604`, attach `01_authorization_letter.pdf`, open R008 | *Possible resolution found*; passage with patient match, service date match, *Says: approved* (`rag`) |
| 12 | Claim review | Open `CG-70B4E80B9519`, attach `04_prompt_injection.pdf`, open R009 | *Contains instruction-like text. Shown as plain text and ignored by the system.* (`injection`) |
| 13 | Policy & Rules | Dock → Policy & Rules | Policy matrix, 15 rules apply, versions (`rules`) |
| 14 | Analytics | Dock → Analytics | Claim outcomes (`analytics`, recorded but not used in the cut) |

## Before recording

- No notifications or tours on screen (tour marked as seen; fresh stack).
- Consistent 1920×1080 viewport, light theme, device scale 2 for the stills.
- No credentials are typed on camera: sign-in happens before the first beat.
- No API keys, real patient data or production information anywhere in the session.

## Run a take

```bash
# from the repository root; both passwords are local test values for the throwaway stack
DEMO_ADMIN_PASSWORD=… DEMO_REVIEWER_PASSWORD=… bash scripts/launch/take.sh
```
