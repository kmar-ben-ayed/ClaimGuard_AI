"""The PostgreSQL schema migrates cleanly and enforces its own invariants."""

import unittest

from tests.pg_support import psycopg, requires_postgres, reset_schema

GENESIS = "0" * 64
EXPECTED_TABLES = {
    ("app", "users"), ("app", "sessions"), ("app", "login_failures"), ("app", "user_invitations"),
    ("app", "invitation_email_outbox"), ("app", "ingestion_state"), ("app", "claims"), ("app", "rate_limits"),
    ("app", "ingestion_fingerprints"), ("app", "claim_workflow"),
    ("app", "rule_spec_revisions"), ("app", "active_rule_specs"), ("app", "rule_drafts"),
    ("app", "evidence_documents"), ("app", "evidence_passages"),
    ("app", "realtime_events"), ("app", "ws_tickets"),
    ("app", "jobs"), ("app", "claim_explanations"), ("app", "claim_presence"),
    ("app", "learning_feedback"), ("app", "learning_fix_patterns"), ("app", "learning_proposals"),
    ("app", "user_onboarding"),
    ("audit", "events"), ("audit", "anchors"), ("audit", "epoch_keys"), ("audit", "stamps"),
}


def _event(idx: int, prev_hash: str, entry_hash: str) -> tuple:
    return (idx, "2026-10-20T00:00:00+00:00", "test", "CLM-1", "system", "{}", "{}", prev_hash, entry_hash)


INSERT_EVENT = (
    "INSERT INTO audit.events (idx, ts_iso, event_type, claim_id, actor, payload_canonical, payload, "
    "prev_hash, entry_hash) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)"
)


@requires_postgres
class SchemaTest(unittest.TestCase):
    def setUp(self):
        self.url = reset_schema()
        self.connection = psycopg.connect(self.url)
        self.addCleanup(self.connection.close)

    def test_migration_creates_every_table_and_is_idempotent(self):
        from db.migrate import migrate

        rows = self.connection.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_schema IN ('app', 'audit') AND table_type = 'BASE TABLE'"
        ).fetchall()
        self.assertEqual(set(rows), EXPECTED_TABLES)
        self.assertEqual(migrate(self.url), [])

    def test_audit_events_are_append_only(self):
        self.connection.execute(INSERT_EVENT, _event(0, GENESIS, "a" * 64))
        self.connection.commit()
        for statement in ("UPDATE audit.events SET actor = 'x'", "DELETE FROM audit.events", "TRUNCATE audit.events"):
            with self.subTest(statement=statement):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    self.connection.execute(statement)
                self.connection.rollback()

    def test_audit_chain_cannot_fork_or_skip(self):
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.connection.execute(INSERT_EVENT, _event(1, GENESIS, "a" * 64))
        self.connection.rollback()
        self.connection.execute(INSERT_EVENT, _event(0, GENESIS, "a" * 64))
        self.connection.commit()
        for bad in (_event(1, "b" * 64, "c" * 64), _event(2, "a" * 64, "c" * 64)):
            with self.subTest(event=bad[0]):
                with self.assertRaises(psycopg.errors.CheckViolation):
                    self.connection.execute(INSERT_EVENT, bad)
                self.connection.rollback()
        self.connection.execute(INSERT_EVENT, _event(1, "a" * 64, "c" * 64))
        self.connection.commit()

    def test_several_events_can_be_appended_in_one_transaction(self):
        # The logger appends a batch at a time; each row must see the one before it.
        with self.connection.cursor() as cursor:
            cursor.executemany(INSERT_EVENT, [
                _event(0, GENESIS, "a" * 64), _event(1, "a" * 64, "b" * 64), _event(2, "b" * 64, "c" * 64),
            ])
        self.connection.commit()
        self.assertEqual(self.connection.execute("SELECT count(*) FROM audit.events").fetchone()[0], 3)

    def test_rule_spec_revisions_are_append_only(self):
        self.connection.execute(
            "INSERT INTO app.rule_spec_revisions VALUES "
            "('R001', 1, 'reference', %s, %s, now(), 'reference-seed', '{}', '{}')",
            ("a" * 64, "b" * 64),
        )
        self.connection.commit()
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.connection.execute("UPDATE app.rule_spec_revisions SET origin = 'agent'")
        self.connection.rollback()

    def test_invitations_never_grant_administrator(self):
        self.connection.execute(
            "INSERT INTO app.users (user_id, email, display_name, role, password_hash) "
            "VALUES (%s, 'admin@example.org', 'Admin', 'administrator', 'x')",
            ("a" * 32,),
        )
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.connection.execute(
                "INSERT INTO app.user_invitations (email, display_name, role, token_hash, invited_by, invited_by_actor, expires_at) "
                "VALUES ('new@example.org', 'New', 'administrator', %s, %s, 'admin@example.org', now() + interval '1 day')",
                ("c" * 64, "a" * 32),
            )
        self.connection.rollback()

    def test_application_login_cannot_alter_schema_or_audit(self):
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        with psycopg.connect(self.url, autocommit=True) as owner:
            owner.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cg_app_test') THEN "
                "CREATE ROLE cg_app_test LOGIN PASSWORD 'cg_app_test'; END IF; END $$"
            )
            owner.execute("GRANT cg_app_rw, cg_audit_append TO cg_app_test")
            owner.execute("GRANT CONNECT ON DATABASE " + conninfo_to_dict(self.url)["dbname"] + " TO cg_app_test")
        app_url = make_conninfo(self.url, user="cg_app_test", password="cg_app_test")
        with psycopg.connect(app_url) as app:
            # Row-level security (migration 0004): the app says who is acting, as db.connection does.
            app.execute("SELECT set_config('claimguard.role', 'system', false)")
            app.execute(
                "INSERT INTO app.users (user_id, email, display_name, role, password_hash) "
                "VALUES (%s, 'reviewer@example.org', 'Reviewer', 'reviewer', 'x')",
                ("b" * 32,),
            )
            app.execute(INSERT_EVENT, _event(0, GENESIS, "a" * 64))
            app.commit()
            for statement in (
                "DROP TABLE app.users",
                "ALTER TABLE app.users ADD COLUMN x text",
                "CREATE TABLE app.extra (id int)",
                "UPDATE audit.events SET actor = 'x'",
                "DELETE FROM audit.events",
            ):
                with self.subTest(statement=statement):
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                        app.execute(statement)
                    app.rollback()

    def test_emails_must_be_stored_normalized(self):
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.connection.execute(
                "INSERT INTO app.users (user_id, email, display_name, role, password_hash) "
                "VALUES (%s, 'Admin@Example.org', 'Admin', 'administrator', 'x')",
                ("a" * 32,),
            )
        self.connection.rollback()


if __name__ == "__main__":
    unittest.main()
