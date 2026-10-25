-- Who has a claim open (docs/REALTIME.md, "Presence"): one row per signed-in session and claim,
-- kept fresh by the page every 20 seconds and gone when it closes, the socket disconnects or the
-- row is 60 seconds old. Advisory only: it never blocks a workflow change, whose own checks
-- (409 invalid_transition) stay the source of truth.
--
-- The display name is copied from the signed-in account when the row is written, so a reviewer can
-- read who else is there without reading the accounts table (only administrators may). It is
-- returned over REST only: the presence.changed event carries the claim id and a count.

CREATE TABLE app.claim_presence (
  claim_id     text NOT NULL CHECK (length(claim_id) BETWEEN 1 AND 128),
  session_hash text NOT NULL CHECK (session_hash ~ '^[0-9a-f]{64}$'),
  user_id      text NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
  display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 200),
  role         text NOT NULL CHECK (role IN ('reviewer', 'administrator')),
  started_at   timestamptz NOT NULL DEFAULT now(),
  last_seen    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (claim_id, session_hash)
);
CREATE INDEX claim_presence_session_idx ON app.claim_presence (session_hash);
CREATE INDEX claim_presence_seen_idx ON app.claim_presence (last_seen);

GRANT SELECT, INSERT, UPDATE, DELETE ON app.claim_presence TO cg_app_rw;

ALTER TABLE app.claim_presence ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.claim_presence FORCE ROW LEVEL SECURITY;
-- Everyone who reads claims sees who is on one; reviewers and administrators announce themselves
-- (auditors only read); the app's own "system" identity sweeps out expired rows.
CREATE POLICY claim_presence_read ON app.claim_presence FOR SELECT USING (app.cg_reads());
CREATE POLICY claim_presence_write ON app.claim_presence FOR INSERT WITH CHECK (app.cg_reviews());
CREATE POLICY claim_presence_touch ON app.claim_presence FOR UPDATE USING (app.cg_reviews()) WITH CHECK (app.cg_reviews());
CREATE POLICY claim_presence_leave ON app.claim_presence FOR DELETE USING (app.cg_reviews());
