-- Publicly verifiable, forward-secure stamps over the audit chain (security plan P2.2, review G1/G2).
--
-- Each API process signs with an epoch key: an Ed25519 key generated at random, held only in
-- memory, and dropped when its epoch ends (an hour by default). Its public key is recorded here,
-- certified by the audit root key (derived from the master key, its public half pinned outside
-- the database) and, when the previous epoch ended in the same process, by that epoch's key too.
-- Stamps sign (event count, head hash) at regular points and when an epoch closes; each stamp
-- links to the previous one. An auditor checks everything with public keys only.

CREATE TABLE audit.epoch_keys (
  epoch_id            bigint PRIMARY KEY CHECK (epoch_id >= 1),
  public_key          text NOT NULL CHECK (public_key ~ '^[0-9a-f]{64}$'),
  opened_at           text NOT NULL,                  -- the exact signed timestamp
  opened_after_event  bigint NOT NULL CHECK (opened_after_event >= 0),
  root_signature      text NOT NULL CHECK (root_signature ~ '^[0-9a-f]{128}$'),
  previous_signature  text CHECK (previous_signature ~ '^[0-9a-f]{128}$'),
  created_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE audit.stamps (
  stamp_id             bigint PRIMARY KEY CHECK (stamp_id >= 1),   -- 1, 2, 3... with no gaps
  epoch_id             bigint NOT NULL REFERENCES audit.epoch_keys(epoch_id),
  kind                 text NOT NULL CHECK (kind IN ('open', 'checkpoint', 'close')),
  event_count          bigint NOT NULL CHECK (event_count >= 0),
  head_hash            text NOT NULL CHECK (head_hash ~ '^[0-9a-f]{64}$'),
  stamped_at           text NOT NULL,
  previous_stamp_hash  text NOT NULL CHECK (previous_stamp_hash ~ '^[0-9a-f]{64}$'),
  signature            text NOT NULL CHECK (signature ~ '^[0-9a-f]{128}$'),
  created_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX stamps_epoch_idx ON audit.stamps (epoch_id);

CREATE TRIGGER epoch_keys_no_update_delete BEFORE UPDATE OR DELETE ON audit.epoch_keys
  FOR EACH ROW EXECUTE FUNCTION audit.forbid_mutation();
CREATE TRIGGER epoch_keys_no_truncate BEFORE TRUNCATE ON audit.epoch_keys
  FOR EACH STATEMENT EXECUTE FUNCTION audit.forbid_mutation();
CREATE TRIGGER stamps_no_update_delete BEFORE UPDATE OR DELETE ON audit.stamps
  FOR EACH ROW EXECUTE FUNCTION audit.forbid_mutation();
CREATE TRIGGER stamps_no_truncate BEFORE TRUNCATE ON audit.stamps
  FOR EACH STATEMENT EXECUTE FUNCTION audit.forbid_mutation();

GRANT SELECT, INSERT ON audit.epoch_keys, audit.stamps TO cg_audit_append;
GRANT SELECT ON audit.epoch_keys, audit.stamps TO cg_app_rw, cg_readonly;
