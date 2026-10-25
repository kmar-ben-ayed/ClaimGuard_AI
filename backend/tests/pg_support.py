"""PostgreSQL for the test suite: a throwaway server named by TEST_DATABASE_URL.

The database in TEST_DATABASE_URL must end in _test or _ci. Nothing else on that
server is touched except databases whose names start with it (its template and one
clone per app a test builds), which are dropped when the run ends.

Every app a test builds through create_app gets its own database cloned from a
migrated template, keyed by the folder of its audit_log_path: two apps built in the
same temporary folder (a "restart" in a test) share one database, exactly as they
shared the SQLite files there before.
"""

import atexit
import os
import sys
import threading
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "").strip()
NO_DATABASE_REASON = "set TEST_DATABASE_URL to a throwaway PostgreSQL database to run this test"

try:
    import psycopg
    from psycopg import sql as pgsql
    from psycopg.conninfo import conninfo_to_dict

    from db.connection import close_databases, normalize_url
    from db.migrate import migrate
except ImportError:  # the driver is optional when only SQLite-level tests run
    psycopg = None


def requires_postgres(test_case):
    reason = "psycopg is not installed" if psycopg is None else NO_DATABASE_REASON
    return unittest.skipUnless(psycopg is not None and TEST_DATABASE_URL, reason)(test_case)


def throwaway_url() -> str:
    url = normalize_url(TEST_DATABASE_URL)
    name = conninfo_to_dict(url).get("dbname", "")
    if not (name.endswith("_test") or name.endswith("_ci")):
        raise RuntimeError(
            f"Refusing to reset database {name!r}: TEST_DATABASE_URL must name a database ending in _test or _ci"
        )
    return url


def reset_schema() -> str:
    """Drop everything the migrations created in the base test database, then apply them again."""
    url = throwaway_url()
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS app CASCADE")
        connection.execute("DROP SCHEMA IF EXISTS audit CASCADE")
        connection.execute("DROP TABLE IF EXISTS public.schema_migrations")
    migrate(url)
    return url


# ------------------------------------------------------------------ one database per app

_lock = threading.Lock()
_databases: dict[str, str] = {}  # folder -> database url
_template_ready = False


def _base_name() -> str:
    return conninfo_to_dict(throwaway_url())["dbname"]


