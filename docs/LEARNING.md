# Learning from reviewer overrides

ClaimGuard learns from the people who review its findings. When reviewers keep dismissing the
same rule's finding for the same reason, the system proposes a better version of that rule; when
an edit to a claim keeps resolving the same finding, it tells the next reviewer which field
usually fixes it. Nothing changes on its own: **rules decide, AI explains, humans approve.**

```mermaid
flowchart LR
    R["Reviewer dismisses a finding<br/>should have been + reason category"] --> A[("Audit log<br/>(first)")]
    A --> F[("learning_feedback")]
    F --> S["Clustering per rule revision<br/>min claims, 2+ reviewers, Wilson lower bound"]
    S -->|"rule's problem"| P["Proposal"]
    P -->|"implementation mismatch"| D["Revision drafted at once<br/>(rule authoring: checks, comparison)"]
    P -->|"too strict / missing exception"| T["Administrator writes new text"] --> D
    D --> C{"Administrator confirms?"}
    C -->|yes| L["New rule revision<br/>(audited, versioned)"]
    C -->|no| X["Rejected, recorded"]
    S -->|"data or reference problem"| H["No rule change"]
    O["Reviewer edits a claim;<br/>a FAIL becomes PASS"] --> FP[("learning_fix_patterns<br/>paths only")]
    FP --> N["'Often fixed by' in the finding note"]
    S & FP --> B["Analytics: Rule learning<br/>Blobby: suggestions"]
```

## What a reviewer does

On Claim review, each finding note has **Your call**: *Confirm finding* (one click) or *Dismiss…*.
No comment is asked for. A dismissal asks two choices:

- **The rule should have said**: Pass, Fail, Unable to assess or Not applicable (not what it gave).
- **Why**, one of:

| Category | Means | Leads to |
|---|---|---|
| `implementation_mismatch` | the rule's code does not do what its text says | a redraft of the implementation, same text |
| `rule_too_strict` | the text is stricter than the policy means | a proposal for an administrator to change the text |
| `missing_exception` | the policy allows an exception the text misses | the same |
| `data_entry_error` | the claim's data was wrong | nothing about the rule; fix hints instead |
| `wrong_reference_data` | a provider, code or policy list is wrong | nothing about the rule |
| `other` | anything else | counted, never used to change a rule |

The API's `reason` is still required: the page fills it from the choices ("Dismissed in Claim review:
should be Pass. The rule doesn't do what its text says."), and only its keyed hash goes in the audit
log. Older clients
that send a dismissal without these fields still work; such dismissals are counted but never
cluster.

## When a proposal opens

Only reviews of the rule's **running revision** count (its version and its spec's hash), and each
claim counts once, by its newest verdict. Dismissals of one status are grouped by
(reason category, expected status). A group becomes a proposal when all of these hold:

| Setting (environment variable) | Default | Why |
|---|---|---|
| `CLAIMGUARD_LEARNING_MIN_SUPPORT` | 5 claims | one odd claim is not a pattern |
| `CLAIMGUARD_LEARNING_MIN_REVIEWERS` | 2 reviewers | one person cannot steer a rule |
| `CLAIMGUARD_LEARNING_MIN_LOWER_BOUND` | 0.3 | the 95% Wilson lower bound of the share of reviewed results dismissed this way |
| `CLAIMGUARD_LEARNING_AUTO_DRAFT` | on | start an implementation redraft as soon as the proposal opens |

Everything else the loop uses is a setting too (environment variable, default):

| Setting | Default | Used for |
|---|---|---|
| `CLAIMGUARD_LEARNING_FIX_MIN_SAMPLE` | 3 | edits before an "often fixed by" hint shows |
| `CLAIMGUARD_LEARNING_PATTERN_MIN_CLAIMS` | 2 | dismissals of one rule for one reason before Blobby mentions them on Claim review |
| `CLAIMGUARD_LEARNING_RECENT_DAYS` | 30 | Analytics' "last N days" column |
| `CLAIMGUARD_LEARNING_REVIEW_FIRST` | 4 | claims Blobby suggests reviewing first |
| `CLAIMGUARD_LEARNING_UNABLE_WEIGHT` | 1.0 | "review first": weight of a rule that could not decide |
| `CLAIMGUARD_LEARNING_UNMEASURED_WEIGHT` | 0.5 | "review first": weight of a result whose confidence was never measured (a measured one adds 1 − confidence) |
| `CLAIMGUARD_LEARNING_MIN_UNCERTAINTY` | 0.5 | "review first": a claim is suggested above this score |

Nothing in the loop names a rule: rules, statuses and versions all come from the data. What is
personal in a claim is defined once, by the redaction every claim shown to a model already gets
(`rule_authoring/oracle.py`), the example limit comes from rule authoring, which workflow states a
reviewer can act on comes from the workflow (`ReviewWorkflowStore.REVIEWABLE_STATES`), and the page
learns which reason categories can change a rule from the API (`/learning/stats`, `categories`).

The same Wilson bound backs each finding's confidence (`rule_engine/track_record.py`), so a
handful of reviews never looks certain.

