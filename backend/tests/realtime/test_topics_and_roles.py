"""Who may subscribe to what, and who receives which event (docs/REALTIME.md, "Topics")."""

import os
from unittest import mock

from tests import pg_support
from tests.realtime.support import RealtimeCase, nothing_within, receive_until

TOPICS = ["system", "queue", "claim:CG-1", "jobs", "audit", "rules.drafts"]
EXPECTED = {  # mirrors the REST read rules
    "auditor": {"system", "queue", "claim:CG-1", "audit"},
    "reviewer": {"system", "queue", "claim:CG-1", "jobs", "audit"},
    "administrator": set(TOPICS),
}


@pg_support.requires_postgres
class TopicRoleTests(RealtimeCase):
    def test_each_role_gets_exactly_its_topics(self):
        for role, allowed in EXPECTED.items():
            with self.subTest(role):
                ws, _ = self.connect(role)
                ack = self.subscribe(ws, *TOPICS)
                self.assertEqual(set(ack["topics"]), allowed)
                self.assertEqual({item["topic"] for item in ack["refused"]}, set(TOPICS) - allowed)
                self.assertTrue(all(item["code"] == "forbidden" for item in ack["refused"]))

    def test_unknown_and_internal_topics_are_refused(self):
        ws, _ = self.connect("administrator")
        ack = self.subscribe(ws, "_internal", "nonsense", "claim:has space", "claim", "queue:1", "claim:a@b.org")
        codes = {item["topic"]: item["code"] for item in ack["refused"]}
        self.assertEqual(codes.pop("_internal"), "forbidden")
        self.assertEqual(set(codes.values()), {"unknown_topic"})
        self.assertEqual(ack["topics"], [])

    def test_administrator_topics_follow_the_two_step_rule(self):
        with mock.patch.dict(os.environ, {"CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP": "true"}):
            ws, _ = self.connect("administrator")
            ack = self.subscribe(ws, "rules.drafts", "queue")
        self.assertEqual(ack["topics"], ["queue"])
        self.assertEqual(ack["refused"], [{"topic": "rules.drafts", "code": "two_step_required"}])

    def test_events_reach_only_subscribers_of_their_topic(self):
        queue_watcher, _ = self.connect("auditor")
        self.subscribe(queue_watcher, "queue")
        claim_watcher, _ = self.connect("reviewer")
        self.subscribe(claim_watcher, "claim:CG-7")
        self.publish("claim:CG-8", 1, claim_id="CG-8")
        self.publish("claim:CG-7", 2, claim_id="CG-7")
        self.publish("queue", 3)
        event = self.event(claim_watcher, 2)
        self.assertEqual(event["claim_id"], "CG-7")
        self.assertEqual(set(event), {"seq", "type", "ts", "claim_id", "data"})
        self.assertEqual(self.event(queue_watcher, 3)["data"], {"n": 3})
        self.assertTrue(nothing_within(claim_watcher))  # never the other claim's, never the queue's

    def test_job_events_reach_only_their_owner(self):
        mine, _ = self.connect("reviewer")
        other, _ = self.connect("reviewer2")
        self.subscribe(mine, "jobs")
        self.subscribe(other, "jobs")
        self.publish("jobs", 5, audience=self.users["reviewer"]["user_id"], job_id="job-1")
        self.assertEqual(self.event(mine, 5)["job_id"], "job-1")
        self.assertTrue(nothing_within(other))

    def test_internal_signals_are_never_forwarded(self):
        ws, _ = self.connect("administrator")
        self.subscribe(ws, "queue")
        self.app.state.realtime.announce_session_ended(user_id="0" * 32)  # someone else's session
        self.publish("queue", 9)
        message, before = receive_until(ws, lambda m: m.get("type") == "test.counter")
        self.assertEqual(message["data"], {"n": 9})
        self.assertFalse(any(m.get("type") == "session.ended" for m in before))
