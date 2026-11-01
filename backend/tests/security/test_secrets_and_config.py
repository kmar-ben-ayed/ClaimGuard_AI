"""Secrets, dependencies and browser storage, checked from the repository itself
(findings 4, 6, 7; plans P0.2, P0.4, P4.2; review E2; T9 kept as a regression test)."""

import json
import os
import re
import tempfile
import unittest
from unittest import mock

from api_app.security import configured_auth_tokens

from tests import pg_support
from tests.security.support import closing_database
from tests.security.support import BACKEND_ROOT, REPO_ROOT, open_finding, repo_path

def _frontend_files():
    return [p for p in repo_path("frontend/src").rglob("*") if p.suffix in {".ts", ".tsx", ".js", ".jsx"}]


def _requirement_floor(text: str, package: str) -> tuple[int, ...] | None:
    match = re.search(rf"^{re.escape(package)}(?:\[[^\]]*\])?\s*>=\s*([0-9][0-9.]*)", text, re.MULTILINE | re.IGNORECASE)
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


class SecretTests(unittest.TestCase):
    def test_compose_has_no_default_passwords_or_keys(self):
        compose = repo_path("docker-compose.yml").read_text(encoding="utf-8")
        defaults = re.findall(r"\$\{(\w*(?:PASSWORD|KEY)\w*):-([^}]+)\}", compose)
        self.assertEqual(defaults, [])

    def test_break_glass_tokens_are_off_unless_explicitly_allowed(self):
        tokens = json.dumps({"x" * 40: {"actor": "Break Glass", "role": "administrator"}})
        with mock.patch.dict(os.environ, {"CLAIMGUARD_AUTH_TOKENS": tokens}):
            os.environ.pop("CLAIMGUARD_ALLOW_BREAK_GLASS", None)
            self.assertEqual(configured_auth_tokens(), {})


class BreakGlassTests(unittest.TestCase):
    TOKEN = "break-glass-token-for-tests-0123456789"

    def configured(self, expires):
        tokens = {self.TOKEN: {"actor": "Break Glass", "role": "administrator", **({"expires": expires} if expires else {})}}
        with mock.patch.dict(os.environ, {"CLAIMGUARD_AUTH_TOKENS": json.dumps(tokens), "CLAIMGUARD_ALLOW_BREAK_GLASS": "true"}):
            return configured_auth_tokens()

    def test_an_allowed_token_needs_a_future_expiry(self):
        self.assertIn(self.TOKEN, self.configured("2999-01-01"))
        self.assertEqual(self.configured(None), {})
        self.assertEqual(self.configured("2000-01-01"), {})
        self.assertEqual(self.configured("not a date"), {})

    def test_only_administrator_tokens_are_accepted(self):
        tokens = {"reviewer-break-glass-token-0123456789": {"actor": "Glass Reviewer", "role": "reviewer", "expires": "2999-01-01"},
                  self.TOKEN: {"actor": "Glass Admin", "role": "administrator", "expires": "2999-01-01"}}
        with mock.patch.dict(os.environ, {"CLAIMGUARD_AUTH_TOKENS": json.dumps(tokens), "CLAIMGUARD_ALLOW_BREAK_GLASS": "true"}):
            self.assertEqual(list(configured_auth_tokens()), [self.TOKEN])

    def test_a_token_that_expires_while_the_app_runs_is_refused(self):
        from datetime import datetime, timedelta, timezone
        from api_app.security import Principal, principal_from_request

        expired = Principal("Break Glass", "administrator", datetime.now(timezone.utc) - timedelta(seconds=1), True)
        request = mock.Mock()
        request.headers = {"Authorization": f"Bearer {self.TOKEN}"}
        request.app.state.auth_tokens = {self.TOKEN: expired}
        request.app.state.user_store = None
        request.state = mock.Mock(spec=[])
        self.assertIsNone(principal_from_request(request))


