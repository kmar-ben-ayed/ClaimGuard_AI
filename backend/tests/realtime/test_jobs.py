"""Background jobs (docs/REALTIME.md, "Jobs"): the 202 flow, progress order, reattaching,
idempotency, interruption, role limits, and explanations published fallback first then upgraded,
never with their text in an event."""

import json
import os
import time
from unittest import mock

from AI_agent.llm_adapter import MockExplanationProvider
from tests import pg_support
from tests.realtime.support import RealtimeCase, receive_until
from tests.security.support import clean_claims, development_claims

TERMINAL = {"succeeded", "failed"}


class ScriptedModel(MockExplanationProvider):
    """A model whose explanation passes the guards and can be told apart from the fallback."""

    def explain(self, finding, rule):
        output = super().explain(finding, rule)
        return {**output, "explanation": "Scripted model: " + output["explanation"]}


class DownModel:
    def explain(self, finding, rule):
        raise TimeoutError("the provider did not answer within the timeout")


class JobCase(RealtimeCase):
    def jsonl(self, claims, extra_lines=()):
        return "\n".join([*(json.dumps(claim) for claim in claims), *extra_lines])

    def submit(self, who="reviewer", **body):
        return self.client.post("/api/v1/ingest/jobs", json={"format": "jsonl", **body}, headers=self.bearer(who))

    def wait(self, job_id, who="reviewer", timeout=40):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/v1/jobs/{job_id}", headers=self.bearer(who)).json()
            if job["state"] in TERMINAL:
                return job
            time.sleep(0.2)
        raise AssertionError(f"job {job_id} did not finish: {job}")

    def stored_events(self, prefix):
        with pg_support.psycopg.connect(self.database_url) as connection:
            rows = connection.execute("SELECT seq, type, topic, data FROM app.realtime_events WHERE type LIKE %s "
                                      "ORDER BY seq", (prefix + "%",)).fetchall()
        return rows

    def audit_types(self):
        return [event["event_type"] for event in pg_support.audit_events(self.audit_log_path)]


