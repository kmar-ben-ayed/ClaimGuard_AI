ALTER TABLE app.ruleset_versions
  DROP CONSTRAINT ruleset_versions_content_hash_key;

CREATE INDEX ruleset_versions_content_hash_idx
  ON app.ruleset_versions (content_hash);
