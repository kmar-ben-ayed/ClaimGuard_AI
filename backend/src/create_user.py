"""Create an account from the command line, normally the first administrator, or
reset a password when nobody can sign in to do it from the admin panel.

After that, administrators add and manage accounts in the admin panel (Admin > Users).
The password is asked for twice and never echoed; it is stored only as a scrypt hash.
A reset also clears a sign-in lockout and ends that account's sessions. Uses the same
PostgreSQL database (DATABASE_URL) and audit log as the running app, and both actions
are audited.

    python src/create_user.py --email admin@example.org --name "Admin One"
    python src/create_user.py --email reviewer@example.org --name "Reviewer One" --role reviewer
    python src/create_user.py --reset-password --email admin@example.org
"""

import argparse
import getpass
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from api_app.accounts import ROLES, AccountError, UserStore  # noqa: E402
from audit.logger import AuditLogger, AuditWriteError  # noqa: E402
from audit.pg_store import PostgresAuditStore  # noqa: E402
from db.connection import DatabaseNotConfigured, DatabaseUnavailable, database_url  # noqa: E402

ACTOR = "create_user.py"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", help="display name shown in the app (required to create an account)")
    parser.add_argument("--role", choices=ROLES, default="administrator")
    parser.add_argument("--reset-password", action="store_true",
                        help="set a new password for an existing account instead of creating one")
    args = parser.parse_args()
    if not args.reset_password and not args.name:
        parser.error("--name is required to create an account")

    load_dotenv(BACKEND_ROOT / ".env.local", override=False)
    load_dotenv(BACKEND_ROOT / ".env", override=False)
    password = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != password:
        print("The passwords do not match.", file=sys.stderr)
        return 1

    require_checkpoint = os.getenv("CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT", "true").strip().lower() in {"1", "true", "yes"}
    try:
        url = database_url()
        audit_logger = AuditLogger(PostgresAuditStore(url), require_checkpoint=require_checkpoint)
        if not audit_logger.verified:
            raise DatabaseUnavailable("PostgreSQL is unavailable")
    except (DatabaseNotConfigured, DatabaseUnavailable) as error:
        print(f"PostgreSQL is not reachable, so nothing was changed: {error}", file=sys.stderr)
        return 1
    except AuditWriteError as error:
        # Refuse before changing anything: an account change the audit log never saw is not acceptable.
        print(f"The audit log is not usable, so nothing was changed: {error}", file=sys.stderr)
        return 1
    store = UserStore(url)
    try:
        if args.reset_password:
            user = store.set_password(store.find_by_email(args.email)["user_id"], password)
        else:
            user = store.create_user(args.email, args.name, args.role, password)
    except AccountError as error:
        print(error.message, file=sys.stderr)
        return 1
    if args.reset_password:
        audit_logger.log("user_password_reset", f"user:{user['user_id']}", ACTOR,
                         {"email": user["email"], "sessions_revoked": True})
        print(f"New password set for {user['email']}; any lockout is cleared. Sign in with the new password.")
    else:
        audit_logger.log("user_created", f"user:{user['user_id']}", ACTOR,
                         {"email": user["email"], "display_name": user["display_name"], "role": user["role"]})
        print(f"Created {user['role']} {user['email']}. They can sign in now.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