@pg_support.requires_postgres
class IngestJobTests(JobCase):
    def test_an_upload_job_answers_202_and_finishes_with_the_synchronous_result(self):
        claims = clean_claims()[:3]
        response = self.submit(text=self.jsonl(claims, ['{"not": "a claim"}']))
        self.assertEqual(response.status_code, 202, response.text)
        body = response.json()
        self.assertEqual(response.headers["location"], f"/api/v1/jobs/{body['job_id']}")
        self.assertEqual(body["state"], "queued")
        job = self.wait(body["job_id"])
        self.assertEqual(job["state"], "succeeded", job)
        self.assertEqual((job["total"], job["processed"], job["accepted"], job["rejected"]), (4, 4, 3, 1))
        self.assertEqual(job["rejected_reasons"], {"envelope_invalid": 1})
        result = self.client.get(f"/api/v1/jobs/{body['job_id']}?result=true", headers=self.bearer("reviewer")).json()["result"]
        self.assertEqual(sorted(c["claim_id"] for c in result["claims"]), sorted(c["claim_id"] for c in claims))
        self.assertEqual(result["rejected"][0]["reason"], "ENVELOPE_INVALID")
        types = self.audit_types()
        self.assertIn("job_created", types)
        self.assertIn("job_finished", types)

    def test_progress_arrives_claim_by_claim_and_the_terminal_state_comes_last(self):
        ws, _ = self.connect("reviewer")
        self.subscribe(ws, "jobs")
        claims = clean_claims()[:5]
        job_id = self.submit(text=self.jsonl(claims)).json()["job_id"]
        events = []
        message = None
        while not (message and message.get("type") == "job.state" and message["data"]["state"] in TERMINAL):
            message, _ = receive_until(ws, lambda m: m.get("type", "").startswith("job."))
            self.assertEqual(message["job_id"], job_id)
            events.append(message)
        states = [m["data"]["state"] for m in events if m["type"] == "job.state"]
        self.assertEqual(states[0], "queued")
        self.assertIn("running", states)
        self.assertEqual(states[-1], "succeeded")
        progress = [m["data"] for m in events if m["type"] == "job.progress"]
        self.assertEqual([p["index"] for p in progress], list(range(5)))
        self.assertEqual({p["claim_id"] for p in progress}, {c["claim_id"] for c in claims})
        self.assertTrue(all(set(p) <= {"job_id", "index", "claim_id", "outcome", "failed", "unable", "passed"} for p in progress))
        last_progress = max(i for i, m in enumerate(events) if m["type"] == "job.progress")
        self.assertGreater(len(events) - 1, last_progress)  # the terminal state follows every progress event

    def test_a_reloaded_page_reattaches_to_its_job(self):
        job_id = self.submit(text=self.jsonl(clean_claims()[:2])).json()["job_id"]
        self.wait(job_id)
        listed = self.client.get("/api/v1/jobs?kind=ingest", headers=self.bearer("reviewer")).json()["jobs"]
        self.assertEqual(listed[0]["job_id"], job_id)
        ws, _ = self.connect("reviewer")  # a new tab: replays the job's events
        self.subscribe(ws, "jobs")
        ws.send_json({"op": "resume", "last_seq": 0})
        terminal, _ = receive_until(ws, lambda m: m.get("type") == "job.state" and m["data"]["state"] == "succeeded")
        self.assertEqual(terminal["job_id"], job_id)

    def test_the_same_upload_again_reuses_the_job_and_audits_nothing_new(self):
        text = self.jsonl(clean_claims()[:3])
        first = self.submit(text=text).json()
        self.wait(first["job_id"])
        before = self.audit_types()
        again = self.submit(text=text)
        self.assertEqual(again.status_code, 202)
        self.assertEqual((again.json()["job_id"], again.json()["reused"]), (first["job_id"], True))
        self.assertEqual(self.audit_types(), before)
        # The synchronous endpoint shares the ingestion cache: no rule is evaluated or audited twice.
        sync = self.client.post("/api/v1/ingest/jsonl", json={"text": text}, headers=self.bearer("reviewer"))
        self.assertEqual(sync.status_code, 200)
        self.assertEqual(self.audit_types().count("rule_execution"), before.count("rule_execution"))

    def test_a_queued_job_survives_and_a_job_cut_off_mid_run_is_marked_interrupted(self):
        service = self.app.state.job_service
        service.stop()  # no worker: the job waits in the queue, as through a restart
        job_id = self.submit(text=self.jsonl(clean_claims()[:2])).json()["job_id"]
        self.assertEqual(self.client.get(f"/api/v1/jobs/{job_id}", headers=self.bearer("reviewer")).json()["state"], "queued")
        with pg_support.psycopg.connect(self.database_url, autocommit=True) as connection:
            connection.execute("UPDATE app.jobs SET state = 'running', started_at = now() - interval '5 minutes', "
                               "heartbeat_at = now() - interval '5 minutes' WHERE job_id = %s", (job_id,))
        self.assertEqual(service.sweep(), [job_id])
        job = self.client.get(f"/api/v1/jobs/{job_id}", headers=self.bearer("reviewer")).json()
        self.assertEqual((job["state"], job["failure"]), ("failed", "interrupted"))
        self.assertIn("server stopped", job["failure_message"])
        self.assertIn("job_finished", self.audit_types())
        # A queued job is never lost: started again, it runs.
        second = self.submit(text=self.jsonl(clean_claims()[3:5])).json()["job_id"]
        service.start()
        self.assertEqual(self.wait(second)["state"], "succeeded")

    def test_who_may_create_and_read_jobs(self):
        self.assertEqual(self.submit("auditor", text=self.jsonl(clean_claims()[:1])).status_code, 403)
        job_id = self.submit(text=self.jsonl(clean_claims()[:1])).json()["job_id"]
        self.assertEqual(self.client.get(f"/api/v1/jobs/{job_id}", headers=self.bearer("reviewer2")).status_code, 404)
        seen = self.client.get(f"/api/v1/jobs/{job_id}", headers=self.bearer("auditor"))
        self.assertEqual(seen.status_code, 200)
        self.assertEqual(seen.json()["owner"], "reviewer@rt.example")  # identity from the sign-in
        self.assertEqual(self.client.get("/api/v1/jobs", headers=self.bearer("reviewer2")).json()["jobs"], [])

    def test_a_bad_request_is_refused_before_any_job_exists(self):
        refused = self.client.post("/api/v1/ingest/jobs", json={"format": "csv", "text": "x"}, headers=self.bearer("reviewer"))
        self.assertEqual(refused.status_code, 422)
        self.assertNotIn("job_created", self.audit_types())


@pg_support.requires_postgres
class JobLimitTests(JobCase):
    environment = {"CLAIMGUARD_JOBS_PER_ACCOUNT": "1", "CLAIMGUARD_JOBS_MAX": "2"}

    def test_running_jobs_are_capped_per_account_and_overall(self):
        self.app.state.job_service.stop()  # keep them queued
        self.assertEqual(self.submit(text=self.jsonl(clean_claims()[:1])).status_code, 202)
        mine = self.submit(text=self.jsonl(clean_claims()[1:2]))
        self.assertEqual((mine.status_code, mine.json()["code"]), (429, "too_many_jobs"))
        self.assertEqual(self.submit("reviewer2", text=self.jsonl(clean_claims()[2:3])).status_code, 202)
        overall = self.submit("administrator", text=self.jsonl(clean_claims()[3:4]))
        self.assertEqual((overall.status_code, overall.json()["code"]), (429, "too_many_jobs"))


