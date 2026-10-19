-- =====================================================================
-- ClaimGuard AI — PostgreSQL schema v1  (migration 0001)
-- Target: PostgreSQL 15+.  Apply with ONE of:
--     psql -v ON_ERROR_STOP=1 -1 -d claimguard -f 0001_claimguard_schema.sql
--     python -m src.db.migrate          (the tiny runner from the migration guide)
-- There is deliberately NO BEGIN/COMMIT in this file: psql -1 and the runner
-- already wrap it in one transaction (all-or-nothing).
-- Run it as the schema OWNER role (e.g. cg_owner), never as the app login.
-- NOT executed against a live server when written — first run it on an
-- empty dev database and fix anything the server complains about.
--
-- Layout
--   schema app    : everything the platform API owns (users, claims, runs,
--                   findings, reviews, evaluation)
--   schema audit  : hash-chained, append-only audit log (single writer)
-- Group roles (NOLOGIN) are created here; create the actual login users
-- in your provisioning step and GRANT them a group role. No passwords here.
-- =====================================================================

CREATE EXTENSION IF NOT EXISTS citext;

CREATE SCHEMA IF NOT EXISTS app;
CREATE SCHEMA IF NOT EXISTS audit;

-- ---------------------------------------------------------------------
-- Group roles
-- ---------------------------------------------------------------------
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cg_app_rw') THEN
    CREATE ROLE cg_app_rw NOLOGIN;        -- platform API: read/write app.*, read audit.*
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cg_audit_append') THEN
    CREATE ROLE cg_audit_append NOLOGIN;  -- audit writer: INSERT/SELECT on audit.* only
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cg_readonly') THEN
    CREATE ROLE cg_readonly NOLOGIN;      -- reporting / auditors / debugging
  END IF;
END
$$;

-- ---------------------------------------------------------------------
-- Enumerations
-- ---------------------------------------------------------------------
CREATE TYPE app.user_role     AS ENUM ('admin', 'reviewer', 'auditor');
CREATE TYPE app.source_format AS ENUM ('jsonl', 'csv', 'fhir', 'dataset', 'api');
CREATE TYPE app.review_status AS ENUM ('open', 'in_review', 'needs_info', 'decided');
CREATE TYPE app.review_action AS ENUM (
  'confirm_issue', 'dismiss_with_reason',
  'request_information', 'mark_corrected_for_recheck'
);

-- ---------------------------------------------------------------------
-- Helper triggers
-- ---------------------------------------------------------------------
CREATE FUNCTION app.touch_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END
$$;

CREATE FUNCTION app.forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION USING
    MESSAGE = TG_OP || ' on ' || TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME || ' is forbidden (immutable table)',
    ERRCODE = '42501';
  RETURN NULL;
END
$$;

-- =====================================================================
-- app: identity & access
-- =====================================================================
CREATE TABLE app.users (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email          citext NOT NULL UNIQUE,
  display_name   text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 120),
  password_hash  text NOT NULL,                       -- argon2id / bcrypt hash, never plaintext
  role           app.user_role NOT NULL DEFAULT 'reviewer',
  is_active      boolean NOT NULL DEFAULT true,
  failed_logins  integer NOT NULL DEFAULT 0 CHECK (failed_logins >= 0),
  locked_until   timestamptz,
  last_login_at  timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER users_touch BEFORE UPDATE ON app.users
  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