def url_for(name: str) -> str:
    """TEST_DATABASE_URL pointed at another database on the same server, as a postgresql:// URL."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(throwaway_url())
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment))


def _admin():
    return psycopg.connect(throwaway_url(), autocommit=True)


def _drop_clones(connection) -> None:
    prefix = _base_name() + "\\_"
    rows = connection.execute(
        "SELECT datname FROM pg_database WHERE datname LIKE %s", (prefix + "%",)
    ).fetchall()
    for (name,) in rows:
        connection.execute(pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(pgsql.Identifier(name)))


def _ensure_template() -> str:
    global _template_ready
    template = _base_name() + "_template"
    if not _template_ready:
        with _admin() as connection:
            _drop_clones(connection)  # leftovers from an interrupted run
            connection.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(template)))
        migrate(url_for(template))
        _template_ready = True
        atexit.register(_cleanup)
    return template


APP_LOGIN, APP_LOGIN_PASSWORD = "cg_test_app", "test-app-login"
_app_login_ready = False


def app_login_url(url: str) -> str:
    """The same database, through a login like production's cg_app: not a superuser, with the
    roles the migrations grant the API, so row-level security applies to apps under test."""
    global _app_login_ready
    from urllib.parse import urlsplit, urlunsplit

    with _lock:
        if not _app_login_ready:
            with _admin() as connection:
                exists = connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_LOGIN,)).fetchone()
                connection.execute(pgsql.SQL(("ALTER" if exists else "CREATE") + " ROLE {} LOGIN PASSWORD {}").format(
                    pgsql.Identifier(APP_LOGIN), pgsql.Literal(APP_LOGIN_PASSWORD)))
                connection.execute(pgsql.SQL("GRANT cg_app_rw, cg_audit_append TO {}").format(pgsql.Identifier(APP_LOGIN)))
            _app_login_ready = True
    parts = urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, f"{APP_LOGIN}:{APP_LOGIN_PASSWORD}@{host}", parts.path, parts.query, parts.fragment))


def database_for(folder: str) -> str:
    """The database for apps built in this folder, created on first use."""
    with _lock:
        if folder in _databases:
            return _databases[folder]
        template = _ensure_template()
        name = f"{_base_name()}_{len(_databases) + 1}"
        with _admin() as connection:
            connection.execute(
                pgsql.SQL("CREATE DATABASE {} TEMPLATE {}").format(pgsql.Identifier(name), pgsql.Identifier(template))
            )
        url = url_for(name)
        _databases[folder] = url
        return url


def _cleanup() -> None:
    close_databases()
    try:
        with _admin() as connection:
            _drop_clones(connection)
    except Exception:
        pass  # dropped again at the start of the next run


def isolate_test_apps() -> None:
    """Make every create_app call in the tests use a private database (see the module docstring).
    Tests import the app as api_app.main or as src.api_app.main: two module objects, both patched."""
    import importlib

    for module_name in ("api_app.main", "src.api_app.main"):
        main = importlib.import_module(module_name)
        real_create_app = getattr(main.create_app, "real", main.create_app)
        main.create_app = _isolated(real_create_app, main.BACKEND_ROOT)


def _isolated(real_create_app, default_root: Path):
    def create_app(*args, database_url=None, **kwargs):
        if database_url is None:
            if psycopg is None or not TEST_DATABASE_URL:
                raise unittest.SkipTest(NO_DATABASE_REASON)
            audit_log_path = kwargs.get("audit_log_path")
            folder = str(Path(audit_log_path).resolve().parent) if audit_log_path else str(
                Path(kwargs.get("backend_root") or default_root).resolve()
            )
            database_url = app_login_url(database_for(folder))
        return real_create_app(*args, database_url=database_url, **kwargs)

    create_app.real = real_create_app
    return create_app


# ------------------------------------------------------------------ inspecting an app's database


def app_database_url(audit_log_path: Path) -> str:
    """The database the tests gave apps built with this audit_log_path."""
    return database_for(str(Path(audit_log_path).resolve().parent))


def audit_events(audit_log_path: Path) -> list[dict]:
    """The audit chain an app built with this audit_log_path wrote, oldest first, as the
    JSONL ledger used to hold it (index, timestamp, event_type, claim_id, actor, payload...)."""
    import json

    with psycopg.connect(app_database_url(audit_log_path)) as connection:
        rows = connection.execute(
            "SELECT idx, ts_iso, event_type, claim_id, actor, payload_canonical, prev_hash, entry_hash "
            "FROM audit.events ORDER BY idx"
        ).fetchall()
    return [
        {"index": idx, "timestamp": ts, "event_type": event_type, "claim_id": claim_id, "actor": actor,
         "payload": json.loads(payload), "prev_hash": prev_hash, "entry_hash": entry_hash}
        for idx, ts, event_type, claim_id, actor, payload, prev_hash, entry_hash in rows
    ]


def tamper_audit_event(audit_log_path: Path, index: int, payload: dict) -> None:
    """What an attacker with superuser access could do: rewrite one event behind the
    append-only triggers (session_replication_role = replica skips them)."""
    import json

    with psycopg.connect(app_database_url(audit_log_path), autocommit=True) as connection:
        connection.execute("SET session_replication_role = replica")
        connection.execute(
            "UPDATE audit.events SET payload_canonical = %s, payload = %s WHERE idx = %s",
            (json.dumps(payload, sort_keys=True, separators=(",", ":")), json.dumps(payload), index),
        )
