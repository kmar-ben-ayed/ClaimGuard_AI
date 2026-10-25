"""Where PostgreSQL is, one shared connection pool per database, and whether it is reachable.

PostgreSQL is the system of record and DATABASE_URL is required. DATABASE_URL is the
application login (cg_app); migrations run separately as the schema owner through
MIGRATION_DATABASE_URL, so the running API cannot alter tables.

When PostgreSQL stops answering, the first failing call marks the database down for a
few seconds. Calls during that window fail at once with DatabaseUnavailable instead of
each waiting for a timeout, so reads can switch to the local cache and writes are
refused quickly. The next call after the window tries PostgreSQL again.

Row-level security (migration 0004) needs to know who is acting: every connection handed out
carries the current identity (acting_as, a context variable) in the claimguard.role,
claimguard.actor and claimguard.payers settings. With no identity the policies show and allow
nothing. Requests act as the signed-in caller; the app's own jobs act as "system".
"""

import atexit
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator

import psycopg
from psycopg.types.string import TextLoader
from psycopg_pool import ConnectionPool, PoolTimeout

RETRY_AFTER_SECONDS = 5.0

# (role, actor, payers): role is administrator, reviewer, auditor or system; payers is a
# comma-separated list of payer ids the caller may see, empty for all (one insurer).
_identity: ContextVar[tuple[str, str, str]] = ContextVar("claimguard_identity", default=("", "", ""))


def set_identity(role: str, actor: str = "", payers: str = ""):
    """Act as this identity from now on in this context; returns the token for reset_identity."""
    return _identity.set((role, actor, payers))


def reset_identity(token) -> None:
    _identity.reset(token)


@contextmanager
def acting_as(role: str, actor: str = "", payers: str = ""):
    token = set_identity(role, actor, payers)
    try:
        yield
    finally:
        reset_identity(token)


def current_identity() -> tuple[str, str, str]:
    return _identity.get()
CONNECT_TIMEOUT_SECONDS = 3
POOL_WAIT_SECONDS = 3.0
# SQLSTATEs meaning the server itself is unreachable or going away. Other errors that
# psycopg also files under OperationalError (deadlocks 40P01, serialization failures
# 40001, lock timeouts 55P03, cancelled queries 57014) come from a working server.
OUTAGE_SQLSTATE_PREFIXES = ("08",)  # connection exceptions
OUTAGE_SQLSTATES = {"57P01", "57P02", "57P03", "53300"}  # shut down, crashed, starting up, too many connections


class DatabaseUnavailable(RuntimeError):
    """PostgreSQL could not be reached; nothing was read or written."""


class DatabaseNotConfigured(RuntimeError):
    """DATABASE_URL is missing: the API cannot start without its system of record."""


def normalize_url(url: str) -> str:
    """Accept SQLAlchemy-style URLs (postgresql+psycopg://) as well as plain libpq ones."""
    url = url.strip()
    for prefix in ("postgresql+psycopg://", "postgres+psycopg://"):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix):]
    return url


def database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise DatabaseNotConfigured(
            "DATABASE_URL is not set. PostgreSQL is required; see docs/POSTGRES_SETUP.md."
        )
    return normalize_url(url)


def is_outage(error: BaseException) -> bool:
    """True when the error means PostgreSQL cannot be reached, not that a query failed."""
    if isinstance(error, PoolTimeout):
        return True
    if not isinstance(error, psycopg.OperationalError):
        return False
    sqlstate = getattr(error, "sqlstate", None)
    if sqlstate is None:  # raised by the client: refused, timed out, connection lost
        return True
    return sqlstate.startswith(OUTAGE_SQLSTATE_PREFIXES) or sqlstate in OUTAGE_SQLSTATES


def _configure(connection: psycopg.Connection) -> None:
    # JSON columns come back as the JSON text the stores parse themselves.
    connection.adapters.register_loader("jsonb", TextLoader)
    connection.adapters.register_loader("json", TextLoader)


