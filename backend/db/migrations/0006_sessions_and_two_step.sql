-- Session control and two-step sign-in (review E3).
--
-- Sessions: when each started and was last used, for the idle timeout and the "my sessions" list.
-- Users: the authenticator secret (sealed by the app, keys.vault), one pending during enrolment,
-- the last code step used (no replay), and the hashes of one-time recovery codes.

ALTER TABLE app.sessions
  ADD COLUMN created_at   timestamptz NOT NULL DEFAULT now(),
  ADD COLUMN last_seen_at timestamptz NOT NULL DEFAULT now();

ALTER TABLE app.users
  ADD COLUMN totp_secret     text,
  ADD COLUMN totp_pending    text,
  ADD COLUMN totp_last_step  bigint,
  ADD COLUMN recovery_codes  jsonb NOT NULL DEFAULT '[]'::jsonb;
