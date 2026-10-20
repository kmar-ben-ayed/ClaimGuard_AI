import os

# Tests must not depend on (or change) the developer's real rule database in
# backend/outputs. Code that loads the rule config without naming a database
# gets a private in-memory one, seeded from rules/reference_specs.json.
# Apps built in tests always name their own temporary database explicitly.
os.environ["CLAIMGUARD_RULES_DB"] = ":memory:"

# Nor on the developer's audit checkpoint. The app loads backend/.env without
# overriding variables that are already set, so blanking them here keeps the real
# key and checkpoint path away from the temporary ledgers tests create. Tests that
# exercise the checkpoint set their own values (see test_audit_hardening.py).
for _name in (
    "CLAIMGUARD_AUDIT_CHECKPOINT_KEY",
    "CLAIMGUARD_AUDIT_CHECKPOINT_PATH",
    "CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE",
    "CLAIMGUARD_AUDIT_REQUIRE_CHECKPOINT",
):
    os.environ[_name] = ""
