"""Phase 4: the browser session cookie and CSRF (P4.2), request budgets (P4.3), refused-request
counts in the audit log (E4), the model endpoint allowlist (E6) and the docs switch (P4.4)."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from api_app.accounts import UserStore
from api_app.main import create_app
from db.connection import acting_as

from tests import pg_support
from tests.security.support import ApiTestCase, clean_claims, headers

PASSWORD = "a long enough password"


class CookieSessionTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        with acting_as("system", "test"):
            UserStore(pg_support.app_login_url(pg_support.app_database_url(self.audit_log_path))).create_user(
                "reviewer@sectest.example", "Reviewer", "reviewer", PASSWORD)

    def sign_in(self, remember: bool = False):
        response = self.client.post("/api/v1/auth/login", json={
            "email": "reviewer@sectest.example", "password": PASSWORD, "remember": remember})
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def test_sign_in_sets_an_httponly_strict_cookie(self):
        cookie = self.sign_in().headers["set-cookie"]
        self.assertIn("cg_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=strict", cookie)
        self.assertIn("Path=/api", cookie)
        self.assertNotIn("Max-Age", cookie)  # without "remember", it ends with the browser
        self.assertIn("Max-Age=28800", self.sign_in(remember=True).headers["set-cookie"])

    def test_the_cookie_signs_reads_but_writes_need_the_csrf_token(self):
        csrf = self.sign_in().json()["csrf_token"]
        self.assertEqual(self.client.get("/api/v1/auth/me").json()["csrf_token"], csrf)
        claim = json.dumps(clean_claims()[0])
        refused = self.client.post("/api/v1/ingest/jsonl", json={"text": claim})
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["code"], "csrf_failed")
        forged = self.client.post("/api/v1/ingest/jsonl", json={"text": claim}, headers={"X-CSRF-Token": "0" * 40})
        self.assertEqual(forged.status_code, 403)
        accepted = self.client.post("/api/v1/ingest/jsonl", json={"text": claim}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(accepted.status_code, 200, accepted.text[:300])

    def test_signing_out_ends_the_session_and_clears_the_cookie(self):
        csrf = self.sign_in().json()["csrf_token"]
        out = self.client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf})
        self.assertIn('cg_session=""', out.headers["set-cookie"])
        self.assertEqual(self.client.get("/api/v1/claims").status_code, 401)


class HeaderTests(ApiTestCase):
    def test_refusals_carry_the_security_headers_too(self):
        response = self.client.get("/api/v1/claims")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["cache-control"], "no-store")


class DocsSwitchTests(unittest.TestCase):
    def test_docs_come_back_only_when_asked_for(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"CLAIMGUARD_API_DOCS": "true"}):
            app = create_app(audit_log_path=Path(folder) / "audit.jsonl", load_models_from_environment=False)
            with TestClient(app) as client:
                self.assertEqual(client.get("/openapi.json").status_code, 200)


class RateLimitTests(ApiTestCase):
    def test_a_caller_over_budget_gets_429(self):
        with mock.patch.dict(os.environ, {"CLAIMGUARD_RATE_LIMIT_SCALE": "0.005"}):  # 120 uploads an hour -> 0.6
            first = self.ingest([clean_claims()[0]])
            self.assertEqual(first.status_code, 429, first.text[:200])
            self.assertEqual(first.json()["budget"], "upload")
            self.assertIn("retry-after", first.headers)
        self.assertEqual(self.ingest([clean_claims()[0]], who="rev2").status_code, 200)  # normal budgets again

    def test_one_address_runs_out_even_across_accounts(self):
        with mock.patch.dict(os.environ, {"CLAIMGUARD_RATE_LIMIT_SCALE": "0.012"}):  # 120 uploads an hour -> 1.44
            self.assertEqual(self.ingest([clean_claims()[0]]).status_code, 200)
            other_account = self.ingest([clean_claims()[0]], who="rev2")  # same address, another account
            self.assertEqual(other_account.status_code, 429, other_account.text[:200])

    def test_the_sign_in_throttle_is_kept_in_the_database(self):
        from api_app.rate_limits import DatabaseLoginThrottle

        self.assertIsInstance(self.app.state.login_throttle, DatabaseLoginThrottle)
        self.app.state.login_throttle = DatabaseLoginThrottle(self.app.state.rate_limiter, limit=2, window=600)
        for _ in range(3):
            self.client.post("/api/v1/auth/login", json={"email": "x@sectest.example", "password": "wrong-password-1"})
        refused = self.client.post("/api/v1/auth/login", json={"email": "x@sectest.example", "password": "x"})
        self.assertEqual(refused.status_code, 429)
        # A second throttle object (another API process) sees the same count.
        self.assertTrue(DatabaseLoginThrottle(self.app.state.rate_limiter, limit=2, window=600).blocked("testclient"))


class RefusalAuditTests(ApiTestCase):
    def test_refused_requests_are_counted_into_one_audit_event(self):
        for _ in range(5):
            self.client.get("/api/v1/claims")  # 401
        self.client.post("/api/v1/ingest/jsonl", json={"text": "{}"}, headers=headers("auditor"))  # 403
        summary = self.app.state.refusals.take()
        self.assertEqual(summary["total"], 6)
        self.assertIn({"route_group": "/api/v1/claims", "status": 401, "count": 5}, summary["refused"])
        self.assertNotIn("testclient", str(summary))


class ModelEndpointTests(unittest.TestCase):
    def test_only_allowed_hosts_over_https_receive_claim_data(self):
        from AI_agent.endpoint_policy import EndpointNotAllowed, check_base_url

        check_base_url("https://integrate.api.nvidia.com/v1")
        check_base_url(None)  # the client's default, OpenAI
        check_base_url("http://localhost:11434/v1")  # a model on this machine
        for refused in ("https://evil.example/v1", "http://api.openai.com/v1"):
            with self.subTest(refused), self.assertRaises(EndpointNotAllowed):
                check_base_url(refused)

    def test_explanations_fall_back_to_the_engine_for_a_refused_endpoint(self):
        from api_app.services import _endpoint_allowed

        with mock.patch.dict(os.environ, {"CLAIMGUARD_AI_ALLOWED_HOSTS": "api.openai.com"}):
            self.assertFalse(_endpoint_allowed("https://integrate.api.nvidia.com/v1"))

    def test_drafting_shows_the_model_pseudonyms_not_real_identifiers(self):
        from rule_authoring.oracle import redact

        claim = clean_claims()[0]
        shown = redact(claim, set())
        self.assertNotIn(claim["patient_id"], str(shown))
        self.assertEqual(shown["member_id"] == shown["coverage"]["member_id"],
                         claim["member_id"] == claim["coverage"]["member_id"])



class ModelCallCounterTests(unittest.TestCase):
    """Review E6: model calls are counted by feature and model, and an hourly cap stops a runaway."""

    def test_calls_are_counted_and_the_cap_falls_back_to_the_engine(self):
        from AI_agent.llm_adapter import GroundedExplanationAgent, OpenAIExplanationProvider
        from api_app.monitoring import ModelCallCounter
        from tests.test_llm_prompt_security import RULE, VALID_RESPONSE, CapturingClient, finding

        counter = ModelCallCounter()
        agent = GroundedExplanationAgent(OpenAIExplanationProvider(CapturingClient(VALID_RESPONSE), "test-model"))
        with mock.patch("api_app.monitoring.model_calls", counter),                 mock.patch.dict(os.environ, {"CLAIMGUARD_AI_MAX_CALLS_PER_HOUR": "2"}):
            used = [agent.explain(finding(), RULE)["fallback_used"] for _ in range(3)]
        self.assertEqual(used, [False, False, True])  # the third call never reaches the model
        summary = counter.take()
        self.assertEqual(summary["total"], 2)
        self.assertIn({"feature": "explanation", "model": "test-model", "outcome": "capped", "count": 1}, summary["calls"])
        self.assertIsNone(counter.take())
