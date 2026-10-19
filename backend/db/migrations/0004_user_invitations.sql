ALTER TABLE app.users
  ADD COLUMN email_verified boolean NOT NULL DEFAULT true;

ALTER TABLE app.users
  ALTER COLUMN email_verified SET DEFAULT false;

CREATE TABLE app.user_invitations (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email             citext NOT NULL,
  display_name      text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 120),
  role              app.user_role NOT NULL CHECK (role IN ('reviewer', 'auditor')),
  token_hash        text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
  invited_by        uuid NOT NULL REFERENCES app.users(id) ON DELETE RESTRICT,
  created_at        timestamptz NOT NULL DEFAULT now(),
  expires_at        timestamptz NOT NULL,
  accepted_at       timestamptz,
  revoked_at        timestamptz,
  accepted_user_id  uuid UNIQUE REFERENCES app.users(id) ON DELETE SET NULL,
  CONSTRAINT user_invitations_single_terminal_state
    CHECK (accepted_at IS NULL OR revoked_at IS NULL),
  CONSTRAINT user_invitations_expiration_after_creation
    CHECK (expires_at > created_at)
);

CREATE UNIQUE INDEX user_invitations_one_open_per_email_idx
  ON app.user_invitations (email)
  WHERE accepted_at IS NULL AND revoked_at IS NULL;

CREATE INDEX user_invitations_admin_list_idx
  ON app.user_invitations (created_at DESC);
