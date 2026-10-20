"""Local setup in two commands, the same on Windows, macOS and Linux (run from backend/).

    python -m db.setup_local --env    write backend/.env from .env.example with new random secrets
    (start PostgreSQL: docker compose -f docker-compose.db.yml up -d --wait)
    python -m db.setup_local          create the tables, the app login and the audit chain's first signed head

Safe to run again: an existing .env is never overwritten, migrations apply once, the app
login's password is reset to the one in .env, and the audit head is written only once.
Secrets go into .env only and are never printed.
"""

import argparse
import secrets
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

BACKEND_DIR = Path(__file__).resolve().parents[2]
ENV_FILE = BACKEND_DIR / ".env"
EXAMPLE_FILE = BACKEND_DIR / ".env.example"


def write_env() -> None:
    if ENV_FILE.exists():
        print(f"{ENV_FILE} already exists; left unchanged.")
        return
    from cryptography.fernet import Fernet

    owner, app = secrets.token_urlsafe(18), secrets.token_urlsafe(18)
    values = {
        "POSTGRES_PASSWORD": owner,
        "MIGRATION_DATABASE_URL": f"postgresql://cg_owner:{owner}@127.0.0.1:5432/claimguard",
        "DATABASE_URL": f"postgresql://cg_app:{app}@127.0.0.1:5432/claimguard",
        "CLAIMGUARD_AUDIT_CHECKPOINT_KEY": secrets.token_urlsafe(48),
        "INVITATION_OUTBOX_KEY": Fernet.generate_key().decode(),
    }
    lines = []
    for line in EXAMPLE_FILE.read_text(encoding="utf-8").splitlines():
        name = line.lstrip("# ").split("=", 1)[0].strip()
        if "=" in line and name in values:
            line = f"{name}={values.pop(name)}"
        lines.append(line)
    lines += [f"{name}={value}" for name, value in values.items()]  # anything the example lacked
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")  # UTF-8 without a byte-order mark
    print(f"Wrote {ENV_FILE} with new random passwords and keys. Keep it private; it is git-ignored.")


def set_up_database() -> None:
    import psycopg
    from dotenv import dotenv_values
    from psycopg import sql

    if not ENV_FILE.exists():
        raise SystemExit("No backend/.env yet: run  python -m db.setup_local --env  first.")
    env = dotenv_values(ENV_FILE)
    sys.path.insert(0, str(BACKEND_DIR / "src"))
    from db.migrate import migrate

    for name in migrate(env["MIGRATION_DATABASE_URL"]):
        print("applied", name)
    app = urlsplit(env["DATABASE_URL"])
    with psycopg.connect(env["MIGRATION_DATABASE_URL"], autocommit=True) as connection:
        exists = connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (app.username,)).fetchone()
        connection.execute(sql.SQL(("ALTER" if exists else "CREATE") + " ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(app.username), sql.Literal(unquote(app.password))))
        connection.execute(sql.SQL("GRANT cg_app_rw, cg_audit_append TO {}").format(sql.Identifier(app.username)))
    print(f"App login {app.username} ready.")

    import os

    os.environ["CLAIMGUARD_AUDIT_CHECKPOINT_KEY"] = env.get("CLAIMGUARD_AUDIT_CHECKPOINT_KEY") or ""
    from audit.chain import GENESIS_HASH
    from audit.pg_store import PostgresAuditCheckpoint, PostgresAuditStore

    store = PostgresAuditStore(env["DATABASE_URL"])
    checkpoint = PostgresAuditCheckpoint(store)
    if not checkpoint.enabled:
        raise SystemExit("CLAIMGUARD_AUDIT_CHECKPOINT_KEY is missing or shorter than 32 characters in backend/.env.")
    with store.locked():
        if store.size() == 0 and checkpoint.check(0, GENESIS_HASH) == "unavailable":
            checkpoint.write(0, GENESIS_HASH, note="initialized by db.setup_local")
            print("Audit chain initialized (first signed head written).")
        else:
            print("Audit chain already initialized.")
    print("Done. Next: python src/create_user.py --email <you> --name <Your Name>")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", action="store_true", help="only write backend/.env")
    args = parser.parse_args()
    if args.env:
        write_env()
    else:
        set_up_database()


if __name__ == "__main__":
    main()