- **Implementation mismatch**: a revision draft starts immediately through the normal rule
  authoring pipeline (`RuleAuthoringService.submit` with the rule's own fields), with up to 10 of
  the disputed claims as examples and the status reviewers chose. The draft is checked like any
  other (field checks, examples reproduced, comparison with the running rule and the known
  outcomes). The administrator sees in System admin › Rules, under **Suggestions from reviewers**, how
  many reviewer cases it now gets right and how it differs, and confirms or rejects it.
- **Too strict / missing exception**: the proposal waits for the administrator to write the new
  text; the draft then starts the same way.
- **Official rules** (the 15 rules still measured on the rulebook's outcomes) only get
  implementation proposals: their text is the rulebook's. A redraft is measured against the
  official outcomes before anyone can confirm it.
- A proposal whose rule changed some other way is **superseded**: its reviews were about the old
  version.

Example claims go to the drafter redacted the same way every claim shown to a model is
(`rule_authoring/oracle.py`): people's identifiers (patient and member ids, in the claim and its
coverage) become consistent pseudonyms and free text is replaced.

## "Often fixed by"

When a reviewer edits a claim (`POST /claims/{id}/overrides`) and a finding goes from FAIL or
UNABLE_TO_ASSESS to PASS, the edit's field paths are counted for that rule, with list indexes as
`*` (for example `/lines/*/authorization_id`). Values are never kept. A pattern counts as
confirmed only when the claim is then approved; undoing the edit or the approval takes the count
back. Once a pattern has been seen `CLAIMGUARD_LEARNING_FIX_MIN_SAMPLE` times (default 3), the
finding note shows it under the rule's own advice, which stays the primary suggestion. Clicking a
field there opens its inline edit (the first line where it is blank), or the full claim editor for
a field the inline editor does not handle; a role that cannot edit just sees where the field is.

## Where it shows

- **Claim review**: Your call (Confirm / Dismiss with reason) and Often fixed by, in each note.
  Blobby also says when other reviewers already dismissed one of this claim's rules for the same
  reason (a pattern building before it is a proposal), and which edit usually resolved a finding.
- **Claims**: Blobby suggests the claims to **review first**: open claims whose results are least
  certain (a rule that could not decide, a low or unmeasured confidence, a rule reviewers often
  dismiss). Reviewing those teaches the rules the most (uncertainty sampling); nothing is reordered
  or changed for anyone else.
- **System admin › Rules** (administrators): Suggestions from reviewers, with the draft summary, *Check and confirm
  the draft*, *Reject*, and for policy proposals a box for the new text.
- **Analytics**: Rule learning: per rule, findings reviewed, confirmed and dismissed, agreement
  (lower bound, shown from the minimum sample), calls in the last 30 days, agreement on each
  reviewed revision (v1 → v2…), why findings were dismissed (the rule's problem vs the data's),
  proposals by state, what each confirmed revision changed (agreement before → after), and the
  most common fixes. A rule's row opens it in System admin › Rules.
- **Blobby**: a dot when there is something to say on the page, and the suggestions in its bubble,
  each with the one button that does something about it (open the suggestions, show the rule's
  row). Blobby never acts on its own.

## API

| Route | Who | Returns |
|---|---|---|
| `POST /api/v1/reviews` | reviewer, administrator | as before; a dismissal may add `expected_status` and `reason_category` |
| `GET /api/v1/learning/stats` | auditor, reviewer, administrator | counts per rule, proposals by state, top fixes |
| `GET /api/v1/learning/fixes?rule_id=` | auditor, reviewer, administrator | the rule's fix patterns above the minimum sample |
| `GET /api/v1/learning/proposals` | administrator | proposals with their draft summary |
| `POST /api/v1/learning/proposals/{id}/draft` | administrator | start (or restart) the revision draft; `logic` for a policy proposal |
| `POST /api/v1/learning/proposals/{id}/reject` | administrator | reject; cancels its open draft |
| `GET /api/v1/copilot/hints?page=&rule_ids=` | auditor, reviewer, administrator | Blobby's hints: ids, counts, states, paths (`rule_ids`: the page's findings, up to 30) |

Responses hold rule ids, claim ids, counts, statuses, categories and field paths only.

**Live updates**: every proposal change (opened, drafting, ready, confirmed, rejected, superseded)
publishes `learning.proposal` on the administrator-only `rules.drafts` topic with the proposal id,
rule id and state, after the change is saved (docs/REALTIME.md). The rule list in System admin refreshes its
suggestions when one arrives; a failed publish never undoes the change.

## Demo

```
python src/learning_demo.py --check
```
runs the whole loop on a throwaway database (`TEST_DATABASE_URL`) with a scripted drafter and
prints PASS or FAIL: a dismissal is counted, a second reviewer's opens a proposal and a draft,
Blobby tells the administrator (never a reviewer), Analytics counts it, nothing goes live, and the
administrator's decision is in the audit log.

```
docker compose exec backend python src/learning_demo.py --live [--rule R015] [--count 5] [--no-draft]
```
seeds dismissals from two demo reviewers ("Demo Reviewer A" and "B") into the running app, each
audited like any other, so the proposal shows in System admin › Rules, in Analytics and in Blobby. The
revision is drafted with the configured model unless `--no-draft`; an administrator still confirms.

## Storage and guarantees

Migration `0014_learning_loop.sql` adds `app.learning_feedback`, `app.learning_fix_patterns` and
`app.learning_proposals`, with row-level security: every role that reads claims reads them;
reviewers and administrators add feedback and fixes; proposals are opened by the system identity
(`learning-loop`) and decided by administrators. `cg_app_rw` gets only SELECT/INSERT (feedback) and
SELECT/INSERT/UPDATE (fixes, proposals).

- **Audit before apply**: a review is in the audit log before it is counted; a proposal is logged
  (`learning_proposal_created`, `_drafting`, `_accepted`, `_rejected`, `_superseded`) before its
  row is written. If the audit log refuses, no proposal exists.
- **Never fails a decision**: counting happens after the audited action; if it fails, the review or
  edit still stands (the audit log is the record) and the failure is logged.
- **Identity** always comes from the signed-in account.
- **No rule ids in code**: everything is keyed by the data.

Tests: `backend/tests/test_learning.py`.
