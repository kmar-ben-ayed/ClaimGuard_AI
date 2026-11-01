-- With a master key, a client address is stored as "<pepper id>:<hex>" (keys.hashing, plan P2.4),
-- so a pepper rotation can tell old hashes from new ones (review G3). The original check only
-- allowed a bare SHA-256, so a wrong password failed with a constraint error instead of counting.
ALTER TABLE app.login_failures DROP CONSTRAINT login_failures_client_hash_check;
ALTER TABLE app.login_failures ADD CONSTRAINT login_failures_client_hash_check
  CHECK (client_hash ~ '^(p[0-9a-f]{8}:)?[0-9a-f]{64}$');
