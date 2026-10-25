"""Live review (docs/REALTIME.md, "Queue and workflow", "Presence", "Audit tail"): an event per
workflow transition, presence that expires and never bypasses a 409, the audit tail showing exactly
what GET /audit/events shows, and what auditors may follow."""

import json
import time

from tests import pg_support
from tests.realtime.support import ACCOUNTS, RealtimeCase, receive_until
from tests.security.support import clean_claims

QUEUE_FIELDS = {"state", "previous", "review_priority", "failed", "unable", "replaced"}
INFO_REQUEST = {"physician_name": "Dr Example", "recipient_reference": "clinic-desk", "message": "Please send the note.",
                "reason": "Missing service note."}


class LiveCase(RealtimeCase):
    def upload(self, claims, who="reviewer"):
        text = "\n".join(json.dumps(claim) for claim in claims)
        response = self.client.post("/api/v1/ingest/jsonl", json={"text": text}, headers=self.bearer(who))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def events(self, type_prefix, topic=None):
        query = "SELECT seq, type, topic, claim_id, data FROM app.realtime_events WHERE type LIKE %s"
        parameters = [type_prefix + "%"]
        if topic is not None:
            query += " AND topic = %s"
            parameters.append(topic)
        with pg_support.psycopg.connect(self.database_url) as connection:
            return connection.execute(query + " ORDER BY seq", parameters).fetchall()

    def post(self, path, who="reviewer", body=None):
        return self.client.post(path, json=body, headers=self.bearer(who))

    def transitions(self, claim_id):
        return [(row[4].get("previous"), row[4]["state"]) for row in self.events("workflow.changed", "queue")
                if row[3] == claim_id]


@pg_support.requires_postgres
class QueueEventTests(LiveCase):
    def test_each_workflow_transition_publishes_its_new_state_on_the_queue_and_the_claim(self):
        first, second = clean_claims()[:2]
        self.upload([first, second])
        a, b = first["claim_id"], second["claim_id"]
        base = f"/api/v1/claims/{a}"
        self.assertEqual(self.post(f"{base}/information-requests", body=INFO_REQUEST).status_code, 201)
        self.assertEqual(self.post(f"{base}/physician-responses", body={"response": "Note attached."}).status_code, 201)
        self.assertEqual(self.post(f"{base}/workflow/decision", body={"decision": "reject", "reason": "Policy exclusion."}).status_code, 200)
        self.assertEqual(self.post(f"{base}/workflow/undo").status_code, 200)
        self.assertEqual(self.post(f"/api/v1/claims/{b}/workflow/decision", body={"decision": "approve", "reason": "Checked."}).status_code, 200)

        self.assertEqual(self.transitions(a), [
            ("pending_review", "waiting_for_information"),
            ("waiting_for_information", "information_received"),
            ("information_received", "rejected"),
            ("rejected", "information_received"),
        ])
        self.assertEqual(self.transitions(b), [("pending_review", "ready_to_submit")])
        queue_rows = self.events("workflow.changed", "queue")
        claim_rows = self.events("workflow.changed", f"claim:{a}")
        self.assertEqual([row[4] for row in claim_rows], [row[4] for row in queue_rows if row[3] == a])
        for row in queue_rows:
            self.assertLessEqual(set(row[4]), QUEUE_FIELDS)
            self.assertEqual(row[4]["review_priority"], row[4]["failed"] * 100 + row[4]["unable"])
        stored = json.dumps([row[4] for row in queue_rows])
        for secret in ("Policy exclusion", "Note attached", "Dr Example", "clinic-desk", ACCOUNTS["reviewer"][0]):
            self.assertNotIn(secret, stored)

    def test_a_refused_transition_publishes_nothing(self):
        claim = clean_claims()[0]
        self.upload([claim])
        path = f"/api/v1/claims/{claim['claim_id']}/workflow/decision"
        self.assertEqual(self.post(path, body={"decision": "reject", "reason": "First."}).status_code, 200)
        again = self.post(path, body={"decision": "reject", "reason": "Again."})
        self.assertEqual((again.status_code, again.json()["code"]), (409, "invalid_transition"))
        self.assertEqual(self.transitions(claim["claim_id"]), [("pending_review", "rejected")])

    def test_an_upload_announces_each_claim_with_its_review_priority(self):
        claims = clean_claims()[:3]
        result = self.upload(claims)
        rows = self.events("claim.ingested", "queue")
        self.assertEqual(sorted(row[3] for row in rows), sorted(claim["claim_id"] for claim in claims))
        for row in rows:
            results = result["evaluations"][row[3]]
            failed = sum(1 for r in results if r["status"] == "FAIL")
            unable = sum(1 for r in results if r["status"] == "UNABLE_TO_ASSESS")
            self.assertEqual(row[4], {"state": "pending_review", "replaced": False, "failed": failed, "unable": unable,
                                      "review_priority": failed * 100 + unable})
        self.assertEqual(len(self.events("claim.ingested", f"claim:{claims[0]['claim_id']}")), 1)

    def test_the_queue_topic_delivers_transitions_live_to_every_role(self):
        claim = clean_claims()[0]
        self.upload([claim])
        sockets = {}
        for who in ("auditor", "reviewer2"):
            ws, _ = self.connect(who)
            ack = self.subscribe(ws, "queue", f"claim:{claim['claim_id']}")
            self.assertEqual(ack["refused"], [])
            sockets[who] = ws
        self.post(f"/api/v1/claims/{claim['claim_id']}/workflow/decision", body={"decision": "reject", "reason": "No cover."})
        for ws in sockets.values():
            message, _ = receive_until(ws, lambda m: m.get("type") == "workflow.changed")
            self.assertEqual((message["claim_id"], message["data"]["state"]), (claim["claim_id"], "rejected"))


