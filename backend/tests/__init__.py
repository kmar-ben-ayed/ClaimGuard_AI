import os
import sys
from pathlib import Path

# Tests must not depend on (or change) the developer's real rule database.
# Code that loads the rule config without naming a database gets a private
# in-memory one, seeded from rules/reference_specs.json. Apps built in tests
# always name their own temporary database explicitly.
os.environ["CLAIMGUARD_RULES_DB"] = ":memory:"

# Production password hashing costs about 128 MB and a few hundred milliseconds per hash; the
# suite creates hundreds of accounts, so it hashes with the cheaper pre-P2.5 parameters.
os.environ.setdefault("CLAIMGUARD_SCRYPT_N", str(2**14))
# Request budgets stay on but a thousand times larger: the suite makes many requests per app.
# tests/security/test_p4_rate_limits.py checks the real budgets.
os.environ.setdefault("CLAIMGUARD_RATE_LIMIT_SCALE", "1000")
# Administrators need two-step sign-in in a deployment; most tests sign in with a password alone.
# tests/security/test_e3_sessions_and_two_step.py checks the requirement itself.
os.environ.setdefault("CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP", "false")

# Nor on the developer's audit checkpoint. The app loads backend/.env without
# overriding variables that are already set, so blanking them here keeps the real
# key and checkpoint path away from the temporary ledgers tests create. Tests that
# exercise the checkpoint set their own values (see test_audit_hardening.py).
for _name in (
    "CLAIMGUARD_AUDIT_CHECKPOINT_KEY",
    "CLAIMGUARD_AUDIT_CHECKPOINT_PATH",
    "CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE",
    "CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT",
    # Nor send real email or reach a real mail server.
    "SMTP_HOST",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "INVITATION_OUTBOX_KEY",
    # Nor encrypt with the developer's master key: tests that encrypt pass their own provider.
    "CLAIMGUARD_MASTER_KEY",
    "CLAIMGUARD_MASTER_KEY_PREVIOUS",
    "CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY",
):
    os.environ[_name] = ""

# Nor on the developer's PostgreSQL database. Tests run against TEST_DATABASE_URL,
# a throwaway database whose name must end in _test or _ci; backend/.env's
# DATABASE_URL is never used. Every app a test builds gets its own database,
# cloned from a migrated template (tests/pg_support.py). Without
# TEST_DATABASE_URL, tests that need PostgreSQL are skipped.
_test_database_url = os.environ.get("TEST_DATABASE_URL", "").strip()
if _test_database_url:
    from urllib.parse import urlsplit

    _name = urlsplit(_test_database_url.replace("+psycopg", "", 1)).path.lstrip("/")
    if not (_name.endswith("_test") or _name.endswith("_ci")):
        raise RuntimeError(
            f"TEST_DATABASE_URL names database {_name!r}; tests only run against a "
            "throwaway database whose name ends in _test or _ci"
        )
os.environ["DATABASE_URL"] = _test_database_url
# Tools that create a scratch database (load_demo_documents.py --verify) do it on the
# same throwaway server; their scratch names start with the test database's name.
os.environ["MIGRATION_DATABASE_URL"] = _test_database_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tests import pg_support  # noqa: E402

pg_support.isolate_test_apps()
