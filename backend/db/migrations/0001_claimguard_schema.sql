-- =====================================================================
-- ClaimGuard AI: PostgreSQL schema v1 (migration 0001)
-- Target: PostgreSQL 15+. Apply with:  python -m db.migrate
-- There is deliberately NO BEGIN/COMMIT here: the runner wraps each file in
-- one transaction (all or nothing). Run it as the schema OWNER (cg_owner),
-- never as the application login.
--
-- Each table replaces one of the SQLite files the API kept under outputs/:
--   users.sqlite3            -> app.users, app.sessions (+ app.user_invitations,
--                               app.invitation_email_outbox: new, email invitations)
--   ingestion.sqlite3        -> app.ingestion_state, app.ingestion_fingerprints
--   review_workflow.sqlite3  -> app.claim_workflow
--   rules.sqlite3            -> app.rule_spec_revisions, app.active_rule_specs, app.rule_drafts
--   evidence.sqlite3         -> app.evidence_documents, app.evidence_passages
--   audit_log.jsonl          -> audit.events (+ audit.anchors for signed head checkpoints)
-- Records the API already treats as one JSON document (ingestion responses,
-- workflow records, drafts) stay one jsonb column, so behaviour is unchanged.
--
-- Group roles (NOLOGIN) are created here. Create the actual login users in
-- your provisioning step (docs/POSTGRES_SETUP.md); no passwords live here.
-- =====================================================================

CREATE SCHEMA IF NOT EXISTS app;
CREATE SCHEMA IF NOT EXISTS audit;

-- ---------------------------------------------------------------------
-- Group roles
-- ---------------------------------------------------------------------
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cg_app_rw') THEN
    CREATE ROLE cg_app_rw NOLOGIN;        -- the API: read/write app.*, read audit.*
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cg_audit_append') THEN
    CREATE ROLE cg_audit_append NOLOGIN;  -- audit writer: INSERT/SELECT on audit.* only
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cg_readonly') THEN
    CREATE ROLE cg_readonly NOLOGIN;      -- reporting / debugging
  END IF;
END
$$;

-- ---------------------------------------------------------------------
-- Helper triggers
-- ---------------------------------------------------------------------
CREATE FUNCTION app.forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION USING
    MESSAGE = TG_OP || ' on ' || TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME || ' is forbidden (append-only)',
    ERRCODE = '42501';
  RETURN NULL;
END
$$;

-- =====================================================================
-- app: accounts and sign-in
-- =====================================================================
CREATE TABLE app.users (
  user_id        text PRIMARY KEY CHECK (user_id ~ '^[0-9a-f]{32}$'),
  email          text NOT NULL UNIQUE CHECK (email = lower(btrim(email)) AND email LIKE '%_@_%'),
  display_name   text NOT NULL CHECK (length(btrim(display_name)) BETWEEN 1 AND 120),
  role           text NOT NULL CHECK (role IN ('auditor', 'reviewer', 'administrator')),
  password_hash  text NOT NULL,
  active         boolean NOT NULL DEFAULT true,
  failed_logins  integer NOT NULL DEFAULT 0 CHECK (failed_logins >= 0),
  locked_until   timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);

-- Server-side sessions: only the SHA-256 of the bearer token is stored.
CREATE TABLE app.sessions (
  token_hash  text PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
  user_id     text NOT NULL REFERENCES app.users(user_id) ON DELETE CASCADE,
  expires_at  timestamptz NOT NULL
);
CREATE INDEX sessions_user_idx    ON app.sessions (user_id);
CREATE INDEX sessions_expires_idx ON app.sessions (expires_at);

-- Failed sign-ins per account AND client address. A run of wrong passwords locks that
-- account only for the address that sent them, so nobody can lock someone else out by
-- guessing at their email. client_hash is the SHA-256 of the address, not the address.
CREATE TABLE app.login_failures (
  user_id       text NOT NULL REFERENCES app.users(user_id) ON DELETE CASCADE,
  client_hash   text NOT NULL CHECK (client_hash ~ '^[0-9a-f]{64}$'),
  failures      integer NOT NULL DEFAULT 0 CHECK (failures >= 0),
  locked_until  timestamptz,
  updated_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, client_hash)
);

