# Blobby's welcome tour

The first time an account signs in, Blobby (the workspace helper) shows it around: it dims the
page, highlights one thing at a time and explains it in a speech bubble, with **Back**, **Next**
and **Skip tour**. The tour only points at things: it never records a decision, approves or
edits a claim.

## When it shows

- **Once per account**, on any device: the server remembers which tour version the account last
  finished or skipped (`app.user_onboarding`, migration `0015`).
- **Again when the tour changes**: the web app's `TOUR_VERSION`
  (`frontend/src/components/BlobbyTour.tsx`) is compared with the stored one.
- **On request**: *Show me around* in Blobby's bubble, or *Welcome tour › Show me around* on the
  Profile page.
- Not for server access tokens (no account to remember it for).

## The steps

Steps are data in `BlobbyTour.tsx` (`STEPS`): a title, a text, the page to open and what to point
at (the first matching element). Each person sees the steps for their role:

| Step | Page | Who |
|---|---|---|
| Hi, I'm Blobby | (where they are) | everyone |
| Your day at a glance | Dashboard | everyone |
| Claims waiting for you (the count on the Claims icon) | (dock) | everyone |
| A claim, read like a document | Claim review | everyone |
| Each finding explains itself | Claim review | everyone |
| Your call teaches the rules (Confirm / Dismiss, Often fixed by) | Claim review | reviewers, administrators |
| Decide on the claim (the decision bar) | Claim review | reviewers, administrators |
| What reviewers teach the rules (Analytics › Rule learning) | Analytics | everyone |
| Suggestions from reviewers | System admin | administrators |
| I'm always here (Blobby) | (where they are) | everyone |

The claim the tour opens is found in the data (the first claim with a failed or uncertain
result), never a fixed id. When something to point at cannot be found within a few seconds,
Blobby explains from the middle of the screen instead.

Keyboard: **→** / **←** move between steps, **Esc** skips the tour. The tour respects reduced
motion and both themes.

## API

| Route | Who | Does |
|---|---|---|
| `GET /api/v1/me/onboarding` | signed-in account | `{role, last: {tour_version, outcome, updated_at} or null}` |
| `POST /api/v1/me/onboarding` | signed-in account | records `{tour_version, outcome: "completed" or "skipped"}` |

The account always comes from the session, never from the request. Row-level security lets an
account read and write only its own row (matched on the signed-in email, like `users_self`).
Finishing or skipping is written to the audit log first (`onboarding_tour_finished`, with the
version and outcome); if the audit log refuses, nothing is stored and the request fails (503).

Tests: `backend/tests/test_onboarding.py`.
