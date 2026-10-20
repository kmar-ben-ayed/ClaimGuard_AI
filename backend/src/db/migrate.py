"""Tiny SQL-first migration runner: applies backend/db/migrations/NNNN_*.sql once, in order.

Run as the schema owner:  python -m db.migrate   (reads MIGRATION_DATABASE_URL)
Each file and its bookkeeping row commit together, so a failed file leaves nothing behind.
"""

import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from .connection import normalize_url

BACKEND_DIR = Path(__file__).resolve().parents[2]
MIGRATIONS = BACKEND_DIR / "db" / "migrations"
# Two runners started at once (CI, a second terminal) must not apply the same file twice.
MIGRATION_LOCK_KEY = 7_416_391_201


def pending(applied: set[str]) -> list[Path]:
    return [
        path
        for path in sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql"))
        if path.stem not in applied
    ]


def migrate(url: str) -> list[str]:
    applied_now = []
    with psycopg.connect(normalize_url(url), connect_timeout=5) as connection:
        connection.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS public.schema_migrations ("
                "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            connection.commit()
            done = {row[0] for row in connection.execute("SELECT version FROM public.schema_migrations")}
            for path in pending(done):
                try:
                    connection.execute(path.read_text(encoding="utf-8"))  # no params: several statements allowed
                    connection.execute(
                        "INSERT INTO public.schema_migrations (version) VALUES (%s)", (path.stem,)
                    )
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
                applied_now.append(path.name)
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
            connection.commit()
    return applied_now


def main() -> None:
    load_dotenv(BACKEND_DIR / ".env", override=False)
    url = os.getenv("MIGRATION_DATABASE_URL", "").strip()
    if not url:
        raise SystemExit("Set MIGRATION_DATABASE_URL to the schema owner's connection URL.")
    for name in migrate(url):
        print("applied", name)
    print("up to date")


if __name__ == "__main__":
    main()
