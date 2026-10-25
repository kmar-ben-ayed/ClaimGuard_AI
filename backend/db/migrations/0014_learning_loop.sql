-- Learning from reviewer overrides (docs/LEARNING.md): reviewers' verdicts on findings, the field
-- paths that fixed a finding, and the rule revisions proposed from repeated disagreement.
--
-- Nothing here holds a claim's values, a patient or member id, or free text: a review keeps its
-- action, the status the rule gave, the status the reviewer says it should have given and a
-- reason category; a fix pattern keeps JSON-pointer paths (array indexes as *), never values.
-- The audit log stays the record of every decision; these rows are counted from it as it happens.
--
-- Rules decide, AI explains, humans approve: a proposal only starts a draft through the existing
-- rule authoring pipeline (checks, comparison, administrator confirmation). Nothing here changes a
-- rule, a status, a severity or requires_human_review.

CREATE TABLE app.learning_feedback (
  feedback_id     text PRIMARY KEY CHECK (feedback_id ~ '^fb-[0-9a-f]{32}$'),
  rule_id         text NOT NULL CHECK (length(rule_id) BETWEEN 1 AND 32),
  rule_version    text NOT NULL CHECK (length(rule_version) BETWEEN 1 AND 80),
  claim_id        text NOT NULL CHECK (length(claim_id) BETWEEN 1 AND 128),
  action          text NOT NULL CHECK (action IN ('confirm_issue', 'dismiss_with_reason',
                                                  'request_information', 'mark_corrected_for_recheck')),
  status_given    text NOT NULL CHECK (status_given IN ('PASS', 'FAIL', 'UNABLE_TO_ASSESS',
                                                        'NOT_APPLICABLE', 'NOT_IMPLEMENTED')),
  expected_status text CHECK (expected_status IN ('PASS', 'FAIL', 'UNABLE_TO_ASSESS', 'NOT_APPLICABLE')),
  reason_category text CHECK (reason_category IN ('implementation_mismatch', 'rule_too_strict',
                                                  'missing_exception', 'data_entry_error',
                                                  'wrong_reference_data', 'other')),
  reviewer        text NOT NULL CHECK (length(reviewer) BETWEEN 1 AND 320),
  audit_index     bigint NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX learning_feedback_rule_idx ON app.learning_feedback (rule_id, rule_version, action);
CREATE INDEX learning_feedback_time_idx ON app.learning_feedback (created_at);

CREATE TABLE app.learning_fix_patterns (
  rule_id        text NOT NULL CHECK (length(rule_id) BETWEEN 1 AND 32),
  status_before  text NOT NULL CHECK (status_before IN ('FAIL', 'UNABLE_TO_ASSESS')),
  paths_sha256   text NOT NULL CHECK (paths_sha256 ~ '^[0-9a-f]{64}$'),
  paths          jsonb NOT NULL,                       -- sorted JSON pointers, e.g. ["/lines/*/authorization_id"]
  fixed_count    integer NOT NULL DEFAULT 0 CHECK (fixed_count >= 0),     -- edits after which the finding passed
  approved_count integer NOT NULL DEFAULT 0 CHECK (approved_count >= 0),  -- of those, claims then approved
  updated_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (rule_id, status_before, paths_sha256)
);

CREATE TABLE app.learning_proposals (
  proposal_id     text PRIMARY KEY CHECK (proposal_id ~ '^lp-[0-9a-f]{32}$'),
  rule_id         text NOT NULL CHECK (length(rule_id) BETWEEN 1 AND 32),
  rule_version    text NOT NULL CHECK (length(rule_version) BETWEEN 1 AND 80),
  kind            text NOT NULL CHECK (kind IN ('implementation', 'policy')),
  reason_category text NOT NULL,
  status_given    text NOT NULL,
  expected_status text NOT NULL,
  support         integer NOT NULL CHECK (support >= 0),
  reviewers       integer NOT NULL CHECK (reviewers >= 0),
  lower_bound     double precision NOT NULL,
  state           text NOT NULL CHECK (state IN ('open', 'drafting', 'ready', 'accepted', 'rejected', 'superseded')),
  draft_id        text CHECK (draft_id ~ '^[0-9a-f]{32}$'),
  decided_by      text CHECK (length(decided_by) <= 320),
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX learning_proposals_rule_idx ON app.learning_proposals (rule_id, state);
-- One live proposal per rule revision and cluster.
CREATE UNIQUE INDEX learning_proposals_live_idx ON app.learning_proposals
  (rule_id, rule_version, kind, reason_category, status_given, expected_status)
  WHERE state IN ('open', 'drafting', 'ready');

GRANT SELECT, INSERT ON app.learning_feedback TO cg_app_rw;
GRANT SELECT, INSERT, UPDATE ON app.learning_fix_patterns TO cg_app_rw;
GRANT SELECT, INSERT, UPDATE ON app.learning_proposals TO cg_app_rw;

-- Every role that reads claims reads the counts; reviewers and administrators add to them (their
-- own reviews and edits); a proposal is opened as the system and decided by an administrator.
ALTER TABLE app.learning_feedback ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.learning_feedback FORCE ROW LEVEL SECURITY;
CREATE POLICY learning_feedback_read ON app.learning_feedback FOR SELECT USING (app.cg_reads());
CREATE POLICY learning_feedback_write ON app.learning_feedback FOR INSERT WITH CHECK (app.cg_reviews());

ALTER TABLE app.learning_fix_patterns ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.learning_fix_patterns FORCE ROW LEVEL SECURITY;
CREATE POLICY learning_fix_patterns_read ON app.learning_fix_patterns FOR SELECT USING (app.cg_reads());
CREATE POLICY learning_fix_patterns_write ON app.learning_fix_patterns FOR INSERT WITH CHECK (app.cg_reviews());
CREATE POLICY learning_fix_patterns_update ON app.learning_fix_patterns FOR UPDATE
  USING (app.cg_reviews()) WITH CHECK (app.cg_reviews());

ALTER TABLE app.learning_proposals ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.learning_proposals FORCE ROW LEVEL SECURITY;
CREATE POLICY learning_proposals_read ON app.learning_proposals FOR SELECT USING (app.cg_reads());
CREATE POLICY learning_proposals_write ON app.learning_proposals FOR INSERT WITH CHECK (app.cg_administers());
CREATE POLICY learning_proposals_update ON app.learning_proposals FOR UPDATE
  USING (app.cg_administers()) WITH CHECK (app.cg_administers());
