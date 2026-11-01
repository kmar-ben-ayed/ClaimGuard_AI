"""T3 / T7: the API as each role and as an outsider sees it (findings 7, 8, 9, 13; plans P2.4, P4.1, P4.4).

What already holds is kept here as regression tests: every write route refuses anonymous callers
(401) and auditors (403), and a foreign origin gets no CORS permission."""

import copy
import re

from api_app.accounts import LoginThrottle

from tests import pg_support
from tests.security.support import ApiTestCase, clean_claims, headers

PUBLIC_WRITES = {"/api/v1/auth/login", "/api/v1/auth/invitations/accept"}
AUDITOR_MAY_WRITE = {"/api/v1/auth/logout"}


class RouteAccessTests(ApiTestCase):
    def write_routes(self):
        for route in self.app.routes:
            path = getattr(route, "path", "")
            methods = getattr(route, "methods", set()) & {"POST", "PUT", "PATCH", "DELETE"}
            if path.startswith("/api") and methods:
                yield path, methods

    def test_every_write_route_refuses_anonymous_callers_and_auditors(self):
        unexpected = []
        for path, methods in self.write_routes():
            url = re.sub(r"\{[^}]+\}", "X1", path)
            for method in methods:
                anonymous = self.client.request(method, url, json={}).status_code
                auditor = self.client.request(method, url, json={}, headers=headers("auditor")).status_code
                if path not in PUBLIC_WRITES and anonymous != 401:
                    unexpected.append(f"{method} {path}: anonymous got {anonymous}")
                if path not in PUBLIC_WRITES | AUDITOR_MAY_WRITE and auditor != 403:
                    unexpected.append(f"{method} {path}: auditor got {auditor}")
        self.assertEqual(unexpected, [])

    def test_a_foreign_origin_gets_no_cors_permission(self):
        response = self.client.options(
            "/api/v1/claims",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
        )
        self.assertNotIn(response.headers.get("access-control-allow-origin"), ("*", "https://evil.example"))

    def test_malformed_json_gets_a_short_error_without_internals(self):
        response = self.client.post(
            "/api/v1/ingest/jsonl", content=b"{not json",
            headers={**headers("rev1"), "Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("Traceback", response.text)
        self.assertNotIn("site-packages", response.text)


class HeaderAndDocsTests(ApiTestCase):
    def test_api_responses_carry_security_headers(self):
        response = self.client.get("/api/v1/claims", headers=headers("rev1"))
        self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")
        self.assertIn("frame-ancestors 'none'", response.headers.get("content-security-policy", ""))
        self.assertIsNotNone(response.headers.get("referrer-policy"))

    def test_api_docs_are_not_public_outside_development(self):
        self.assertEqual(self.client.get("/openapi.json").status_code, 404)
        self.assertEqual(self.client.get("/docs").status_code, 404)


class ExplanationTests(ApiTestCase):
    def test_an_explanation_is_about_the_stored_claim_not_a_client_copy(self):
        claim = clean_claims()[0]
        self.assertEqual(self.ingest([claim]).status_code, 200)
        forged = {**copy.deepcopy(claim), "invoice_number": None}  # R001 would fail on this copy

        response = self.client.post(
            "/api/v1/explanations", headers=headers("rev1"),
            json={"claim": forged, "rule_id": "R001", "provider": "mock"},
        )

        if response.status_code < 400:
            self.assertEqual(response.json()["finding"]["status"], "PASS",
                             "the explanation describes a claim that is not the stored one")


class LoginAuditTests(ApiTestCase):
    def test_the_audit_log_never_holds_a_raw_client_address(self):
        self.app.state.login_throttle = LoginThrottle(limit=3)
        for _ in range(4):
            self.client.post("/api/v1/auth/login", json={"email": "nobody@sectest.example", "password": "wrong-password-1"})

        events = pg_support.audit_events(self.audit_log_path)
        self.assertIn("login_rate_limited", {e["event_type"] for e in events})
        self.assertNotIn("testclient", str([e["payload"] for e in events]))  # TestClient's client address

    def test_failed_sign_ins_for_unknown_emails_are_counted_not_logged_one_by_one(self):
        """P0.3: anyone can make these, so they must not grow the audit log one event each."""
        for number in range(10):
            self.client.post("/api/v1/auth/login", json={"email": f"nobody{number}@sectest.example", "password": "wrong-password-1"})
        unknown = [e for e in pg_support.audit_events(self.audit_log_path) if e["claim_id"] == "user:unknown"]
        self.assertEqual([e["event_type"] for e in unknown], ["login_failed"])
        summary = self.app.state.unknown_account_failures.take_due(force=True)
        self.assertEqual(summary["attempts"], 9)
        self.assertEqual(summary["distinct_emails"], 9)

    def test_a_failed_sign_in_keeps_no_typed_email(self):
        self.client.post("/api/v1/auth/login", json={"email": "nobody@sectest.example", "password": "wrong-password-1"})
        events = pg_support.audit_events(self.audit_log_path)
        self.assertIn("login_failed", {e["event_type"] for e in events})
        self.assertNotIn("nobody@sectest.example", str(events))