CREATE TABLE app.refresh_tokens (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     uuid NOT NULL REFERENCES app.users(id) ON DELETE CASCADE,
  family_id   uuid NOT NULL,                          -- rotation family: reuse => revoke the family
  token_hash  text NOT NULL UNIQUE,                   -- store a hash, never the token
  expires_at  timestamptz NOT NULL,
  revoked_at  timestamptz,
  user_agent  text,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX refresh_tokens_user_idx ON app.refresh_tokens (user_id) WHERE revoked_at IS NULL;

-- =====================================================================
-- app: rule catalogue (versioned snapshots, replaces overwriting rules/*.json)
-- =====================================================================
CREATE TABLE app.ruleset_versions (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  label         text NOT NULL,
  content_hash  text NOT NULL UNIQUE CHECK (content_hash ~ '^[0-9a-f]{64}$'),
  -- {rules, policies, providers, services, diagnoses, implementation_specs}
  content       jsonb NOT NULL,
  note          text,
  created_by    uuid REFERENCES app.users(id) ON DELETE SET NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  is_active     boolean NOT NULL DEFAULT false
);
-- at most one active ruleset
CREATE UNIQUE INDEX ruleset_one_active ON app.ruleset_versions ((true)) WHERE is_active;
COMMENT ON TABLE app.ruleset_versions IS
  'Immutable-by-convention snapshots. content_hash must equal the ruleset_hash the engine writes in audit payloads.';

-- =====================================================================
-- app: ingestion & claims
-- =====================================================================
CREATE TABLE app.ingestion_batches (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_format   app.source_format NOT NULL,
  fingerprint     text NOT NULL UNIQUE,               -- same idempotency key as the SQLite cache
  uploaded_by     uuid REFERENCES app.users(id) ON DELETE SET NULL,
  claim_count     integer NOT NULL DEFAULT 0 CHECK (claim_count >= 0),
  rejected_count  integer NOT NULL DEFAULT 0 CHECK (rejected_count >= 0),
  rejected        jsonb NOT NULL DEFAULT '[]'::jsonb,
  fhir_findings   jsonb,
  warnings        jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE app.claims (
  claim_id        text PRIMARY KEY CHECK (length(claim_id) BETWEEN 1 AND 100),
  batch_id        uuid REFERENCES app.ingestion_batches(id) ON DELETE SET NULL,
  split           text CHECK (split IN ('development', 'validation', 'stress')),
  schema_version  text NOT NULL,
  payload         jsonb NOT NULL,                     -- canonical claim = source of truth
  payload_hash    text NOT NULL CHECK (payload_hash ~ '^[0-9a-f]{64}$'),
  -- Extracted, nullable, best-effort columns for filtering only. A malformed
  -- date/amount must NOT stop ingestion (rules need to see the bad value).
  patient_id      text,
  member_id       text,
  provider_id     text,
  payer_id        text,
  policy_id       text,
  diagnosis_code  text,
  submission_date date,
  currency        text,
  total_amount    numeric(14,2),
  line_count      integer NOT NULL DEFAULT 0 CHECK (line_count >= 0),
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX claims_batch_idx    ON app.claims (batch_id);
CREATE INDEX claims_split_idx    ON app.claims (split) WHERE split IS NOT NULL;
CREATE INDEX claims_provider_idx ON app.claims (provider_id);
CREATE INDEX claims_policy_idx   ON app.claims (policy_id);
CREATE INDEX claims_subdate_idx  ON app.claims (submission_date);

-- =====================================================================
-- app: validation runs, findings, AI explanations
-- =====================================================================
CREATE TABLE app.validation_runs (
  id                  uuid PRIMARY KEY,               -- = evaluation_id written in audit payloads (caller generates it)
  ruleset_version_id  uuid NOT NULL REFERENCES app.ruleset_versions(id),
  batch_id            uuid REFERENCES app.ingestion_batches(id) ON DELETE SET NULL,
  trigger_kind        text NOT NULL CHECK (trigger_kind IN ('ingest', 'api', 'dataset', 'evaluation', 'recheck')),
  claim_count         integer NOT NULL DEFAULT 0 CHECK (claim_count >= 0),
  started_at          timestamptz NOT NULL DEFAULT now(),
  finished_at         timestamptz,
  latency_ms          integer CHECK (latency_ms >= 0),
  engine_version      text,
  llm_provider        text,
  llm_model           text,
  created_by          uuid REFERENCES app.users(id) ON DELETE SET NULL
);
CREATE INDEX runs_started_idx ON app.validation_runs (started_at DESC);

CREATE TABLE app.findings (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id                uuid NOT NULL REFERENCES app.validation_runs(id) ON DELETE CASCADE,
  claim_id              text NOT NULL REFERENCES app.claims(claim_id) ON DELETE CASCADE,
  -- no enum on rule_id: rules.json can already contain R017 and be extended
  rule_id               text NOT NULL CHECK (rule_id ~ '^R[0-9]{3}$'),
  rule_version          text NOT NULL,
  status                text NOT NULL CHECK (status IN
                          ('PASS', 'FAIL', 'UNABLE_TO_ASSESS', 'NOT_APPLICABLE', 'NOT_IMPLEMENTED')),
  severity              text NOT NULL CHECK (severity IN ('high', 'medium', 'low')),
  affected_line_ids     text[] NOT NULL DEFAULT '{}',
  evidence              jsonb NOT NULL DEFAULT '[]'::jsonb,   -- [{path, value}]
  rule_source           text,
  explanation           text,
  corrective_action     text,
  confidence            numeric(4,3) CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
  confidence_kind       text,
  method                text,
  requires_human_review boolean NOT NULL DEFAULT false,
  finding_hash          text,                                  -- same hash the audit log references
  created_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (run_id, claim_id, rule_id)
);
CREATE INDEX findings_claim_idx  ON app.findings (claim_id);
CREATE INDEX findings_status_idx ON app.findings (run_id, status);
CREATE INDEX findings_review_idx ON app.findings (run_id) WHERE requires_human_review;

CREATE TABLE app.explanations (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  finding_id      bigint NOT NULL REFERENCES app.findings(id) ON DELETE CASCADE,
  provider        text NOT NULL,                      -- mock | openai-compatible | ...
  model           text,
  prompt_version  text,
  explanation     text NOT NULL,
  recommendation  text,
  cited_evidence  jsonb NOT NULL DEFAULT '[]'::jsonb,
  fallback_used   boolean NOT NULL,
  assessment      jsonb,                              -- grounding, completeness, escalation reasons...
  input_hash      text,
  audit_idx       bigint,                             -- audit.events.idx of the ai_decision event
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX explanations_finding_idx ON app.explanations (finding_id, created_at DESC);

-- =====================================================================
-- app: human review workflow
-- =====================================================================
CREATE TABLE app.review_cases (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id              uuid NOT NULL REFERENCES app.validation_runs(id) ON DELETE CASCADE,
  claim_id            text NOT NULL REFERENCES app.claims(claim_id) ON DELETE CASCADE,
  status              app.review_status NOT NULL DEFAULT 'open',
  priority            smallint NOT NULL DEFAULT 3 CHECK (priority BETWEEN 1 AND 5),  -- 1 = most urgent
  escalation_reasons  text[] NOT NULL DEFAULT '{}',
  assigned_to         uuid REFERENCES app.users(id) ON DELETE SET NULL,
  opened_at           timestamptz NOT NULL DEFAULT now(),
  closed_at           timestamptz,
  updated_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (run_id, claim_id),
  CHECK ((status = 'decided') = (closed_at IS NOT NULL))
);
CREATE INDEX review_cases_queue_idx ON app.review_cases (priority, opened_at) WHERE status <> 'decided';
CREATE INDEX review_cases_assignee_idx ON app.review_cases (assigned_to) WHERE status <> 'decided';
CREATE TRIGGER review_cases_touch BEFORE UPDATE ON app.review_cases
  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

-- A decision is never edited: a correction is a NEW decision row.
CREATE TABLE app.review_decisions (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  case_id          uuid NOT NULL REFERENCES app.review_cases(id) ON DELETE CASCADE,
  finding_id       bigint NOT NULL REFERENCES app.findings(id) ON DELETE RESTRICT,
  claim_id         text NOT NULL,
  rule_id          text NOT NULL,
  action           app.review_action NOT NULL,
  reason           text NOT NULL CHECK (length(btrim(reason)) >= 1),   -- readable feedback
  reason_hash      text NOT NULL CHECK (reason_hash ~ '^[0-9a-f]{64}$'), -- sha256(reason), also in audit payload
  original_status  text NOT NULL,
  reviewer_id      uuid NOT NULL REFERENCES app.users(id),
  corrected_fields jsonb,
  audit_idx        bigint,                                              -- audit.events.idx of the human_decision
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX review_decisions_case_idx    ON app.review_decisions (case_id, created_at DESC);
CREATE INDEX review_decisions_finding_idx ON app.review_decisions (finding_id);
CREATE TRIGGER review_decisions_immutable BEFORE UPDATE OR DELETE ON app.review_decisions
  FOR EACH ROW EXECUTE FUNCTION app.forbid_mutation();

-- =====================================================================
-- app: evaluation (ground truth + metrics history)
-- =====================================================================
CREATE TABLE app.ground_truth (
  split                       text NOT NULL CHECK (split IN ('development', 'validation', 'stress')),
  claim_id                    text NOT NULL,           -- no FK: truth can be loaded before/without the claim
  rule_id                     text NOT NULL CHECK (rule_id ~ '^R[0-9]{3}$'),
  expected_status             text NOT NULL CHECK (expected_status IN
                                ('PASS', 'FAIL', 'UNABLE_TO_ASSESS', 'NOT_APPLICABLE', 'NOT_IMPLEMENTED')),
  expected_affected_line_ids  text[] NOT NULL DEFAULT '{}',
  PRIMARY KEY (split, claim_id, rule_id)
);

CREATE TABLE app.eval_runs (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  split                     text NOT NULL CHECK (split IN ('development', 'validation', 'stress')),
  ruleset_version_id        uuid NOT NULL REFERENCES app.ruleset_versions(id),
  validation_run_id         uuid REFERENCES app.validation_runs(id) ON DELETE SET NULL,
  claim_count               integer NOT NULL CHECK (claim_count >= 0),
  macro_f1                  numeric(6,5) CHECK (macro_f1 BETWEEN 0 AND 1),
  false_positive_rate       numeric(6,5) CHECK (false_positive_rate BETWEEN 0 AND 1),
  valid_claim_preservation  numeric(6,5) CHECK (valid_claim_preservation BETWEEN 0 AND 1),
  latency_p50_ms            integer CHECK (latency_p50_ms >= 0),
  latency_p95_ms            integer CHECK (latency_p95_ms >= 0),
  metrics                   jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_by                uuid REFERENCES app.users(id) ON DELETE SET NULL,
  created_at                timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX eval_runs_created_idx ON app.eval_runs (split, created_at DESC);

CREATE TABLE app.eval_per_rule (
  eval_run_id      uuid NOT NULL REFERENCES app.eval_runs(id) ON DELETE CASCADE,
  rule_id          text NOT NULL,
  tp               integer NOT NULL CHECK (tp >= 0),
  fp               integer NOT NULL CHECK (fp >= 0),
  fn               integer NOT NULL CHECK (fn >= 0),
  tn               integer NOT NULL CHECK (tn >= 0),
  precision_score  numeric(6,5),
  recall_score     numeric(6,5),
  f1_score         numeric(6,5),
  PRIMARY KEY (eval_run_id, rule_id)
);

-- =====================================================================
-- audit: append-only, hash-chained log (same hash fields as src/audit/chain.py)
-- =====================================================================
CREATE TABLE audit.events (
  idx                bigint PRIMARY KEY CHECK (idx >= 0),   -- "index" in the Python AuditEntry
  ts_iso             text NOT NULL,                          -- EXACT string that was hashed
  ts                 timestamptz NOT NULL,                   -- parsed copy for queries
  event_type         text NOT NULL CHECK (length(event_type) > 0),
  claim_id           text NOT NULL,
  actor              text NOT NULL,                          -- 'system' | 'ai' | user id
  actor_user_id      uuid,                                   -- deliberately NO foreign key: audit outlives users
  actor_role         text,
  -- payload_canonical is the verification source of truth (jsonb may reorder
  -- keys / renormalise numbers and would break hash re-computation).
  payload_canonical  text NOT NULL,
  payload            jsonb NOT NULL,                         -- queryable copy
  prev_hash          text NOT NULL CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
  entry_hash         text NOT NULL UNIQUE CHECK (entry_hash ~ '^[0-9a-f]{64}$')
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

-- Periodic anchor of the chain head (signature = HMAC with a key kept OUTSIDE the DB).
CREATE TABLE audit.anchors (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  last_idx     bigint NOT NULL REFERENCES audit.events(idx),
  head_hash    text NOT NULL CHECK (head_hash ~ '^[0-9a-f]{64}$'),
  signature    text,
  anchored_at  timestamptz NOT NULL DEFAULT now(),
  note         text
);
CREATE TRIGGER anchors_no_update_delete BEFORE UPDATE OR DELETE ON audit.anchors
  FOR EACH ROW EXECUTE FUNCTION audit.forbid_mutation();

-- =====================================================================
-- Views
-- =====================================================================
CREATE VIEW app.v_review_queue AS
SELECT rc.id AS case_id,
       rc.claim_id,
       rc.run_id,
       rc.status,
       rc.priority,
       rc.escalation_reasons,
       rc.assigned_to,
       rc.opened_at,
       c.provider_id,
       c.policy_id,
       c.total_amount,
       count(f.id) FILTER (WHERE f.status = 'FAIL')           AS failing_findings,
       count(f.id) FILTER (WHERE f.requires_human_review)     AS findings_needing_review,
       max(CASE f.severity WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END)
         FILTER (WHERE f.status = 'FAIL')                     AS top_severity_rank
  FROM app.review_cases rc
  JOIN app.claims c   ON c.claim_id = rc.claim_id
  LEFT JOIN app.findings f ON f.run_id = rc.run_id AND f.claim_id = rc.claim_id
 WHERE rc.status <> 'decided'
 GROUP BY rc.id, c.claim_id;

-- Prediction vs expectation, the base of every metric (Macro F1, FPR...)
CREATE VIEW app.v_findings_vs_truth AS
SELECT f.run_id,
       gt.split,
       gt.claim_id,
       gt.rule_id,
       gt.expected_status,
       f.status AS predicted_status,
       (f.status = gt.expected_status) AS exact_match
  FROM app.ground_truth gt
  JOIN app.findings f ON f.claim_id = gt.claim_id AND f.rule_id = gt.rule_id;

-- =====================================================================
-- Privileges (least privilege)
-- =====================================================================
GRANT USAGE ON SCHEMA app   TO cg_app_rw, cg_readonly;
GRANT USAGE ON SCHEMA audit TO cg_app_rw, cg_audit_append, cg_readonly;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA app TO cg_app_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA app TO cg_app_rw;
GRANT SELECT ON ALL TABLES IN SCHEMA app TO cg_readonly;

-- Tables created by FUTURE migrations (same owner) get the same rights automatically.
-- Without this you hit "permission denied" after every new migration.
ALTER DEFAULT PRIVILEGES IN SCHEMA app GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO cg_app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA app GRANT USAGE, SELECT ON SEQUENCES TO cg_app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA app GRANT SELECT ON TABLES TO cg_readonly;

-- audit: nobody gets UPDATE/DELETE/TRUNCATE (triggers enforce it even for owners)
GRANT SELECT ON ALL TABLES IN SCHEMA audit TO cg_app_rw, cg_readonly;
GRANT SELECT, INSERT ON audit.events, audit.anchors TO cg_audit_append;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA audit TO cg_audit_append;
-- Single-service layout (Python only): GRANT cg_audit_append TO <the one login user>;
-- Split layout (Nest + Python engine): the engine logs in as a user holding ONLY cg_audit_append.


-- =====================================================================
-- Post-migration smoke checks (run manually)
-- =====================================================================
--  SELECT count(*) FROM information_schema.tables WHERE table_schema IN ('app','audit');   -- 17 rows = 15 tables + 2 views
--  WARNING: the test INSERT below can never be deleted (append-only). Only run it on a throwaway dev DB.
--  INSERT INTO audit.events (idx, ts_iso, ts, event_type, claim_id, actor, payload_canonical, payload, prev_hash, entry_hash)
--    VALUES (0, '2026-01-01T00:00:00+00:00', '2026-01-01', 'test', 'X', 'system', '{}', '{}', repeat('0',64), repeat('a',64));  -- OK
--  UPDATE audit.events SET actor = 'x';        -- must FAIL (append-only)
--  DELETE FROM audit.events;                    -- must FAIL
--  TRUNCATE audit.events;                       -- must FAIL
--  Then wipe the dev DB:  DROP SCHEMA app, audit CASCADE;   (dev only, never in prod)
