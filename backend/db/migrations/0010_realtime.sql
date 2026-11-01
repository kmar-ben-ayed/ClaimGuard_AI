-- Real-time updates (docs/REALTIME.md): an outbox of small events and single-use socket tickets.
--
-- app.realtime_events: a change and its event commit in one transaction (the transactional
-- outbox), then pg_notify('cg_realtime', seq) wakes every API process, which reads the new rows
-- and sends them to its open sockets. A reconnecting client asks for the rows after the last
-- seq it saw. Rows hold ids, statuses, counts and hashes only (api_app/realtime/events.py
-- refuses anything else) and are pruned after a day.
--
-- app.ws_tickets: a WebSocket cannot carry the Authorization header, so a signed-in browser
-- first asks for a ticket (30 seconds, one use) and sends it as the socket's first message.
-- Only the ticket's SHA-256 is stored, with the account and the session it came from.

CREATE TABLE app.realtime_events (
  seq        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  type       text NOT NULL CHECK (type ~ '^[a-z_]+(\.[a-z_]+)?$' AND length(type) <= 64),
  topic      text NOT NULL CHECK (length(topic) BETWEEN 1 AND 160),
  claim_id   text CHECK (length(claim_id) <= 128),
  job_id     text CHECK (length(job_id) <= 128),
  -- Set for events only one account may receive (its own jobs, its own sessions).
  audience   text CHECK (length(audience) <= 128),
  data       jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK (octet_length(data::text) <= 2048)
);
CREATE INDEX realtime_events_created_idx ON app.realtime_events (created_at);

CREATE TABLE app.ws_tickets (
  ticket_hash  text PRIMARY KEY CHECK (ticket_hash ~ '^[0-9a-f]{64}$'),
  user_id      text NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
  session_hash text NOT NULL CHECK (session_hash ~ '^[0-9a-f]{64}$'),
  expires_at   timestamptz NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ws_tickets_expires_idx ON app.ws_tickets (expires_at);

GRANT SELECT, INSERT, DELETE ON app.realtime_events TO cg_app_rw;
GRANT SELECT, INSERT, DELETE ON app.ws_tickets TO cg_app_rw;

ALTER TABLE app.realtime_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.realtime_events FORCE ROW LEVEL SECURITY;
-- Any identity that changes data publishes its event in the same transaction; only the app's own
-- hub (the "system" identity) reads events back, filters them by role and topic, and prunes them.
CREATE POLICY realtime_events_publish ON app.realtime_events FOR INSERT WITH CHECK (app.cg_reads());
CREATE POLICY realtime_events_read ON app.realtime_events FOR SELECT USING (app.cg_role() = 'system');
CREATE POLICY realtime_events_prune ON app.realtime_events FOR DELETE USING (app.cg_role() = 'system');

ALTER TABLE app.ws_tickets ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.ws_tickets FORCE ROW LEVEL SECURITY;
CREATE POLICY ws_tickets_system ON app.ws_tickets FOR ALL
  USING (app.cg_role() = 'system') WITH CHECK (app.cg_role() = 'system');