@pg_support.requires_postgres
class PresenceTests(LiveCase):
    def presence(self, claim_id, who):
        return self.client.get(f"/api/v1/claims/{claim_id}/presence", headers=self.bearer(who))

    def test_others_see_who_is_reviewing_and_the_event_carries_a_count_only(self):
        claim_id = clean_claims()[0]["claim_id"]
        announced = self.client.put(f"/api/v1/claims/{claim_id}/presence", headers=self.bearer("reviewer"))
        self.assertEqual(announced.status_code, 200, announced.text)
        self.assertEqual(announced.json()["viewers"][0]["you"], True)
        seen = self.presence(claim_id, "reviewer2").json()["viewers"]
        self.assertEqual([(v["display_name"], v["role"], v["you"]) for v in seen], [("Reviewer Live", "reviewer", False)])
        self.assertEqual(self.presence(claim_id, "auditor").status_code, 200)
        rows = self.events("presence.changed")
        self.assertEqual([(row[2], row[3], row[4]) for row in rows], [(f"claim:{claim_id}", claim_id, {"viewers": 1})])
        # Refreshing is not news: no second event.
        self.client.put(f"/api/v1/claims/{claim_id}/presence", headers=self.bearer("reviewer"))
        self.assertEqual(len(self.events("presence.changed")), 1)

    def test_auditors_read_presence_but_never_announce_it(self):
        claim_id = clean_claims()[0]["claim_id"]
        refused = self.client.put(f"/api/v1/claims/{claim_id}/presence", headers=self.bearer("auditor"))
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(self.presence(claim_id, "auditor").json()["viewers"], [])

    def test_presence_expires_on_leaving_on_inactivity_and_on_disconnect(self):
        claim_id = clean_claims()[0]["claim_id"]
        put = lambda who: self.client.put(f"/api/v1/claims/{claim_id}/presence", headers=self.bearer(who))
        # Leaving.
        put("reviewer")
        self.assertEqual(self.client.delete(f"/api/v1/claims/{claim_id}/presence", headers=self.bearer("reviewer")).status_code, 204)
        self.assertEqual(self.presence(claim_id, "reviewer2").json()["viewers"], [])
        # Inactivity: the page stopped refreshing.
        put("reviewer")
        with pg_support.psycopg.connect(self.database_url, autocommit=True) as connection:
            connection.execute("UPDATE app.claim_presence SET last_seen = now() - interval '5 minutes'")
        self.assertEqual(self.presence(claim_id, "reviewer2").json()["viewers"], [])  # expired rows are not shown
        self.assertEqual(self.app.state.presence.sweep(), 1)
        self.assertEqual(self.events("presence.changed")[-1][4], {"viewers": 0})
        # Disconnect: the session's last socket closes.
        ws, _ = self.connect("reviewer")
        put("reviewer")
        self.assertEqual(len(self.presence(claim_id, "reviewer2").json()["viewers"]), 1)
        ws.close()
        deadline = time.monotonic() + 8
        while self.presence(claim_id, "reviewer2").json()["viewers"] and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(self.presence(claim_id, "reviewer2").json()["viewers"], [])

    def test_presence_is_advisory_and_never_bypasses_the_workflow_checks(self):
        claim = clean_claims()[0]
        self.upload([claim])
        claim_id = claim["claim_id"]
        decide = lambda who, reason: self.post(f"/api/v1/claims/{claim_id}/workflow/decision", who,
                                               {"decision": "reject", "reason": reason})
        # Someone else having the claim open blocks nothing...
        self.client.put(f"/api/v1/claims/{claim_id}/presence", headers=self.bearer("reviewer2"))
        self.assertEqual(decide("reviewer", "Not covered.").status_code, 200)
        # ...and having it open yourself allows nothing extra: the second decision is still refused.
        self.client.put(f"/api/v1/claims/{claim_id}/presence", headers=self.bearer("reviewer"))
        refused = decide("reviewer2", "Also not covered.")
        self.assertEqual((refused.status_code, refused.json()["code"]), (409, "invalid_transition"))


