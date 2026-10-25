"""Container start, in two steps that docker-compose.yml runs as two services.

    python docker/start.py migrate   the one-shot `migrate` service: schema owner's job
    python docker/start.py serve     the API, as the app login only
    python docker/start.py backup    the `backup` service: an encrypted dump every day (Phase 7)
    python docker/start.py run keys.backup export --out /tmp/k.json
                                     any tool (a module or a script under src/) with the
                                     container's keys and database password loaded
    python docker/start.py           both, one after the other (a single container setup)

`migrate` is safe to repeat: migrations apply once, the app login's password is set from
DATABASE_URL, the audit chain gets its first signed head only when empty, and the first
administrator (ADMIN_EMAIL / ADMIN_PASSWORD) is created only when there are no accounts yet.
`serve` runs Uvicorn on 0.0.0.0:8000 inside the container and never sees the owner's password.
"""

import os
import sys
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import psycopg
from psycopg import sql

sys.path.insert(0, "/app/src")

from db.connection import acting_as  # noqa: E402
from db.migrate import migrate  # noqa: E402


def with_password(url: str, password: str) -> str:
    """The URL with this password, unless it already names one."""
    parts = urlsplit(url)
    if parts.password is not None or not password:
        return url
    user, host = parts.netloc.rsplit("@", 1)
    return urlunsplit(parts._replace(netloc=f"{user}:{quote(password, safe='')}@{host}"))


def _reader(folder: str):
    def read(name: str) -> str:
        path = Path(folder) / name if folder else None
        return path.read_text(encoding="utf-8").strip() if path and path.exists() else ""
    return read


def load_local_secrets() -> None:
    """docker-compose.yml keeps passwords and keys in files (backend/docker/make_secrets.py),
    never in the compose file: fill in whatever the environment does not already set."""
    app = _reader(os.getenv("CLAIMGUARD_SECRETS_DIR", "").strip())
    owner = _reader(os.getenv("CLAIMGUARD_OWNER_SECRETS_DIR", "").strip())
    if os.getenv("MIGRATION_DATABASE_URL"):
        os.environ["MIGRATION_DATABASE_URL"] = with_password(os.environ["MIGRATION_DATABASE_URL"], owner("owner_password"))
    os.environ["DATABASE_URL"] = with_password(os.environ["DATABASE_URL"], app("app_password"))
    for variable, name in (("CLAIMGUARD_AUDIT_CHECKPOINT_KEY", "checkpoint_key"),
                           ("CLAIMGUARD_MASTER_KEY", "master_key"),
                           ("INVITATION_OUTBOX_KEY", "invitation_key"),
                           ("ADMIN_PASSWORD", "admin_password")):
        if not os.getenv(variable):
            value = app(name)
            if value:
                os.environ[variable] = value


load_local_secrets()
APP_URL = os.environ["DATABASE_URL"]


def owner_url() -> str:
    url = os.getenv("MIGRATION_DATABASE_URL", "")
    if not url:
        raise SystemExit("migrate needs MIGRATION_DATABASE_URL (the schema owner)")
    return url


def wait_for_database(url: str, seconds: int = 60) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            psycopg.connect(url, connect_timeout=3).close()
            return
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def create_app_login() -> None:
    app = urlsplit(APP_URL)
    with psycopg.connect(owner_url(), autocommit=True) as connection:
        exists = connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (app.username,)).fetchone()
        # Created as an ordinary login; later starts only refresh its password (restating the
        # attributes would need a superuser, which the schema owner is not).
        statement = "ALTER ROLE {} LOGIN PASSWORD {}" if exists else "CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}"
        connection.execute(sql.SQL(statement).format(sql.Identifier(app.username), sql.Literal(unquote(app.password))))
        connection.execute(sql.SQL("GRANT cg_app_rw, cg_audit_append TO {}").format(sql.Identifier(app.username)))


def initialize_audit_chain() -> None:
    from audit.chain import GENESIS_HASH
    from audit.pg_store import PostgresAuditCheckpoint, PostgresAuditStore

    store = PostgresAuditStore(APP_URL)
    checkpoint = PostgresAuditCheckpoint(store)
    if not checkpoint.enabled:
        raise SystemExit("CLAIMGUARD_AUDIT_CHECKPOINT_KEY must be set: a random key of at least 32 bytes.")
    with store.locked():
        if store.size() == 0 and checkpoint.check(0, GENESIS_HASH) == "unavailable":
            checkpoint.write(0, GENESIS_HASH, note="initialized at first container start")


