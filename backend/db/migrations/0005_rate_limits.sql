-- Request budgets shared by every API process (security plan P4.3): one row per key and window.
-- Kept in PostgreSQL, so a restart or a second process does not reset a caller's count.
-- Keys never hold a raw address or email: callers are named by keyed hashes (keys.hashing).

CREATE TABLE app.rate_limits (
  key           text NOT NULL CHECK (length(key) BETWEEN 1 AND 200),
  window_start  bigint NOT NULL,          -- unix seconds, a multiple of the window length
  hits          integer NOT NULL DEFAULT 0 CHECK (hits >= 0),
  PRIMARY KEY (key, window_start)
);
CREATE INDEX rate_limits_window_idx ON app.rate_limits (window_start);

GRANT SELECT, INSERT, UPDATE, DELETE ON app.rate_limits TO cg_app_rw;

-- Counting is the app's own job (it runs as "system", before or after any caller is known).
ALTER TABLE app.rate_limits ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.rate_limits FORCE ROW LEVEL SECURITY;
CREATE POLICY rate_limits_system ON app.rate_limits FOR ALL
  USING (app.cg_role() = 'system') WITH CHECK (app.cg_role() = 'system');
