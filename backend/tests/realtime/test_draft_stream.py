"""The rule-drafting live stream (rules.drafts, docs/REALTIME.md "Rule drafting"): which events
each transition publishes, that only administrators receive them, and that they carry no text."""

import json
import unittest

from tests import pg_support
from tests import test_rule_authoring as authoring
from tests.realtime.support import RealtimeCase, nothing_within, receive_until
from tests.test_rule_authoring import (ADMIN, PROPOSE_TOTAL_LIMIT, TOTAL_LIMIT_RULE, TOTAL_LIMIT_SPEC, drafter, oracle,
                                       strict_reading_until_confirmed)

CHECK_NAMES = {"fields_and_types", "author_examples", "independent_reading", "not_constant", "dataset_dry_run"}


class DraftEventFlowTests(unittest.TestCase):
    """Scripted drafting (no model), then the events it stored, in order. Borrows the authoring
    tests' app and helpers without inheriting (and so re-running) their tests."""

    setUp = authoring.AuthoringApiTests.setUp
    client = authoring.AuthoringApiTests.client
    submit = authoring.AuthoringApiTests.submit
    answer = authoring.AuthoringApiTests.answer

    def events(self, draft_id: str) -> list[tuple[str, dict]]:
        url = pg_support.app_database_url(self.root / "outputs" / "audit.jsonl")
        with pg_support.psycopg.connect(url) as connection:
            rows = connection.execute("SELECT type, data FROM app.realtime_events WHERE topic = 'rules.drafts' "
                                      "ORDER BY seq").fetchall()
        return [(type_, data) for type_, data in rows if data.get("draft_id") == draft_id]

    def states(self, events):
        return [data["state"] for type_, data in events if type_ == "draft.state"]

    def test_a_drafted_rule_publishes_each_state_each_turn_and_each_check(self):
        client = self.client(drafter({"action": "check", "spec": TOTAL_LIMIT_SPEC}, PROPOSE_TOTAL_LIMIT))
        draft = self.submit(client)
        client.post(f"/api/v1/rules/drafts/{draft['draft_id']}/confirm", headers=ADMIN)
        events = self.events(draft["draft_id"])
        self.assertEqual(self.states(events), ["queued", "drafting", "checking", "awaiting_confirmation", "active"])
        first = next(data for type_, data in events if type_ == "draft.state")
        self.assertEqual((first.get("previous"), first["rule_id"]), (None, draft["rule_id"]))  # None is left out
        steps = [data for type_, data in events if type_ == "draft.step"]
        # A passing check is proposed at once (auto-propose): the session ends on turn 1.
        self.assertEqual([(s["turn"], s["action"], s["ok"]) for s in steps], [(1, "check", True)])
        self.assertEqual(steps[0]["problems"], 0)
        checks = {data["check"]: data["passed"] for type_, data in events if type_ == "draft.check_result"}
        self.assertTrue(set(checks) <= CHECK_NAMES and checks)
        self.assertTrue(all(checks.values()))

    def test_a_question_for_the_admin_is_announced_by_its_ids_only(self):
        ask = {"action": "ask_author", "question": "Is a total of exactly 10000 allowed?",
               "options": ["Yes: a total of exactly 10000 passes", "No: a total of exactly 10000 fails"]}
        client = self.client(drafter(ask, PROPOSE_TOTAL_LIMIT))
        draft = self.submit(client)
        question = draft["questions"][0]
        self.answer(client, draft, question, ask["options"][0])
        events = self.events(draft["draft_id"])
        waiting = [data for type_, data in events if type_ == "draft.question_waiting"]
        self.assertEqual(waiting, [{"draft_id": draft["draft_id"], "question_id": question["question_id"]}])
        self.assertIn("awaiting_author", self.states(events))
        self.assertIn(("draft.step", "ask_author"), [(t, d.get("action")) for t, d in events])
        self.assert_no_text(events, [ask["question"], *ask["options"], TOTAL_LIMIT_RULE["logic"], TOTAL_LIMIT_RULE["title"]])

    def test_a_failed_check_is_published_as_failed(self):
        client = self.client(drafter(PROPOSE_TOTAL_LIMIT), oracle(strict_reading_until_confirmed), independent_reading="block")
        draft = self.submit(client)
        events = self.events(draft["draft_id"])
        checks = {data["check"]: data["passed"] for type_, data in events if type_ == "draft.check_result"}
        self.assertFalse(checks["independent_reading"])
        waiting = [data for type_, data in events if type_ == "draft.question_waiting"]
        self.assertEqual(len(waiting), len(draft["questions"]))  # one per case question

    def test_when_drafting_stops_a_choice_is_announced_and_cancelling_ends_it(self):
        client = self.client(drafter())  # no model reply at all
        draft = self.submit(client, {**TOTAL_LIMIT_RULE, "title": "Claim total limit 3"})
        choice = draft["questions"][-1]
        self.answer(client, draft, choice, "2")  # "Cancel this draft"
        events = self.events(draft["draft_id"])
        self.assertIn(("draft.choice_waiting", {"draft_id": draft["draft_id"], "question_id": choice["question_id"]}),
                      [(t, d) for t, d in events])
        self.assertEqual(self.states(events)[-1], "cancelled")
        self.assert_no_text(events, choice["options"])

    def test_a_rejected_draft_says_so(self):
        client = self.client(drafter({"action": "unsupported", "reason": "x"}, {"action": "unsupported", "reason": "x"}),
                             max_drafting_minutes=0)
        draft = self.submit(client, {**TOTAL_LIMIT_RULE, "title": "Claim total limit 4"})
        states = self.states(self.events(draft["draft_id"]))
        self.assertEqual(states[0], "queued")
        self.assertIn(states[-1], {"rejected", "awaiting_author"})  # rejected, or stopped for the admin's choice

    def assert_no_text(self, events, texts):
        haystack = json.dumps(events)
        for text in texts:
            for piece in (text, text[:20]):
                self.assertNotIn(piece, haystack)


