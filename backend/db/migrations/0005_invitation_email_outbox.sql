CREATE TABLE app.invitation_email_outbox (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  invitation_id   uuid NOT NULL REFERENCES app.user_invitations(id) ON DELETE CASCADE,
  recipient       citext NOT NULL,
  display_name    text NOT NULL,
  encrypted_token text,
  status          text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'sent', 'failed', 'cancelled')),
  attempts        integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  available_at    timestamptz NOT NULL DEFAULT now(),
  locked_until    timestamptz,
  sent_at         timestamptz,
  last_error      text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT invitation_email_outbox_sent_state
    CHECK ((status = 'sent') = (sent_at IS NOT NULL)),
  CONSTRAINT invitation_email_outbox_pending_token
    CHECK (status <> 'pending' OR encrypted_token IS NOT NULL)
);

CREATE INDEX invitation_email_outbox_pending_idx
  ON app.invitation_email_outbox (available_at, created_at)
  WHERE status = 'pending';

CREATE INDEX invitation_email_outbox_invitation_id_idx
  ON app.invitation_email_outbox (invitation_id);

GRANT SELECT, INSERT, UPDATE, DELETE
  ON app.invitation_email_outbox TO cg_app_rw;
