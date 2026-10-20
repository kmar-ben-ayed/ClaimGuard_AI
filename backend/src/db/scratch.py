"""A throwaway PostgreSQL database for checks that must not touch the real data.

Created next to the real database through the owner login (MIGRATION_DATABASE_URL, which
may create databases), migrated, and dropped afterwards whatever happens.
"""

import secrets
from contextlib import contextmanager
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import sql

from .connection import database, normalize_url
from .migrate import migrate


def _with_database(url: str, name: str) -> str:
    parts = urlsplit(normalize_url(url))
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment))


@contextmanager
def scratch_database(owner_url: str, label: str = "scratch") -> Iterator[str]:
    """Yield the URL of a new, migrated database; drop it on exit."""
    owner_url = normalize_url(owner_url)
    base = urlsplit(owner_url).path.lstrip("/") or "claimguard"
    name = f"{base}_{label}_{secrets.token_hex(4)}"
    with psycopg.connect(owner_url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = _with_database(owner_url, name)
    try:
        migrate(url)
        yield url
    finally:
        database(url).close()
        with psycopg.connect(owner_url, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