def _open_pool(url: str) -> ConnectionPool:
    return ConnectionPool(
        url,
        min_size=1,
        max_size=10,
        timeout=POOL_WAIT_SECONDS,
        kwargs={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            # Unqualified table names resolve in the app schema; timestamps are read in UTC.
            "options": "-c search_path=app,public -c TimeZone=UTC",
        },
        configure=_configure,
        # Test each connection as it leaves the pool: after a restart the idle ones are
        # dead, and handing them out would report a false outage once per connection.
        check=ConnectionPool.check_connection,
        open=True,
    )


class Database:
    """One PostgreSQL database: its connection pool and whether it currently answers."""

    def __init__(
        self,
        url: str,
        pool_factory: Callable[[str], ConnectionPool] = _open_pool,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.url = normalize_url(url)
        self._pool_factory = pool_factory
        self._clock = clock
        self._pool: ConnectionPool | None = None
        self._down_until = 0.0
        self._users = 0
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        """False only inside the short window after a failure; then PostgreSQL is tried again."""
        return self._clock() >= self._down_until

    def _mark_down(self) -> None:
        self._down_until = self._clock() + RETRY_AFTER_SECONDS

    def _get_pool(self) -> ConnectionPool:
        with self._lock:
            if self._pool is None:
                self._pool = self._pool_factory(self.url)
            return self._pool

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection]:
        """A pooled connection, committed when the block succeeds and rolled back when it raises.

        Raises DatabaseUnavailable when PostgreSQL cannot be reached, including while it
        is marked down. Errors in the SQL itself (constraint violations and the like) are
        not outages and pass through unchanged."""
        if not self.available:
            raise DatabaseUnavailable("PostgreSQL is unavailable")
        try:
            with self._get_pool().connection() as connection:
                # Always overwritten on checkout, so an identity never outlives its user.
                if isinstance(connection, psycopg.Connection):  # (tests stand in fake connections)
                    role, actor, payers = _identity.get()
                    connection.execute(
                        "SELECT set_config('claimguard.role', %s, false), set_config('claimguard.actor', %s, false), "
                        "set_config('claimguard.payers', %s, false)", (role, actor, payers))
                    if not connection.autocommit:
                        connection.commit()  # end the implicit transaction; the settings stay for the session
                yield connection
        except (psycopg.OperationalError, PoolTimeout) as error:
            if not is_outage(error):
                raise
            self._mark_down()
            raise DatabaseUnavailable("PostgreSQL is unavailable") from error

    @contextmanager
    def dedicated(self) -> Iterator[psycopg.Connection]:
        """A connection of its own, outside the pool, in autocommit mode: for holding a session
        lock while waiting, which must never starve the pool other requests draw from."""
        if not self.available:
            raise DatabaseUnavailable("PostgreSQL is unavailable")
        try:
            connection = psycopg.connect(self.url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_SECONDS)
        except psycopg.OperationalError as error:
            self._mark_down()
            raise DatabaseUnavailable("PostgreSQL is unavailable") from error
        try:
            yield connection
        except psycopg.OperationalError as error:
            if not is_outage(error):
                raise
            self._mark_down()
            raise DatabaseUnavailable("PostgreSQL is unavailable") from error
        finally:
            connection.close()

    def retain(self) -> "Database":
        """Count one more user (an app's lifetime); release() closes the pool after the last."""
        with self._lock:
            self._users = self._users + 1
        return self

    def release(self) -> None:
        with self._lock:
            self._users = max(0, self._users - 1)
            if self._users == 0 and self._pool is not None:
                self._pool.close()
                self._pool = None  # reopened on next use

    def close(self) -> None:
        with self._lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None


_databases: dict[str, Database] = {}
_databases_lock = threading.Lock()


def database(url: str | None = None) -> Database:
    """The shared Database for this URL (DATABASE_URL when none is given)."""
    url = normalize_url(url) if url else database_url()
    with _databases_lock:
        existing = _databases.get(url)
        if existing is None:
            existing = Database(url)
            _databases[url] = existing
        return existing


def close_databases() -> None:
    with _databases_lock:
        for existing in _databases.values():
            existing.close()
        _databases.clear()


# Pools run worker threads; close them before the interpreter starts shutting down.
atexit.register(close_databases)