-- Email invitations: an administrator invites, the invitee sets their own password.
-- Invitations never grant administrator access.
CREATE TABLE app.user_invitations (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email             text NOT NULL CHECK (email = lower(btrim(email)) AND email LIKE '%_@_%'),
  display_name      text NOT NULL CHECK (length(btrim(display_name)) BETWEEN 1 AND 120),
  role              text NOT NULL CHECK (role IN ('auditor', 'reviewer')),
  token_hash        text NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
  invited_by        text REFERENCES app.users(user_id) ON DELETE SET NULL,  -- NULL: a break-glass token
  invited_by_actor  text NOT NULL CHECK (length(invited_by_actor) > 0),     -- who invited, as audited
  created_at        timestamptz NOT NULL DEFAULT now(),
  expires_at        timestamptz NOT NULL,
  accepted_at       timestamptz,
  revoked_at        timestamptz,
  accepted_user_id  text UNIQUE REFERENCES app.users(user_id) ON DELETE SET NULL,
  CONSTRAINT user_invitations_single_terminal_state CHECK (accepted_at IS NULL OR revoked_at IS NULL),
  CONSTRAINT user_invitations_expiration_after_creation CHECK (expires_at > created_at)
);
CREATE UNIQUE INDEX user_invitations_one_open_per_email_idx
  ON app.user_invitations (email) WHERE accepted_at IS NULL AND revoked_at IS NULL;
CREATE INDEX user_invitations_admin_list_idx ON app.user_invitations (created_at DESC);
CREATE INDEX user_invitations_rate_idx       ON app.user_invitations (invited_by_actor, created_at);

-- Transactional outbox: the invitation and its email are written together; a
-- background worker sends it. The raw token is kept encrypted only until sent.
CREATE TABLE app.invitation_email_outbox (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  invitation_id   uuid NOT NULL REFERENCES app.user_invitations(id) ON DELETE CASCADE,
  recipient       text NOT NULL,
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
  CONSTRAINT invitation_email_outbox_sent_state CHECK ((status = 'sent') = (sent_at IS NOT NULL)),
  CONSTRAINT invitation_email_outbox_pending_token CHECK (status <> 'pending' OR encrypted_token IS NOT NULL),
  CONSTRAINT invitation_email_outbox_token_cleared CHECK (status = 'pending' OR encrypted_token IS NULL)
);
CREATE INDEX invitation_email_outbox_pending_idx
  ON app.invitation_email_outbox (available_at, created_at) WHERE status = 'pending';
CREATE INDEX invitation_email_outbox_invitation_idx ON app.invitation_email_outbox (invitation_id);