@pg_support.requires_postgres
class BreakGlassAuditTests(unittest.TestCase):
    def test_each_use_is_audited_and_unrecorded_use_is_refused(self):
        from datetime import datetime, timedelta, timezone
        from fastapi.testclient import TestClient

        from api_app import security
        from api_app.main import create_app
        from api_app.security import Principal

        token = "break-glass-token-for-audit-tests-0123"
        security._break_glass_audited.clear()
        with tempfile.TemporaryDirectory() as folder:
            audit_log_path = os.path.join(folder, "audit.jsonl")
            principal = Principal("Break Glass", "administrator", datetime.now(timezone.utc) + timedelta(days=1), True)
            app = create_app(audit_log_path=audit_log_path, auth_tokens={token: principal}, load_models_from_environment=False)
            with TestClient(app) as client:
                self.assertEqual(client.get("/api/v1/users", headers={"Authorization": f"Bearer {token}"}).status_code, 200)
                client.get("/api/v1/users", headers={"Authorization": f"Bearer {token}"})
                used = [e for e in pg_support.audit_events(audit_log_path) if e["event_type"] == "break_glass_used"]
                self.assertEqual(len(used), 1)  # once an hour per token, not once per request
                self.assertEqual(used[0]["actor"], "Break Glass")
                self.assertNotIn(token, json.dumps(used[0]))

                security._break_glass_audited.clear()
                app.state.audit_service.logger.mark_untrusted("test: audit log unavailable")
                self.assertEqual(client.get("/api/v1/users", headers={"Authorization": f"Bearer {token}"}).status_code, 401)


@pg_support.requires_postgres
class AuditKeyTests(unittest.TestCase):
    def test_a_guessable_audit_key_is_refused(self):
        from audit.pg_store import PostgresAuditCheckpoint, PostgresAuditStore

        with tempfile.TemporaryDirectory() as folder:
            store = PostgresAuditStore(closing_database(self, folder))
            guessable = "local-testing-checkpoint-key-not-for-production"  # the old compose default
            with mock.patch.dict(os.environ, {PostgresAuditCheckpoint.KEY_ENV: guessable}):
                try:
                    checkpoint = PostgresAuditCheckpoint(store)
                except (ValueError, RuntimeError):
                    return
            self.assertFalse(checkpoint.enabled, "a readable phrase was accepted as a signing key")


class DependencyTests(unittest.TestCase):
    def setUp(self):
        self.requirements = (BACKEND_ROOT / "requirements.txt").read_text(encoding="utf-8")

    def test_cryptography_floor_has_the_openssl_fix(self):
        self.assertGreaterEqual(_requirement_floor(self.requirements, "cryptography") or (0,), (48, 0, 1))

    def test_certifi_floor_drops_the_revoked_authority(self):
        self.assertGreaterEqual(_requirement_floor(self.requirements, "certifi") or (0,), (2026, 10, 19))

    def test_test_tools_are_not_runtime_dependencies(self):
        self.assertIsNone(re.search(r"^pytest\b", self.requirements, re.MULTILINE))


class BrowserStorageTests(unittest.TestCase):
    def test_the_frontend_never_injects_raw_html(self):
        """T9: live XSS payloads in claims, reasons and names did not run; keep it that way."""
        offenders = [
            str(path.relative_to(REPO_ROOT)) for path in _frontend_files()
            if re.search(r"dangerouslySetInnerHTML|\.innerHTML\s*=|\.outerHTML\s*=|insertAdjacentHTML|document\.write\(",
                         path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [])

    def test_no_token_is_kept_in_web_storage(self):
        """P4.2: the session is an HttpOnly cookie, and the CSRF and break-glass tokens live in memory
        only. Web Storage holds display hints (name, role), never a token or secret."""
        client = repo_path("frontend/src/api/client.ts").read_text(encoding="utf-8")
        self.assertIn("credentials: 'include'", client)
        offenders = [
            str(path.relative_to(REPO_ROOT)) for path in _frontend_files()
            if re.search(r"(?:session|local)Storage\.setItem\([^)]*(?:token|csrf|secret|password)", path.read_text(encoding="utf-8"), re.I)
        ]
        self.assertEqual(offenders, [])
