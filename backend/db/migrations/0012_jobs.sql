-- Background jobs (docs/REALTIME.md, "Jobs"): uploads processed in the background, and
-- explanations of every FAIL / UNABLE_TO_ASSESS finding for a set of claims.
--
-- app.jobs: one row per job, read by GET /api/v1/jobs/{job_id}, so a job survives a page reload.
-- The request (an upload's content) is kept encrypted (keys.vault) only until the job ends. A job
-- whose process stopped mid-run is marked failed ("interrupted") once its heartbeat is stale:
-- never left running, never silently lost.
--
-- app.claim_explanations: the newest explanation per claim and rule, encrypted, with where it
-- came from (the engine's fallback text, or a model explanation that passed the guards). Live
-- events only say that one is ready; the text is fetched here over REST.

CREATE TABLE app.jobs (
  job_id        text PRIMARY KEY CHECK (job_id ~ '^job-[0-9a-f]{32}$'),
  kind          text NOT NULL CHECK (kind IN ('ingest', 'explain')),
  state         text NOT NULL CHECK (state IN ('queued', 'running', 'succeeded', 'failed')),
  owner_user_id text,                                  -- the signed-in account (events go to it)
  owner_actor   text NOT NULL CHECK (length(owner_actor) BETWEEN 1 AND 320),
  owner_role    text NOT NULL CHECK (owner_role IN ('reviewer', 'administrator')),
  fingerprint   text NOT NULL CHECK (length(fingerprint) <= 200),
  request       text,                                  -- encrypted; cleared when the job ends
  total         integer NOT NULL DEFAULT 0 CHECK (total >= 0),
  processed     integer NOT NULL DEFAULT 0 CHECK (processed >= 0),
  accepted      integer NOT NULL DEFAULT 0 CHECK (accepted >= 0),
  rejected      integer NOT NULL DEFAULT 0 CHECK (rejected >= 0),
  explained_llm      integer NOT NULL DEFAULT 0 CHECK (explained_llm >= 0),
  explained_fallback integer NOT NULL DEFAULT 0 CHECK (explained_fallback >= 0),
  rejected_reasons jsonb NOT NULL DEFAULT '{}',          -- {reason code: count}, for a reattached page
  result_key    text,                                  -- an upload's stored result (ingestion cache)
  failure       text CHECK (length(failure) <= 64),
  created_at    timestamptz NOT NULL DEFAULT now(),
  started_at    timestamptz,
  finished_at   timestamptz,
  heartbeat_at  timestamptz
);
CREATE INDEX jobs_queue_idx ON app.jobs (state, created_at);
CREATE INDEX jobs_owner_idx ON app.jobs (owner_actor, state);
CREATE INDEX jobs_fingerprint_idx ON app.jobs (kind, fingerprint);

CREATE TABLE app.claim_explanations (
  claim_id      text NOT NULL CHECK (length(claim_id) BETWEEN 1 AND 128),
  rule_id       text NOT NULL CHECK (length(rule_id) BETWEEN 1 AND 32),
  source        text NOT NULL CHECK (source IN ('fallback', 'llm')),
  claim_sha256  text NOT NULL CHECK (claim_sha256 ~ '^[0-9a-f]{64}$'),
  rules_version text NOT NULL,
  explanation   text NOT NULL,                         -- encrypted JSON (keys.vault)
  job_id        text REFERENCES app.jobs (job_id) ON DELETE SET NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (claim_id, rule_id)
);

GRANT SELECT, INSERT, UPDATE ON app.jobs TO cg_app_rw;
GRANT SELECT, INSERT, UPDATE ON app.claim_explanations TO cg_app_rw;

-- Everyone who reads claims may read jobs and explanations (the API narrows a reviewer to their
-- own jobs); reviewers and administrators create them; the runner works as the system.
ALTER TABLE app.jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.jobs FORCE ROW LEVEL SECURITY;
CREATE POLICY jobs_read ON app.jobs FOR SELECT USING (app.cg_reads());
CREATE POLICY jobs_create ON app.jobs FOR INSERT WITH CHECK (app.cg_reviews());
CREATE POLICY jobs_update ON app.jobs FOR UPDATE USING (app.cg_reviews()) WITH CHECK (app.cg_reviews());

ALTER TABLE app.claim_explanations ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.claim_explanations FORCE ROW LEVEL SECURITY;
CREATE POLICY claim_explanations_read ON app.claim_explanations FOR SELECT USING (app.cg_reads());
CREATE POLICY claim_explanations_write ON app.claim_explanations FOR INSERT WITH CHECK (app.cg_reviews());
CREATE POLICY claim_explanations_update ON app.claim_explanations FOR UPDATE
  USING (app.cg_reviews()) WITH CHECK (app.cg_reviews());
