"""Streaming claim validation, WebSocket /api/v1/ws/validate (docs/REALTIME.md, "Streaming
validation"): the same results and the same audit as POST /claims/evaluate, each result audited
before it is sent, reviewers and administrators only, ticket sign-in, Origin, rate and size limits."""

import json
import os
from unittest import mock

from starlette.websockets import WebSocketDisconnect

from audit.logger import AuditWriteError
from tests import pg_support
from tests.realtime.support import ORIGIN, Closed, RealtimeCase, receive
from tests.security.support import development_claims

PATH = "/api/v1/ws/validate"


@pg_support.requires_postgres
class StreamingValidationTests(RealtimeCase):
    def open_validate(self, who="reviewer", origin=ORIGIN):
        ws = self.open_socket(path=PATH, origin=origin)
        ws.send_json({"op": "auth", "ticket": self.ticket(who)})
        return ws

    def welcome(self, who="reviewer"):
        ws = self.open_validate(who)
        hello = receive(ws)
        self.assertEqual(hello["op"], "welcome", hello)
        return ws, hello

    def stream(self, ws, claim, request_id="req-1"):
        ws.send_json({"op": "validate", "id": request_id, "claim": claim})
        rules = []
        while True:
            message = receive(ws, timeout=15)
            if message["op"] == "rule":
                rules.append(message)
            else:
                return rules, message

    def rule_executions(self):
        return [event for event in pg_support.audit_events(self.audit_log_path) if event["event_type"] == "rule_execution"]

    def test_each_rule_streams_then_a_summary_equal_to_the_rest_answer(self):
        claim = development_claims()[0]
        ws, hello = self.welcome()
        self.assertEqual((hello["role"], hello["claims_per_minute"]), ("reviewer", 30))
        rules, summary = self.stream(ws, claim)
        self.assertEqual(summary["op"], "summary", summary)
        self.assertEqual([m["index"] for m in rules], list(range(summary["total"])))
        self.assertTrue(all(m["total"] == summary["total"] and m["id"] == "req-1" for m in rules))
        self.assertEqual({m["evaluation_id"] for m in rules}, {summary["evaluation_id"]})
        rest = self.client.post("/api/v1/claims/evaluate", json={"claim": claim}, headers=self.bearer("reviewer")).json()
        self.assertEqual([m["result"] for m in rules], rest["results"])  # the same engine, the same order
        counts = {}
        for result in rest["results"]:
            counts[result["status"]] = counts.get(result["status"], 0) + 1
        self.assertEqual(summary["counts"], counts)
        self.assertTrue(summary["rules_version"])

    def test_it_is_audited_exactly_like_post_claims_evaluate(self):
        claim = development_claims()[1]
        ws, _ = self.welcome()
        _, summary = self.stream(ws, claim)
        streamed = [e for e in self.rule_executions() if e["payload"]["evaluation_id"] == summary["evaluation_id"]]
        self.client.post("/api/v1/claims/evaluate", json={"claim": claim}, headers=self.bearer("reviewer"))
        rest_id = self.rule_executions()[-1]["payload"]["evaluation_id"]
        rest = [e for e in self.rule_executions() if e["payload"]["evaluation_id"] == rest_id]
        self.assertEqual(len(streamed), summary["total"])
        strip = lambda event: ({k: v for k, v in event["payload"].items() if k != "evaluation_id"},
                               event["claim_id"], event["actor"])
        self.assertEqual([strip(e) for e in streamed], [strip(e) for e in rest])

    def test_a_result_is_never_sent_before_it_is_audited(self):
        ws, _ = self.welcome()
        logger = self.app.state.claim_service.audit_logger
        with mock.patch.object(logger, "log", side_effect=AuditWriteError("disk full")):
            rules, outcome = self.stream(ws, development_claims()[0])
        self.assertEqual(rules, [])
        self.assertEqual((outcome["op"], outcome["code"]), ("error", "audit_unavailable"))

    def test_an_invalid_claim_is_refused_like_the_rest_endpoint(self):
        ws, _ = self.welcome()
        claim = {**development_claims()[0]}
        del claim["claim_id"]
        rules, outcome = self.stream(ws, claim)
        self.assertEqual((rules, outcome["code"]), ([], "invalid_claim"))
        ws.send_json({"op": "validate", "id": "x", "claim": "not an object"})
        self.assertEqual(receive(ws)["code"], "invalid_claim")
        ws.send_json({"op": "dance"})
        self.assertEqual(receive(ws)["code"], "unknown_op")

    def test_auditors_are_refused_and_a_ticket_is_needed(self):
        ws = self.open_validate("auditor")
        with self.assertRaises(Closed) as refused:
            receive(ws)
        self.assertEqual(refused.exception.code, 4403)
        ws = self.open_socket(path=PATH)
        ws.send_json({"op": "auth", "ticket": "not-a-ticket"})
        with self.assertRaises(Closed) as closed:
            receive(ws)
        self.assertEqual(closed.exception.code, 4401)
        administrator, hello = self.welcome("administrator")
        self.assertEqual(hello["role"], "administrator")

    def test_another_sites_page_is_refused(self):
        with self.assertRaises(WebSocketDisconnect) as refused:
            self.open_socket(path=PATH, origin="https://evil.example")
        self.assertEqual(refused.exception.code, 4403)

    def test_the_per_connection_rate_limit(self):
        with mock.patch.dict(os.environ, {"CLAIMGUARD_WS_VALIDATE_PER_MINUTE": "2"}):
            ws, hello = self.welcome()
        self.assertEqual(hello["claims_per_minute"], 2)
        claim = development_claims()[0]
        for request_id in ("a", "b"):
            self.assertEqual(self.stream(ws, claim, request_id)[1]["op"], "summary")
        rules, refused = self.stream(ws, claim, "c")
        self.assertEqual((rules, refused["code"], refused["id"]), ([], "rate_limited", "c"))
        self.assertGreater(refused["retry_after"], 0)

    def test_a_message_over_the_size_limit_closes_the_socket(self):
        with mock.patch.dict(os.environ, {"CLAIMGUARD_WS_VALIDATE_MAX_BYTES": "2048"}):
            ws, hello = self.welcome()
        self.assertEqual(hello["max_message_bytes"], 2048)
        ws.send_text(json.dumps({"op": "validate", "claim": {"notes": "x" * 4000}}))
        with self.assertRaises(Closed) as closed:
            receive(ws)
        self.assertEqual(closed.exception.code, 1009)

    def test_signing_out_ends_validation(self):
        ws, _ = self.welcome()
        self.client.post("/api/v1/auth/logout", headers=self.bearer("reviewer"))
        ws.send_json({"op": "validate", "id": "late", "claim": development_claims()[0]})
        with self.assertRaises(Closed) as closed:
            receive(ws)
        self.assertEqual(closed.exception.code, 4401)
