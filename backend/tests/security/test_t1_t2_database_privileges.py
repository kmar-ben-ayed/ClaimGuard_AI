"""T1 / T2: what the API's database login can do directly in SQL (finding 5, plans P3.1, P3.2, P3.3).

The app login gets the roles the migrations grant the API (cg_app_rw, cg_audit_append), as in
production, and acts as whoever the claimguard.role setting names (db/connection.py sets it on
every connection). Before the fix it could read and change every app.* table with no identity,
and the schema owner in docker-compose.yml was the cluster superuser, who can switch the audit
triggers off (session_replication_role = replica)."""

import re
import tempfile
import unittest
from urllib.parse import urlsplit, urlunsplit

from tests import pg_support
from tests.security.support import closing_database, repo_path

APP_LOGIN = "cg_sectest_app"
APP_PASSWORD = "sectest-app-password"
ADMIN_ID, REVIEWER_ID, AUDITOR_ID = "a" * 32, "b" * 32, "c" * 32


def _as_app_login(url: str) -> str:
    parts = urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, f"{APP_LOGIN}:{APP_PASSWORD}@{host}", parts.path, parts.query, parts.fragment))


@pg_support.requires_postgres
class AppLoginTests(unittest.TestCase):
    def setUp(self):
        psycopg = pg_support.psycopg
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.owner_url = closing_database(self, self.temp_dir.name)
        with psycopg.connect(self.owner_url, autocommit=True) as owner:
            if not owner.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_LOGIN,)).fetchone():
                owner.execute(f"CREATE ROLE {APP_LOGIN} LOGIN PASSWORD '{APP_PASSWORD}'")
            owner.execute(f"GRANT cg_app_rw, cg_audit_append TO {APP_LOGIN}")
            owner.execute(
                "INSERT INTO app.users (user_id, email, display_name, role, password_hash) VALUES "
                f"('{ADMIN_ID}', 'admin@sectest.example', 'Admin', 'administrator', 'h'), "
                f"('{REVIEWER_ID}', 'reviewer@sectest.example', 'Reviewer', 'reviewer', 'h'), "
                f"('{AUDITOR_ID}', 'auditor@sectest.example', 'Auditor', 'auditor', 'h')")
            owner.execute("INSERT INTO app.claim_workflow (claim_id, state, record) VALUES ('CG-1', 'PENDING_REVIEW', '{}')")
            owner.execute("INSERT INTO app.claims (claim_id, seq, payer_id, claim, evaluation, batch_id) VALUES "
                          "('CG-1', 1, 'PAYER-A', '{}', '[]', 'b'), ('CG-2', 2, 'PAYER-B', '{}', '[]', 'b')")
        self.app_url = _as_app_login(self.owner_url)

    def run_as(self, role: str | None, statement: str, actor: str = "", payers: str = ""):
        with pg_support.psycopg.connect(self.app_url, autocommit=True) as app:
            if role is not None:
                app.execute("SELECT set_config('claimguard.role', %s, false), set_config('claimguard.actor', %s, false), "
                            "set_config('claimguard.payers', %s, false)", (role, actor, payers))
            cursor = app.execute(statement)
            return len(cursor.fetchall()) if cursor.description else cursor.rowcount

    def assertRefused(self, role: str | None, statement: str):
        with self.assertRaises(pg_support.psycopg.Error):
            self.run_as(role, statement)

    # ---------------------------------------------------------------- the audit log (T1)

    def test_the_app_login_cannot_rewrite_or_delete_audit_events(self):
        self.assertRefused("system", "UPDATE audit.events SET actor = 'someone-else'")
        self.assertRefused("system", "DELETE FROM audit.events")
        self.assertRefused("system", "TRUNCATE audit.events")

    def test_the_app_login_cannot_switch_the_audit_triggers_off(self):
        self.assertRefused("system", "ALTER TABLE audit.events DISABLE TRIGGER USER")
        self.assertRefused("system", "SET session_replication_role = replica")
        self.assertRefused("system", "ALTER TABLE app.users DISABLE ROW LEVEL SECURITY")

    # ---------------------------------------------------------------- row-level security (T2)

    def test_with_no_identity_the_app_login_reads_no_users(self):
        self.assertEqual(self.run_as(None, "SELECT user_id FROM app.users"), 0)

    def test_with_no_identity_the_app_login_cannot_change_roles(self):
        self.assertEqual(self.run_as(None, "UPDATE app.users SET role = 'administrator'"), 0)

    def test_with_no_identity_nothing_is_visible_or_writable(self):
        self.assertEqual(self.run_as(None, "SELECT * FROM app.claim_workflow"), 0)
        self.assertEqual(self.run_as(None, "SELECT * FROM app.claims"), 0)
        self.assertRefused(None, "INSERT INTO app.claim_workflow VALUES ('CG-2', 'X', '{}')")

    def test_each_role_reads_and_writes_only_what_it_may(self):
        cases = [
            ("auditor", "SELECT * FROM app.claim_workflow", 1),
            ("auditor", "UPDATE app.claim_workflow SET state = 'READY_TO_SUBMIT'", 0),
            ("reviewer", "UPDATE app.claim_workflow SET state = 'READY_TO_SUBMIT'", 1),
            ("reviewer", "DELETE FROM app.claim_workflow", 0),
            ("reviewer", "SELECT * FROM app.users", 1),       # their own account only
            ("reviewer", "UPDATE app.users SET role = 'administrator'", 0),
            ("auditor", "SELECT * FROM app.sessions", 0),
            ("administrator", "SELECT * FROM app.users", 3),
            ("system", "SELECT * FROM app.users", 3),
        ]
        actors = {"reviewer": "reviewer@sectest.example", "auditor": "auditor@sectest.example"}
        for role, statement, expected in cases:
            with self.subTest(role=role, statement=statement):
                self.assertEqual(self.run_as(role, statement, actor=actors.get(role, "")), expected)
        self.assertRefused("auditor", "INSERT INTO app.claim_workflow VALUES ('CG-3', 'X', '{}')")
        self.assertRefused("reviewer", "INSERT INTO app.rule_drafts (draft_id, rule_id, state, created_at, record) "
                                       "VALUES ('d1', 'R999', 'draft', now(), '{}')")

    def test_claims_can_be_scoped_to_payers(self):
        self.assertEqual(self.run_as("reviewer", "SELECT * FROM app.claims"), 2)  # one insurer: every payer
        self.assertEqual(self.run_as("reviewer", "SELECT * FROM app.claims", payers="PAYER-A"), 1)
        self.assertEqual(self.run_as("reviewer", "UPDATE app.claims SET version = 2 WHERE claim_id = 'CG-2'",
                                     payers="PAYER-A"), 0)
        with pg_support.psycopg.connect(self.app_url, autocommit=True) as app:
            app.execute("SELECT set_config('claimguard.role', 'reviewer', false), set_config('claimguard.payers', 'PAYER-A', false)")
            with self.assertRaises(pg_support.psycopg.Error):
                app.execute("INSERT INTO app.claims (claim_id, seq, payer_id, claim, evaluation, batch_id) "
                            "VALUES ('CG-9', 9, 'PAYER-B', '{}', '[]', 'b')")

    def test_sign_in_and_session_checks_see_one_account_only(self):
        """P3.2: sign-in looks the account up through the SECURITY DEFINER function and may touch only it."""
        email = "reviewer@sectest.example"
        self.assertEqual(self.run_as("signin", "SELECT * FROM app.users", actor=email), 1)
        self.assertEqual(self.run_as("signin", f"SELECT * FROM app.auth_lookup('{email}')", actor=email), 1)
        self.assertEqual(self.run_as("signin", "UPDATE app.users SET failed_logins = 1", actor=email), 1)  # its own row only
        self.assertEqual(self.run_as("signin", "SELECT * FROM app.claim_workflow", actor=email), 0)
        self.assertRefused("signin", f"INSERT INTO app.sessions (token_hash, user_id, expires_at) "
                                     f"VALUES (repeat('9', 64), '{ADMIN_ID}', now() + interval '1 hour')")
        with pg_support.psycopg.connect(self.owner_url, autocommit=True) as owner:
            owner.execute(f"INSERT INTO app.sessions (token_hash, user_id, expires_at) VALUES "
                          f"(repeat('1', 64), '{REVIEWER_ID}', now() + interval '1 hour'), "
                          f"(repeat('2', 64), '{ADMIN_ID}', now() + interval '1 hour')")
        self.assertEqual(self.run_as("session", "SELECT * FROM app.sessions", actor="1" * 64), 1)
        self.assertEqual(self.run_as("session", "SELECT * FROM app.users", actor="1" * 64), 1)
        self.assertEqual(self.run_as("session", "DELETE FROM app.sessions", actor="1" * 64), 1)  # its own session only

    def test_the_identity_never_leaks_into_the_next_checkout(self):
        from db.connection import acting_as, database

        db = database(self.app_url)
        self.addCleanup(db.close)
        with acting_as("administrator", "admin@sectest.example"):
            with db.connection() as connection:
                self.assertEqual(len(connection.execute("SELECT * FROM app.users").fetchall()), 3)
        with db.connection() as connection:  # the same pooled connection, no identity now
            self.assertEqual(len(connection.execute("SELECT * FROM app.users").fetchall()), 0)


class ComposeOwnerTests(unittest.TestCase):
    def test_the_schema_owner_is_not_the_database_superuser(self):
        compose = repo_path("docker-compose.yml").read_text(encoding="utf-8")
        db_service = compose.split("\n  db:\n", 1)[1].split("\n  backend:\n", 1)[0]
        superuser = re.search(r"POSTGRES_USER:\s*(\S+)", db_service).group(1)
        owner = re.search(r"MIGRATION_DATABASE_URL:\s*postgresql://([^:@]+)", compose).group(1)
        self.assertNotEqual(owner, superuser, "migrations run as the role the postgres image makes superuser")
