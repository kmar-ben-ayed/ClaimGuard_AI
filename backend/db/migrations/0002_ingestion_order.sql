ALTER TABLE app.ingestion_batches
  ADD COLUMN claim_order text[] NOT NULL DEFAULT '{}';

ALTER TABLE app.ingestion_batches
  ADD COLUMN sequence bigint GENERATED ALWAYS AS IDENTITY;

CREATE UNIQUE INDEX ingestion_batches_sequence_idx
  ON app.ingestion_batches (sequence);
