"""The realtime feature end to end (docs/REALTIME.md), on one app with real accounts:

- ScenarioTests: a reviewer starts an upload job, a second reviewer sees the queue change, an
  auditor sees the audit tail, an administrator drafts a rule (scripted model, no real model call)
  and watches its stream. Each step prints PASS or FAIL (src/realtime_demo_check.py runs it).
- AllProducersScanTests: every producer runs (upload job, explain job, workflow transitions,
  presence, audit tail, rule drafting, sign-outs), then every stored event and every frame a socket
  received is scanned for patient and member ids, notes, explanation text, rule text, reasons,
  names, emails, session tokens and tickets.
"""

import json
import time
from typing import Callable

from api_app.main import create_app
from fastapi.testclient import TestClient
from rule_authoring.llm import AuthoringModels
from rule_authoring.service import AuthoringSettings
from tests import pg_support
from tests.realtime.support import ACCOUNTS, RealtimeCase, receive_until
from tests.realtime.test_jobs import ScriptedModel
from tests.security.support import development_claims
from tests.test_rule_authoring import PROPOSE_TOTAL_LIMIT, TOTAL_LIMIT_RULE, TOTAL_LIMIT_SPEC, drafter, oracle, total_limit_truth

TERMINAL_JOB = {"succeeded", "failed"}
REJECT_REASON = "Scan check: policy exclusion confirmed by phone"
INFO_REQUEST = {"physician_name": "Dr Scan Example", "recipient_reference": "scan-desk-reference",
                "message": "Scan check: please send the signed service note.", "reason": "Scan check: note missing"}


class EndToEndCase(RealtimeCase):
    """RealtimeCase with a scripted rule drafter and oracle, so drafting needs no model."""

    def start_app(self, folder=None):
        models = AuthoringModels(drafter=drafter({"action": "check", "spec": TOTAL_LIMIT_SPEC}, PROPOSE_TOTAL_LIMIT),
                                 oracle=oracle(total_limit_truth))
        app = create_app(audit_log_path=folder or self.audit_log_path, load_models_from_environment=False,
                         compatibility_mode=False, auth_tokens={}, authoring_models=models,
                         authoring_settings=AuthoringSettings(missing_data_questions=False))
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return app, client

    def jsonl(self, claims):
        return "\n".join(json.dumps(claim) for claim in claims)

    def wait_job(self, job_id, who="reviewer", timeout=40):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/v1/jobs/{job_id}", headers=self.bearer(who)).json()
            if job["state"] in TERMINAL_JOB:
                return job
            time.sleep(0.2)
        raise AssertionError(f"job {job_id} did not finish")