def create_first_admin() -> None:
    email, password = os.getenv("ADMIN_EMAIL", "").strip(), os.getenv("ADMIN_PASSWORD", "")
    if not email or not password:
        return
    import keys
    from api_app.accounts import UserStore
    from audit.logger import AuditLogger
    from audit.pg_store import PostgresAuditStore

    keys.configure(keys.provider_from_environment())  # the admin's email is hashed with the app's own keys
    users = UserStore(APP_URL)
    if users.list_users():
        return
    user = users.create_user(email, os.getenv("ADMIN_NAME", "Administrator"), "administrator", password)
    AuditLogger(PostgresAuditStore(APP_URL), require_checkpoint=True).log(
        "user_created", f"user:{user['user_id']}", "container-start",
        {"email": user["email"], "display_name": user["display_name"], "role": user["role"]})
    print(f"Created the first administrator: {user['email']}", flush=True)
    if os.getenv("CLAIMGUARD_SECRETS_DIR"):
        print("Their password: docker compose exec backend cat /run/claimguard/admin_password", flush=True)


def prepare() -> None:
    wait_for_database(owner_url())
    for name in migrate(owner_url()):
        print("applied", name, flush=True)
    create_app_login()
    with acting_as("system", "container-start"):  # row-level security: this is the app's own setup
        initialize_audit_chain()
        create_first_admin()


def serve() -> None:
    wait_for_database(APP_URL)
    import uvicorn

    from api_app.main import app

    # Behind the TLS proxy the client's address and scheme arrive in X-Forwarded-* headers; they
    # are believed only from CLAIMGUARD_TRUSTED_PROXIES, so nobody else can spoof them.
    # Past CLAIMGUARD_MAX_CONCURRENCY requests at once, new ones get 503 at once instead of piling
    # up until memory runs out (Phase 6); idle keep-alive connections are dropped after 5 seconds.
    # Live-update sockets have their own cap on top (api_app.realtime.server_options).
    from api_app.realtime import server_options

    uvicorn.run(app, host="0.0.0.0", port=8000, proxy_headers=True,
                forwarded_allow_ips=os.getenv("CLAIMGUARD_TRUSTED_PROXIES", "127.0.0.1"), timeout_keep_alive=5,
                **server_options(int(os.getenv("CLAIMGUARD_MAX_CONCURRENCY", "100"))))


def backup_forever() -> None:
    """Every CLAIMGUARD_BACKUP_EVERY_HOURS (24), an encrypted dump into /backups, checked at once."""
    from db import backup

    every = 3600 * float(os.getenv("CLAIMGUARD_BACKUP_EVERY_HOURS", "24"))
    keep = int(os.getenv("CLAIMGUARD_BACKUP_KEEP_DAYS", "30"))
    out = Path(os.getenv("CLAIMGUARD_BACKUP_DIR", "/backups"))
    offsite = os.getenv("CLAIMGUARD_BACKUP_OFFSITE_DIR", "").strip()
    wait_for_database(owner_url())
    while True:
        try:
            target = backup.create(out, owner_url(), None, keep, Path(offsite) if offsite else None)
            backup.main(["check", "--in", str(target)])
        except (Exception, SystemExit) as error:  # keep trying tomorrow; the log shows the failure
            print(f"backup FAILED: {error}", flush=True)
            from api_app import alerts

            alerts.alert("backup_failed", {"reason": str(error)[:200]})
        time.sleep(every)


def main() -> None:
    step = sys.argv[1] if len(sys.argv) > 1 else "all"
    if step in ("migrate", "all"):
        prepare()
    if step in ("serve", "all"):
        serve()
    if step == "backup":
        backup_forever()
    if step == "run":
        import runpy

        target, sys.argv = sys.argv[2], sys.argv[2:]
        # Whoever can run this already holds the container's keys: the tool acts as the system
        # identity under row-level security, named after the tool in the audit trail.
        with acting_as("system", "cli:" + Path(target).stem):
            if target.endswith(".py"):
                runpy.run_path(target, run_name="__main__")
            else:
                runpy.run_module(target, run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
