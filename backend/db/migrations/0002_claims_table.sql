-- One row per imported claim (security review finding 3, plan P1.1).
--
-- Until now every imported claim and its results lived in the single app.ingestion_state row,
-- so each read and each upload rewrote one ever-growing JSON document (38 MB after one large
-- upload). Claims move to app.claims; ingestion_state keeps only the latest upload's batch id,
-- its recent rejections and its warning. payer_id, provider_id and policy_id are plain columns
-- so lists can filter on them and row-level security can scope by payer later (plan P3.3).

CREATE TABLE app.claims (
  claim_id       text PRIMARY KEY CHECK (length(claim_id) BETWEEN 1 AND 128),
  seq            bigint NOT NULL UNIQUE,              -- first-upload order: lists and paging follow it
  payer_id       text,
  provider_id    text,
  policy_id      text,
  claim          jsonb NOT NULL,
  evaluation     jsonb NOT NULL,
  fhir_findings  jsonb,                                -- FHIR conversion findings, for FHIR uploads
  version        integer NOT NULL DEFAULT 1 CHECK (version >= 1),
  batch_id       text NOT NULL,                        -- the upload that last wrote this row
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX claims_payer_idx ON app.claims (payer_id);

CREATE FUNCTION app.touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END $$;
CREATE TRIGGER claims_touch BEFORE UPDATE ON app.claims
  FOR EACH ROW EXECUTE FUNCTION app.touch_updated_at();

GRANT SELECT, INSERT, UPDATE, DELETE ON app.claims TO cg_app_rw;
GRANT SELECT ON app.claims TO cg_readonly;

-- Move the claims out of the old document, in the order they were first uploaded.
INSERT INTO app.claims (claim_id, seq, payer_id, provider_id, policy_id, claim, evaluation, fhir_findings, batch_id)
SELECT item.claim ->> 'claim_id',
       item.n,
       item.claim ->> 'payer_id',
       item.claim ->> 'provider_id',
       item.claim ->> 'policy_id',
       item.claim,
       COALESCE(state.response -> 'evaluations' -> (item.claim ->> 'claim_id'), '[]'::jsonb),
       (SELECT finding -> 'findings'
          FROM jsonb_array_elements(COALESCE(state.response -> 'fhir_findings', '[]'::jsonb)) AS finding
         WHERE finding ->> 'claim_id' = item.claim ->> 'claim_id'
         LIMIT 1),
       COALESCE(state.response ->> 'batch_id', '')
  FROM app.ingestion_state AS state,
       jsonb_array_elements(COALESCE(state.response -> 'claims', '[]'::jsonb)) WITH ORDINALITY AS item(claim, n)
 WHERE item.claim ->> 'claim_id' IS NOT NULL;

UPDATE app.ingestion_state
   SET response = response - 'claims' - 'evaluations' - 'fhir_findings';
