"""The same store code over PostgreSQL (the system of record) or SQLite (the local read cache).

Stores write portable SQL with ``?`` placeholders and read rows by column name or position.
On PostgreSQL the placeholders become ``%s``, tables resolve in the ``app`` schema, JSON
columns come back as JSON text and timestamps as ISO 8601 strings, so a row looks the same
whichever database produced it. Each ``transaction()`` block commits on success and rolls
back when it raises.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator, Sequence

from .connection import Database, database, normalize_url


def is_postgres_target(target: str | Path) -> bool:
    """A PostgreSQL URL or libpq "key=value" connection string; anything else is a SQLite path."""
    text = str(target).strip()
    if text.startswith(("postgresql://", "postgres://", "postgresql+psycopg://")):
        return True
    # "dbname=claimguard host=..." must never be mistaken for a file name.
    return isinstance(target, str) and bool(re.match(r"^\s*(dbname|host|user|port|service)=", text))


class Row(tuple):
    """A result row readable by position (row[0]) and by column name (row["email"])."""

    _names: tuple[str, ...]

    def __new__(cls, names: Sequence[str], values: Sequence[Any]):
        row = super().__new__(cls, values)
        row._names = tuple(names)
        return row

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return tuple.__getitem__(self, self._names.index(key))
            except ValueError:
                raise KeyError(key) from None
        return tuple.__getitem__(self, key)

    def keys(self) -> tuple[str, ...]:
        return self._names


def _portable(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


class Cursor:
    """What a transaction block receives: execute() returns the rows, if any."""

    def __init__(self, raw, postgres: bool):
        self._raw = raw
        self._postgres = postgres
        self.rowcount = 0

    def _sql(self, sql: str) -> str:
        if not self._postgres:
            return sql
        # psycopg uses %s placeholders and treats a literal % as the start of one.
        return sql.replace("%", "%%").replace("?", "%s")

    def _rows(self) -> list[Row]:
        description = self._raw.description
        if not description:
            return []
        names = [column[0] for column in description]
        return [Row(names, [_portable(value) for value in values]) for values in self._raw.fetchall()]

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> list[Row]:
        self._raw.execute(self._sql(sql), tuple(parameters))
        self.rowcount = self._raw.rowcount
        return self._rows()

    def one(self, sql: str, parameters: Sequence[Any] = ()) -> Row | None:
        rows = self.execute(sql, parameters)
        return rows[0] if rows else None

    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        if rows:
            self._raw.executemany(self._sql(sql), [tuple(row) for row in rows])

    def advisory_lock(self, name: str) -> None:
        """Serialize writers across processes until the transaction ends (PostgreSQL only;
        a SQLite writer already holds the database lock)."""
        if self._postgres:
            self._raw.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (name,))


class Sql:
    """Runs store SQL against a PostgreSQL URL or a SQLite file path."""

    def __init__(self, target: str | Path):
        self.postgres = is_postgres_target(target)
        self._sqlite_lock = threading.RLock()
        if self.postgres:
            self.url = normalize_url(str(target))
            self.path = None
            self.database: Database | None = database(self.url)
        else:
            self.url = None
            self.database = None
            self.path = str(target)
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            # One shared connection keeps an in-memory database alive for the store's lifetime.
            self._memory = sqlite3.connect(":memory:", check_same_thread=False) if self.path == ":memory:" else None

    @property
    def label(self) -> str:
        return "postgresql" if self.postgres else self.path

    @contextmanager
    def transaction(self) -> Iterator[Cursor]:
        if self.postgres:
            with self.database.connection() as connection:
                with connection.transaction():
                    with connection.cursor() as raw:
                        yield Cursor(raw, True)
            return
        with self._sqlite_lock:
            if self._memory is not None:
                connection = self._memory
                with connection:
                    yield Cursor(connection.cursor(), False)
                return
            with closing(sqlite3.connect(self.path, timeout=10)) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                with connection:
                    yield Cursor(connection.cursor(), False)

    def query(self, sql: str, parameters: Sequence[Any] = ()) -> list[Row]:
        with self.transaction() as cursor:
            return cursor.execute(sql, parameters)

    def query_one(self, sql: str, parameters: Sequence[Any] = ()) -> Row | None:
        rows = self.query(sql, parameters)
        return rows[0] if rows else None

    def create_sqlite_tables(self, script: str) -> None:
        """Create the cache's tables. PostgreSQL tables come only from the migrations."""
        if self.postgres:
            return
        with self._sqlite_lock:
            if self._memory is not None:
                self._memory.executescript(script)
                return
            with closing(sqlite3.connect(self.path, timeout=10)) as connection:
                connection.executescript(script)
        from api_app.storage_security import restrict_storage_file

        restrict_storage_file(Path(self.path))

    def close(self) -> None:
        if not self.postgres and self._memory is not None:
            self._memory.close()
