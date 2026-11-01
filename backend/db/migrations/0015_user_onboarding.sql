-- Blobby's welcome tour (docs/ONBOARDING.md): which tour version each account last finished or
-- skipped, so the tour shows once per account (on any device) and again when the tour changes.
--
-- One row per account, nothing else: no page visits, no timings, no free text. An account reads
-- and writes only its own row (the same rule as users_self: the signed-in email).

CREATE TABLE app.user_onboarding (
  user_id      text PRIMARY KEY REFERENCES app.users (user_id) ON DELETE CASCADE,
  tour_version integer NOT NULL CHECK (tour_version BETWEEN 1 AND 1000),
  outcome      text NOT NULL CHECK (outcome IN ('completed', 'skipped')),
  updated_at   timestamptz NOT NULL DEFAULT now()
);

GRANT SELECT, INSERT, UPDATE ON app.user_onboarding TO cg_app_rw;

ALTER TABLE app.user_onboarding ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.user_onboarding FORCE ROW LEVEL SECURITY;
CREATE POLICY user_onboarding_self ON app.user_onboarding FOR ALL
  USING (app.cg_reads() AND user_id IN (SELECT user_id FROM app.users WHERE email = app.cg_actor()))
  WITH CHECK (app.cg_reads() AND user_id IN (SELECT user_id FROM app.users WHERE email = app.cg_actor()));
