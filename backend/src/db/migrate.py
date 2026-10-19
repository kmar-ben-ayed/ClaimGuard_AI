"""Tiny SQL-first migration runner: applies backend/db/migrations/NNNN_*.sql once, in order."""
import os
from pathlib import Path
from dotenv import load_dotenv

import psycopg
from dotenv import load_dotenv

# Locate the backend directory, regardless of the current terminal directory.
BACKEND_DIR = Path(__file__).resolve().parents[2]

# Load backend/.env into the Python process environment.
load_dotenv(BACKEND_DIR / ".env")
MIGRATIONS = BACKEND_DIR / "db" / "migrations"

def main() -> None:
    url = os.environ["MIGRATION_DATABASE_URL"]
    with psycopg.connect(url) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS public.schema_migrations ("
            "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        conn.commit()
        done = {row[0] for row in conn.execute("SELECT version FROM public.schema_migrations")}
        for path in sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            if path.stem in done:
                continue
            print("applying", path.name)
            try:
                conn.execute(path.read_text(encoding="utf-8"))   # no params => several statements allowed
                conn.execute("INSERT INTO public.schema_migrations (version) VALUES (%s)", (path.stem,))
                conn.commit()                                     # file + bookkeeping, all or nothing
            except Exception:
                conn.rollback()
                raise
    print("up to date")


if __name__ == "__main__":
    main()