@pg_support.requires_postgres
class ScenarioTests(EndToEndCase):
    def step(self, name: str, check: Callable[[], object]):
        try:
            result = check()
        except Exception as error:  # noqa: BLE001 - every failure is reported, then fails the test
            print(f"FAIL  {name}: {type(error).__name__}: {error}", flush=True)
            self.failures.append(name)
            return None
        print(f"PASS  {name}", flush=True)
        return result

    def test_reviewer_auditor_and_administrator_scenario(self):
        self.failures: list[str] = []
        print("\nRealtime scenario (docs/REALTIME.md)", flush=True)
        claims = development_claims()[:4]

        self.step("sign in a reviewer, a second reviewer, an auditor and an administrator",
                  lambda: [self.token(who) for who in ("reviewer", "reviewer2", "auditor", "administrator")])

        def sockets():
            opened = {}
            for who, topics in (("reviewer2", ["queue"]), ("auditor", ["audit", "queue"]), ("administrator", ["rules.drafts"])):
                ws, _ = self.connect(who)
                ack = self.subscribe(ws, *topics)
                self.assertEqual(ack["refused"], [], who)
                opened[who] = ws
            return opened
        ws = self.step("each opens a live socket and subscribes (queue / audit / rules.drafts)", sockets) or {}

        def ingest():
            response = self.client.post("/api/v1/ingest/jobs", json={"format": "jsonl", "text": self.jsonl(claims)},
                                        headers=self.bearer("reviewer"))
            self.assertEqual(response.status_code, 202, response.text)
            job = self.wait_job(response.json()["job_id"])
            self.assertEqual(job["state"], "succeeded")
            return job
        self.step("the reviewer starts an ingest job; it answers 202 and succeeds", ingest)

        def queue_updates():
            seen = set()
            wanted = {claim["claim_id"] for claim in claims}
            while not wanted <= seen:
                message, _ = receive_until(ws["reviewer2"], lambda m: m.get("type") == "claim.ingested")
                self.assertLessEqual(set(message["data"]), {"state", "review_priority", "failed", "unable", "replaced"})
                seen.add(message["claim_id"])
        self.step("the second reviewer receives a queue update for every uploaded claim", queue_updates)

        def audit_tail():
            message, _ = receive_until(ws["auditor"], lambda m: m.get("type") in ("audit.appended", "audit.batch_appended"))
            self.assertNotIn("actor", message["data"])
            listed = self.client.get("/api/v1/audit/events?limit=500", headers=self.bearer("auditor")).json()["events"]
            if message["type"] == "audit.appended":
                row = next(event for event in listed if event["index"] == message["data"]["index"])
                self.assertEqual(row["entry_hash"], message["data"]["entry_hash"])
        self.step("the auditor receives audit-tail events matching GET /audit/events", audit_tail)

        def draft_stream():
            response = self.client.post("/api/v1/rules/drafts", json=TOTAL_LIMIT_RULE, headers=self.bearer("administrator"))
            self.assertEqual(response.status_code, 202, response.text)
            draft_id = response.json()["draft_id"]
            states = []
            while "awaiting_confirmation" not in states:
                message, _ = receive_until(ws["administrator"], lambda m: m.get("type", "").startswith("draft."), timeout=20)
                self.assertEqual(message["data"]["draft_id"], draft_id)
                if message["type"] == "draft.state":
                    states.append(message["data"]["state"])
            self.assertEqual(states[0], "queued")
            return states
        self.step("the administrator drafts a rule (scripted model) and receives its stream", draft_stream)

        def drafts_are_admin_only():
            refused = self.subscribe(ws["reviewer2"], "rules.drafts")["refused"]
            self.assertEqual(refused[0]["code"], "forbidden")
        self.step("a reviewer may not subscribe to rule drafting", drafts_are_admin_only)

        print(f"{'PASS' if not self.failures else 'FAIL'}  scenario: {7 - len(self.failures)} of 7 steps passed", flush=True)
        self.assertEqual(self.failures, [])