@pg_support.requires_postgres
class ExplainJobTests(JobCase):
    def setUp(self):
        super().setUp()
        claims = development_claims()[:12]  # the development set has failing and unassessable claims
        upload = self.client.post("/api/v1/ingest/jsonl", json={"text": self.jsonl(claims)}, headers=self.bearer("reviewer"))
        self.assertEqual(upload.status_code, 200, upload.text[:300])
        evaluations = upload.json()["evaluations"]
        self.claim_ids = [cid for cid, results in evaluations.items()
                          if any(r["status"] in ("FAIL", "UNABLE_TO_ASSESS") for r in results)][:3]
        self.assertTrue(self.claim_ids, "the test needs claims with findings to explain")
        self.timeouts = []

    def scripted(self, model):
        def factory(timeout):
            self.timeouts.append(timeout)
            return model, "scripted-model"
        self.app.state.explanation_service.provider_factory = factory

    def explain(self, ids=None):
        response = self.client.post("/api/v1/explanations/jobs", json={"claim_ids": ids or self.claim_ids},
                                    headers=self.bearer("reviewer"))
        self.assertEqual(response.status_code, 202, response.text)
        return self.wait(response.json()["job_id"])

    def test_each_finding_is_published_fallback_first_then_upgraded(self):
        self.scripted(ScriptedModel())
        job = self.explain()
        self.assertEqual(job["state"], "succeeded")
        self.assertGreater(job["explained_llm"], 0)
        self.assertEqual(job["explained_fallback"], 0)
        self.assertEqual(self.timeouts, [20.0])  # the model timeout for jobs
        stages = [(row[3]["claim_id"], row[3]["rule_id"], row[3]["source"]) for row in self.stored_events("explanation.stage")]
        for claim_id, rule_id in {(c, r) for c, r, _ in stages}:
            self.assertEqual([s for c, r, s in stages if (c, r) == (claim_id, rule_id)], ["fallback", "llm"])
        stored = self.client.get(f"/api/v1/claims/{self.claim_ids[0]}/explanations", headers=self.bearer("auditor")).json()
        first = stored["explanations"][0]
        self.assertEqual((first["source"], first["current"]), ("llm", True))
        self.assertTrue(first["explanation"]["explanation"].startswith("Scripted model: "))
        summary = self.client.get(f"/api/v1/explanations/summary?claim_ids={','.join(self.claim_ids)}",
                                  headers=self.bearer("auditor")).json()["claims"]
        self.assertEqual(summary[self.claim_ids[0]]["fallback"], 0)

    def test_no_explanation_text_ever_reaches_an_event(self):
        self.scripted(ScriptedModel())
        self.explain()
        texts = []
        for claim_id in self.claim_ids:
            for item in self.client.get(f"/api/v1/claims/{claim_id}/explanations", headers=self.bearer("reviewer")).json()["explanations"]:
                texts += [item["explanation"]["explanation"], item["explanation"].get("recommendation", "")]
        events = json.dumps([row[3] for row in self.stored_events("")], default=str)
        for text in filter(None, texts):
            self.assertNotIn(text[:40], events)
        self.assertNotIn("Scripted model", events)

    def test_an_unavailable_model_leaves_the_fallback_and_says_how_many(self):
        self.scripted(DownModel())
        job = self.explain()
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(job["explained_llm"], 0)
        self.assertGreater(job["explained_fallback"], 0)
        sources = {row[3]["source"] for row in self.stored_events("explanation.stage")}
        self.assertEqual(sources, {"fallback"})
        stored = self.client.get(f"/api/v1/claims/{self.claim_ids[0]}/explanations", headers=self.bearer("reviewer")).json()
        self.assertTrue(all(item["source"] == "fallback" for item in stored["explanations"]))

    def test_the_same_claims_again_reuse_the_job(self):
        self.scripted(ScriptedModel())
        first = self.explain()
        again = self.client.post("/api/v1/explanations/jobs", json={"claim_ids": self.claim_ids}, headers=self.bearer("reviewer"))
        self.assertEqual((again.json()["job_id"], again.json()["reused"]), (first["job_id"], True))

    def test_unknown_claims_and_auditors_are_refused(self):
        unknown = self.client.post("/api/v1/explanations/jobs", json={"claim_ids": ["CG-NOPE"]}, headers=self.bearer("reviewer"))
        self.assertEqual(unknown.status_code, 404)
        auditor = self.client.post("/api/v1/explanations/jobs", json={"claim_ids": self.claim_ids}, headers=self.bearer("auditor"))
        self.assertEqual(auditor.status_code, 403)
