"""PostgreSQL outages are detected once and then fail fast, and the API answers them with a 503."""

import os
import sys
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

import psycopg

from db.connection import (
    RETRY_AFTER_SECONDS,
    Database,
    DatabaseNotConfigured,
    DatabaseUnavailable,
    database_url,
    normalize_url,
)
from tests.pg_support import requires_postgres, throwaway_url


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakePool:
    """Fails while `down` is true, otherwise hands out a stand-in connection."""

    def __init__(self):
        self.down = False
        self.attempts = 0

    @contextmanager
    def connection(self):
        self.attempts += 1
        if self.down:
            raise psycopg.OperationalError("connection refused")
        yield object()


class OutageDetectionTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.pool = FakePool()
        self.database = Database("postgresql://x/claimguard", pool_factory=lambda url: self.pool, clock=self.clock)

    def test_first_failure_marks_down_and_later_calls_fail_without_trying(self):
        self.pool.down = True
        with self.assertRaises(DatabaseUnavailable):
            with self.database.connection():
                pass
        self.assertFalse(self.database.available)
        for _ in range(3):
            with self.assertRaises(DatabaseUnavailable):
                with self.database.connection():
                    pass
        self.assertEqual(self.pool.attempts, 1)

    def test_postgres_is_tried_again_after_the_window(self):
        self.pool.down = True
        with self.assertRaises(DatabaseUnavailable):
            with self.database.connection():
                pass
        self.pool.down = False
        self.clock.now += RETRY_AFTER_SECONDS
        self.assertTrue(self.database.available)
        with self.database.connection() as connection:
            self.assertIsNotNone(connection)
        self.assertEqual(self.pool.attempts, 2)

    def test_deadlocks_and_lock_timeouts_are_not_outages(self):
        for error in (psycopg.errors.DeadlockDetected("deadlock"), psycopg.errors.LockNotAvailable("lock")):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)):
                    with self.database.connection():
                        raise error
                self.assertTrue(self.database.available)

    def test_sql_errors_are_not_outages(self):
        with self.assertRaises(psycopg.errors.UniqueViolation):
            with self.database.connection():
                raise psycopg.errors.UniqueViolation("duplicate key")
        self.assertTrue(self.database.available)


class ConfigurationTest(unittest.TestCase):
    def test_database_url_is_required(self):
        with mock.patch.dict(os.environ, {"DATABASE_URL": ""}):
            with self.assertRaises(DatabaseNotConfigured):
                database_url()

    def test_sqlalchemy_style_urls_are_accepted(self):
        self.assertEqual(
            normalize_url("postgresql+psycopg://u:p@h:5432/db"), "postgresql://u:p@h:5432/db"
        )


class ApiResponseTest(unittest.TestCase):
    def test_outage_is_answered_with_503_and_retry_after(self):
        import asyncio
        import json

        from api_app.main import create_app

        app = create_app(load_models_from_environment=False, database_url="postgresql://unused/claimguard_test")  # no lifespan: nothing opens
        handler = app.exception_handlers[DatabaseUnavailable]
        response = asyncio.run(handler(None, DatabaseUnavailable("down")))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Retry-After"], str(int(RETRY_AFTER_SECONDS)))
        self.assertEqual(json.loads(response.body)["code"], "database_unavailable")


@requires_postgres
class RealOutageTest(unittest.TestCase):
    def test_unreachable_server_fails_fast_after_the_first_attempt(self):
        dead = Database("postgresql://postgres:x@127.0.0.1:1/claimguard_test")
        self.addCleanup(dead.close)
        started = time.monotonic()
        with self.assertRaises(DatabaseUnavailable):
            with dead.connection():
                pass
        first = time.monotonic() - started
        started = time.monotonic()
        with self.assertRaises(DatabaseUnavailable):
            with dead.connection():
                pass
        self.assertLess(time.monotonic() - started, 0.05)
        self.assertLess(first, 10)

    def test_query_errors_that_psycopg_calls_operational_are_not_outages(self):
        # Deadlocks, serialization failures, lock timeouts and cancelled queries are all
        # psycopg.OperationalError subclasses, but the server is up: they must reach the
        # caller unchanged and must not pause every other request.
        live = Database(throwaway_url())
        self.addCleanup(live.close)
        with self.assertRaises(psycopg.errors.QueryCanceled):
            with live.connection() as connection:
                connection.execute("SET LOCAL statement_timeout = '10ms'")
                connection.execute("SELECT pg_sleep(1)")
        self.assertTrue(live.available)
        with live.connection() as connection:
            self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)

    def test_connections_killed_by_a_restart_do_not_cause_a_false_outage(self):
        live = Database(throwaway_url())
        self.addCleanup(live.close)
        with live.connection() as connection:
            connection.execute("SELECT 1")
        # What a server restart does to every idle connection in the pool.
        with psycopg.connect(throwaway_url(), autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        time.sleep(0.2)
        with live.connection() as connection:
            self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)
        self.assertTrue(live.available)

    def test_reachable_server_commits(self):
        live = Database(throwaway_url())
        self.addCleanup(live.close)
        with live.connection() as connection:
            self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)



class TargetTest(unittest.TestCase):
    def test_connection_strings_are_never_taken_for_sqlite_file_names(self):
        from db.sql import is_postgres_target

        for target in ("postgresql://u:p@h/db", "postgres://h/db", "postgresql+psycopg://h/db",
                       "dbname=claimguard host=127.0.0.1", "host=db user=cg_app dbname=claimguard"):
            with self.subTest(target=target):
                self.assertTrue(is_postgres_target(target))
        for target in ("outputs/read_cache.sqlite3", ":memory:", Path("rules.sqlite3")):
            with self.subTest(target=target):
                self.assertFalse(is_postgres_target(target))


if __name__ == "__main__":
    unittest.main()
