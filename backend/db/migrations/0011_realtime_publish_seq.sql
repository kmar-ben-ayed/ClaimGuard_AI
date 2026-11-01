-- A producer publishing under its own identity (an administrator saving a rule draft, say) may
-- add an event but not read events back (only the hub's "system" identity may, migration 0010).
-- INSERT ... RETURNING would need that read, so events.publish inserts and then asks the
-- sequence for the value it just gave this session (currval), which needs USAGE on it.
GRANT USAGE ON SEQUENCE app.realtime_events_seq_seq TO cg_app_rw;
