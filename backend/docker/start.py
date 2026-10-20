"""Container start: prepare the database, then serve the API.

Runs on every start and is safe to repeat: migrations apply once, the app login's password
is set from DATABASE_URL, the audit chain gets its first signed head only when empty, and
the first administrator (ADMIN_EMAIL / ADMIN_PASSWORD) is created only when there are no
accounts yet. Then Uvicorn serves the API on 0.0.0.0:8000 inside the container.
"""

import os
import sys
import time
from urllib.parse import unquote, urlsplit

import psycopg
from psycopg import sql

sys.path.insert(0, "/app/src")

from db.migrate import migrate  # noqa: E402

OWNER_URL = os.environ["MIGRATION_DATABASE_URL"]
APP_URL = os.environ["DATABASE_URL"]


def wait_for_database(seconds: int = 60) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            psycopg.connect(OWNER_URL, connect_timeout=3).close()
            return
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def create_app_login() -> None:
    app = urlsplit(APP_URL)
    with psycopg.connect(OWNER_URL, autocommit=True) as connection:
        exists = connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (app.username,)).fetchone()
        connection.execute(sql.SQL(("ALTER" if exists else "CREATE") + " ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(app.username), sql.Literal(unquote(app.password))))
        connection.execute(sql.SQL("GRANT cg_app_rw, cg_audit_append TO {}").format(sql.Identifier(app.username)))


def initialize_audit_chain() -> None:
    from audit.chain import GENESIS_HASH
    from audit.pg_store import PostgresAuditCheckpoint, PostgresAuditStore

    store = PostgresAuditStore(APP_URL)
    checkpoint = PostgresAuditCheckpoint(store)
    if not checkpoint.enabled:
        raise SystemExit("CLAIMGUARD_AUDIT_CHECKPOINT_KEY must be set (32+ characters).")
    with store.locked():
        if store.size() == 0 and checkpoint.check(0, GENESIS_HASH) == "unavailable":
            checkpoint.write(0, GENESIS_HASH, note="initialized at first container start")


def create_first_admin() -> None:
    email, password = os.getenv("ADMIN_EMAIL", "").strip(), os.getenv("ADMIN_PASSWORD", "")
    if not email or not password:
        return
    from api_app.accounts import UserStore
    from audit.logger import AuditLogger
    from audit.pg_store import PostgresAuditStore

    users = UserStore(APP_URL)
    if users.list_users():
        return
    user = users.create_user(email, os.getenv("ADMIN_NAME", "Administrator"), "administrator", password)
    AuditLogger(PostgresAuditStore(APP_URL), require_checkpoint=True).log(
        "user_created", f"user:{user['user_id']}", "container-start",
        {"email": user["email"], "display_name": user["display_name"], "role": user["role"]})
    print(f"Created the first administrator: {user['email']}", flush=True)


def main() -> None:
    wait_for_database()
    for name in migrate(OWNER_URL):
        print("applied", name, flush=True)
    create_app_login()
    initialize_audit_chain()
    create_first_admin()

    import uvicorn

    from api_app.main import app

    uvicorn.run(app, host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