@pg_support.requires_postgres
class AuditTailTests(LiveCase):
    def tail(self, type_prefix="audit."):
        self.app.state.audit_tail.flush()
        return self.events(type_prefix, "audit")

    def test_the_tail_announces_each_event_as_rest_projects_it(self):
        self.token("auditor")  # signing in is audited too: done first, so the checks below see a still log
        claim = clean_claims()[0]
        self.upload([claim])
        self.post(f"/api/v1/claims/{claim['claim_id']}/workflow/decision", body={"decision": "reject", "reason": "Out of policy."})
        appended = [row for row in self.tail("audit.appended")]
        self.assertTrue(appended)
        listing = self.client.get("/api/v1/audit/events?limit=500", headers=self.bearer("auditor")).json()["events"]
        by_index = {event["index"]: event for event in listing}
        for _seq, _type, _topic, claim_id, data in appended:
            self.assertEqual(set(data), {"index", "event_type", "entry_hash"})
            rest = by_index[data["index"]]
            self.assertEqual((data["event_type"], data["entry_hash"], claim_id),
                             (rest["event_type"], rest["entry_hash"], rest["claim_id"]))
        # What the page fetches for an event is exactly that event in the REST listing.
        last = appended[-1][4]["index"]
        fetched = self.client.get(f"/api/v1/audit/events?after={last - 1}", headers=self.bearer("auditor")).json()["events"]
        self.assertEqual(fetched, [by_index[last]])
        self.assertNotIn("prev_hash", fetched[0])
        everything_after = self.client.get(f"/api/v1/audit/events?after={last - 3}", headers=self.bearer("auditor")).json()["events"]
        self.assertEqual(everything_after, listing[:3])
        rows = json.dumps([row[4] for row in self.tail()])
        self.assertNotIn(ACCOUNTS["reviewer"][0], rows)
        self.assertNotIn("Out of policy", rows)

    def test_a_large_write_is_announced_as_one_batch(self):
        self.upload(clean_claims()[:3])  # every rule's result for three claims: one audit write
        batches = self.tail("audit.batch_appended")
        self.assertTrue(batches)
        data = batches[-1][4]
        self.assertEqual(data["count"], data["last_index"] - data["first_index"] + 1)

    def test_verification_results_and_integrity_failures_are_published(self):
        answer = self.client.get("/api/v1/audit/verify", headers=self.bearer("auditor")).json()
        verified = self.tail("audit.verified")
        self.assertEqual(verified[-1][4]["status"], answer["status"])
        if answer["status"] == "verified":  # only ever with the trusted checkpoint, as the REST answer
            self.assertTrue(self.app.state.audit_service.logger.checkpoint.enabled)
        self.app.state.audit_service.logger.mark_untrusted("test: the chain was found altered")
        self.assertEqual(self.tail("audit.verified")[-1][4], {"status": "invalid"})

    def test_auditors_follow_the_audit_tail_and_the_queue_live(self):
        ws, _ = self.connect("auditor")
        ack = self.subscribe(ws, "audit", "queue")
        self.assertEqual((sorted(ack["topics"]), ack["refused"]), (["audit", "queue"], []))
        claim = clean_claims()[0]
        self.upload([claim])
        self.post(f"/api/v1/claims/{claim['claim_id']}/workflow/decision", body={"decision": "reject", "reason": "No cover."})
        message, _ = receive_until(ws, lambda m: m.get("type") == "audit.appended" and m["data"]["event_type"] == "claim_rejection")
        self.assertEqual(message["claim_id"], claim["claim_id"])
        refused = self.subscribe(ws, "rules.drafts")
        self.assertEqual(refused["refused"][0]["code"], "forbidden")