-- =====================================================================
-- app: ingestion
-- =====================================================================
-- The latest ingestion response (claims, evaluations, FHIR findings): one row.
CREATE TABLE app.ingestion_state (
  id          smallint PRIMARY KEY CHECK (id = 1),
  response    jsonb NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Replayed uploads return the stored response instead of being evaluated twice.
CREATE TABLE app.ingestion_fingerprints (
  fingerprint  text PRIMARY KEY,
  seq          bigserial NOT NULL UNIQUE,                   -- upload order (the runs list counts from it)
  response     jsonb NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now()
);

-- =====================================================================
-- app: human review workflow
-- =====================================================================
CREATE TABLE app.claim_workflow (
  claim_id    text PRIMARY KEY,
  state       text NOT NULL,
  record      jsonb NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX claim_workflow_state_idx ON app.claim_workflow (state);

-- =====================================================================
-- app: rules
-- =====================================================================
-- Every spec revision ever activated. Append-only: history is never rewritten.
CREATE TABLE app.rule_spec_revisions (
  rule_id       text NOT NULL CHECK (rule_id ~ '^R[0-9]{3,}$'),
  revision      integer NOT NULL CHECK (revision >= 1),
  origin        text NOT NULL CHECK (origin IN ('reference', 'agent')),
  logic_sha256  text NOT NULL CHECK (logic_sha256 ~ '^[0-9a-f]{64}$'),
  spec_sha256   text NOT NULL CHECK (spec_sha256 ~ '^[0-9a-f]{64}$'),
  activated_at  timestamptz NOT NULL,
  activated_by  text NOT NULL,
  provenance    jsonb NOT NULL,
  spec          jsonb NOT NULL,
  PRIMARY KEY (rule_id, revision)
);
CREATE TRIGGER rule_spec_revisions_append_only BEFORE UPDATE OR DELETE ON app.rule_spec_revisions
  FOR EACH ROW EXECUTE FUNCTION app.forbid_mutation();
CREATE TRIGGER rule_spec_revisions_no_truncate BEFORE TRUNCATE ON app.rule_spec_revisions
  FOR EACH STATEMENT EXECUTE FUNCTION app.forbid_mutation();

-- Which revision of each rule runs (no row = inactive).
CREATE TABLE app.active_rule_specs (
  rule_id   text PRIMARY KEY,
  revision  integer NOT NULL,
  FOREIGN KEY (rule_id, revision) REFERENCES app.rule_spec_revisions (rule_id, revision)
);

-- AI-assisted rule drafts awaiting the author's confirmation.
CREATE TABLE app.rule_drafts (
  draft_id    text PRIMARY KEY,
  rule_id     text NOT NULL,
  state       text NOT NULL,
  created_at  timestamptz NOT NULL,
  record      jsonb NOT NULL
);
CREATE INDEX rule_drafts_rule_state_idx ON app.rule_drafts (rule_id, state);
CREATE INDEX rule_drafts_created_idx    ON app.rule_drafts (created_at DESC);

-- =====================================================================
-- app: supporting evidence (RAG)
-- =====================================================================
CREATE TABLE app.evidence_documents (
  document_id    text PRIMARY KEY,
  claim_id       text NOT NULL,
  attachment_id  text NOT NULL,
  filename       text NOT NULL,
  sha256         text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  size_bytes     bigint NOT NULL CHECK (size_bytes >= 0),
  page_count     integer NOT NULL CHECK (page_count >= 0),
  method         text NOT NULL,
  warnings       jsonb NOT NULL,
  created_at     timestamptz NOT NULL,
  UNIQUE (claim_id, attachment_id, sha256)
);
CREATE INDEX evidence_documents_claim_idx ON app.evidence_documents (claim_id);

CREATE TABLE app.evidence_passages (
  passage_id    text PRIMARY KEY,
  document_id   text NOT NULL REFERENCES app.evidence_documents(document_id) ON DELETE CASCADE,
  claim_id      text NOT NULL,
  page          integer,
  start_offset  integer NOT NULL CHECK (start_offset >= 0),
  end_offset    integer NOT NULL CHECK (end_offset >= start_offset),
  text          text NOT NULL,
  ordinal       integer NOT NULL
);
CREATE INDEX evidence_passages_claim_idx    ON app.evidence_passages (claim_id);
CREATE INDEX evidence_passages_document_idx ON app.evidence_passages (document_id, ordinal);

-- =====================================================================
-- audit: append-only, hash-chained log (same hash fields as src/audit/chain.py)
-- =====================================================================
CREATE TABLE audit.events (
  idx                bigint PRIMARY KEY CHECK (idx >= 0),   -- "index" in the Python AuditEntry
  ts_iso             text NOT NULL,                          -- the EXACT timestamp string that was hashed
  event_type         text NOT NULL CHECK (length(event_type) > 0),
  claim_id           text NOT NULL,
  actor              text NOT NULL,                          -- 'system' | 'ai' | user id (no FK: audit outlives users)
  -- payload_canonical is the verification source of truth: jsonb may reorder
  -- keys and renormalise numbers, which would break hash re-computation.
  payload_canonical  text NOT NULL,
  payload            jsonb NOT NULL,                         -- queryable copy
  prev_hash          text NOT NULL CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
  entry_hash         text NOT NULL UNIQUE CHECK (entry_hash ~ '^[0-9a-f]{64}$'),
  recorded_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_events_claim_idx ON audit.events (claim_id, idx);
CREATE INDEX audit_events_type_idx  ON audit.events (event_type, idx);

CREATE FUNCTION audit.forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION USING
    MESSAGE = TG_OP || ' on ' || TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME || ' is forbidden (append-only)',
    ERRCODE = '42501';
  RETURN NULL;
END
$$;

-- Structural chain guard: even a buggy writer cannot fork or skip the chain.
CREATE FUNCTION audit.enforce_chain() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  last_idx  bigint;
  last_hash text;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('claimguard.audit.chain'));
  SELECT e.idx, e.entry_hash INTO last_idx, last_hash
    FROM audit.events e ORDER BY e.idx DESC LIMIT 1;
  IF NOT FOUND THEN
    IF NEW.idx <> 0 OR NEW.prev_hash <> repeat('0', 64) THEN
      RAISE EXCEPTION 'audit chain: first event must have idx 0 and the genesis prev_hash'
        USING ERRCODE = '23514';
    END IF;
  ELSIF NEW.idx <> last_idx + 1 OR NEW.prev_hash <> last_hash THEN
    RAISE EXCEPTION USING
      MESSAGE = 'audit chain: expected idx ' || (last_idx + 1) || ' with prev_hash ' || last_hash,
      ERRCODE = '23514';
  END IF;
  RETURN NEW;
END
$$;

CREATE TRIGGER events_chain_guard BEFORE INSERT ON audit.events
  FOR EACH ROW EXECUTE FUNCTION audit.enforce_chain();
CREATE TRIGGER events_no_update_delete BEFORE UPDATE OR DELETE ON audit.events
  FOR EACH ROW EXECUTE FUNCTION audit.forbid_mutation();
CREATE TRIGGER events_no_truncate BEFORE TRUNCATE ON audit.events
  FOR EACH STATEMENT EXECUTE FUNCTION audit.forbid_mutation();

-- Signed snapshots of the chain head (HMAC with a key kept OUTSIDE the database).
-- Replaces the audit_log.jsonl.checkpoint file.
CREATE TABLE audit.anchors (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  event_count  bigint NOT NULL CHECK (event_count >= 0),     -- events covered (0 = the empty chain)
  head_hash    text NOT NULL CHECK (head_hash ~ '^[0-9a-f]{64}$'),
  signature    text NOT NULL CHECK (signature ~ '^[0-9a-f]{64}$'),
  anchored_at  timestamptz NOT NULL DEFAULT now(),
  note         text
);
CREATE TRIGGER anchors_no_update_delete BEFORE UPDATE OR DELETE ON audit.anchors
  FOR EACH ROW EXECUTE FUNCTION audit.forbid_mutation();
CREATE TRIGGER anchors_no_truncate BEFORE TRUNCATE ON audit.anchors
  FOR EACH STATEMENT EXECUTE FUNCTION audit.forbid_mutation();

-- =====================================================================
-- Privileges (least privilege)
-- =====================================================================
REVOKE ALL ON SCHEMA app, audit FROM PUBLIC;
GRANT USAGE ON SCHEMA app   TO cg_app_rw, cg_readonly;
GRANT USAGE ON SCHEMA audit TO cg_app_rw, cg_audit_append, cg_readonly;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA app TO cg_app_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA app TO cg_app_rw;
GRANT SELECT ON ALL TABLES IN SCHEMA app TO cg_readonly;

-- Tables created by FUTURE migrations (same owner) get the same rights automatically.
ALTER DEFAULT PRIVILEGES IN SCHEMA app GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO cg_app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA app GRANT USAGE, SELECT ON SEQUENCES TO cg_app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA app GRANT SELECT ON TABLES TO cg_readonly;

-- audit: nobody gets UPDATE/DELETE/TRUNCATE (triggers enforce it even for the owner).
GRANT SELECT ON ALL TABLES IN SCHEMA audit TO cg_app_rw, cg_readonly;
GRANT SELECT, INSERT ON audit.events, audit.anchors TO cg_audit_append;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA audit TO cg_audit_append;
-- Single-service layout: GRANT cg_app_rw, cg_audit_append TO cg_app;