@pg_support.requires_postgres
class DraftTopicAccessTests(RealtimeCase):
    def test_only_administrators_receive_draft_events(self):
        admin, _ = self.connect("administrator")
        self.assertEqual(self.subscribe(admin, "rules.drafts")["topics"], ["rules.drafts"])
        for role in ("reviewer", "auditor"):
            with self.subTest(role):
                ws, _ = self.connect(role)
                ack = self.subscribe(ws, "rules.drafts", "queue")
                self.assertEqual(ack["refused"], [{"topic": "rules.drafts", "code": "forbidden"}])
                stream = self.client.get("/api/v1/events/stream?topics=rules.drafts", headers=self.bearer(role))
                self.assertEqual(stream.status_code, 403)
        reviewer, _ = self.connect("reviewer")
        self.subscribe(reviewer, "queue")
        submitted = self.client.post("/api/v1/rules/drafts", json=TOTAL_LIMIT_RULE, headers=self.bearer("administrator"))
        self.assertEqual(submitted.status_code, 202, submitted.text)
        event, _ = receive_until(admin, lambda m: m.get("type") == "draft.state")
        self.assertEqual(event["data"]["draft_id"], submitted.json()["draft_id"])
        self.assertEqual(event["data"]["state"], "queued")
        self.assertTrue(nothing_within(reviewer))


class CheckNameTests(unittest.TestCase):
    def test_every_code_check_has_a_name_the_event_schema_accepts(self):
        """A new check in rule_authoring/checks.py must be added to drafting.CheckName, or its
        results would be refused (and missing from the live timeline)."""
        import re
        import typing
        from pathlib import Path

        from api_app.realtime.drafting import CheckName

        source = (Path(authoring.BACKEND_ROOT) / "src" / "rule_authoring" / "checks.py").read_text(encoding="utf-8")
        names = set(re.findall(r'CheckResult\(\s*"([a-z_]+)"', source))
        self.assertTrue(names)
        self.assertEqual(names, set(typing.get_args(CheckName)))