@pg_support.requires_postgres
class AllProducersScanTests(EndToEndCase):
    def test_no_event_from_any_producer_carries_personal_data_text_or_secrets(self):
        claims = development_claims()[:12]
        watcher, _ = self.connect("administrator")
        self.subscribe(watcher, "system", "queue", "audit", "rules.drafts", "jobs",
                       *[f"claim:{claim['claim_id']}" for claim in claims])
        tickets = [self.ticket(who) for who in ("reviewer", "auditor", "reviewer2")]

        # Uploads, as a job (job.*, claim.ingested, audit tail).
        job = self.client.post("/api/v1/ingest/jobs", json={"format": "jsonl", "text": self.jsonl(claims)},
                               headers=self.bearer("reviewer")).json()
        result = self.client.get(f"/api/v1/jobs/{self.wait_job(job['job_id'])['job_id']}?result=true",
                                 headers=self.bearer("reviewer")).json()["result"]
        with_findings = [cid for cid, results in result["evaluations"].items()
                         if any(r["status"] in ("FAIL", "UNABLE_TO_ASSESS") for r in results)][:3]
        self.assertTrue(with_findings)

        # Explanations, fallback then the scripted model's (explanation.stage).
        self.app.state.explanation_service.provider_factory = lambda timeout: (ScriptedModel(), "scripted-model")
        explain = self.client.post("/api/v1/explanations/jobs", json={"claim_ids": with_findings}, headers=self.bearer("reviewer"))
        self.assertEqual(self.wait_job(explain.json()["job_id"])["state"], "succeeded")

        # Workflow transitions with free text in them (workflow.changed).
        first, second = with_findings[0], next(cid for cid in result["evaluations"] if cid not in with_findings)
        post = lambda path, body=None: self.client.post(path, json=body, headers=self.bearer("reviewer"))
        self.assertEqual(post(f"/api/v1/claims/{first}/information-requests", INFO_REQUEST).status_code, 201)
        self.assertEqual(post(f"/api/v1/claims/{first}/physician-responses", {"response": "Scan check: note attached"}).status_code, 201)
        self.assertEqual(post(f"/api/v1/claims/{second}/workflow/decision", {"decision": "reject", "reason": REJECT_REASON,
                                                                            "notes": "Scan check: reviewer note"}).status_code, 200)

        # Presence (presence.changed), rule drafting (draft.*), the audit tail, a check, sign-outs.
        self.client.put(f"/api/v1/claims/{first}/presence", headers=self.bearer("reviewer2"))
        self.client.delete(f"/api/v1/claims/{first}/presence", headers=self.bearer("reviewer2"))
        draft = self.client.post("/api/v1/rules/drafts", json=TOTAL_LIMIT_RULE, headers=self.bearer("administrator"))
        self.assertEqual(draft.status_code, 202, draft.text)
        self.client.get("/api/v1/audit/verify", headers=self.bearer("auditor"))
        self.client.post("/api/v1/auth/logout", headers=self.bearer("auditor"))
        self.app.state.audit_tail.flush()
        self.publish("queue", 1)
        _, frames = receive_until(watcher, lambda m: m.get("type") == "test.counter", timeout=20)

        with pg_support.psycopg.connect(self.database_url) as connection:
            stored = connection.execute("SELECT type, topic, claim_id, job_id, audience, data FROM app.realtime_events").fetchall()
        types = {row[0] for row in stored}
        for producer in ("job.state", "job.progress", "claim.ingested", "explanation.stage", "workflow.changed",
                         "presence.changed", "draft.state", "audit.batch_appended", "audit.appended", "audit.verified",
                         "session.ended"):
            self.assertIn(producer, types)  # the scan covers every producer
        haystack = json.dumps([list(map(str, row)) for row in stored]) + json.dumps(frames)

        forbidden = {"token or ticket": [*tickets, *self.tokens.values()]}
        forbidden["names and emails"] = [value for pair in ACCOUNTS.values() for value in pair]
        forbidden["patient and member ids, notes"] = [str(claim[key]) for claim in claims
                                                      for key in ("patient_id", "member_id", "notes") if claim.get(key)]
        forbidden["reasons and free text"] = [REJECT_REASON, "Scan check", *INFO_REQUEST.values()]
        forbidden["rule text"] = [TOTAL_LIMIT_RULE["title"], TOTAL_LIMIT_RULE["logic"], TOTAL_LIMIT_RULE["corrective_action"],
                                  *TOTAL_LIMIT_SPEC["messages"].values()]
        explanations = []
        for claim_id in with_findings:
            for item in self.client.get(f"/api/v1/claims/{claim_id}/explanations", headers=self.bearer("reviewer")).json()["explanations"]:
                text = item["explanation"].get("explanation") if isinstance(item["explanation"], dict) else None
                if text:
                    explanations.append(text)
        self.assertTrue(any(text.startswith("Scripted model") for text in explanations))
        forbidden["explanation text"] = explanations + ["Scripted model"]
        for label, values in forbidden.items():
            for value in values:
                with self.subTest(label, value=value[:40]):
                    self.assertNotIn(value, haystack)
        self.assertNotIn("@", haystack)
        # Field names too ("reason" is left out: job.progress names a reject *code* there, from a fixed set).
        for key in ("patient_id", "member_id", "notes", "explanation", "logic", "token", "ticket", "actor"):
            with self.subTest(field=key):
                self.assertNotIn(f'"{key}"', haystack)
