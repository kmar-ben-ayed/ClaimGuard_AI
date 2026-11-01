"""Resuming after a reconnect, the SSE fallback, backpressure and the limits (docs/REALTIME.md)."""

import asyncio
import json
import os
import unittest
from unittest import mock

from starlette.websockets import WebSocketDisconnect

from api_app.realtime import server_options
from api_app.realtime.hub import Subscriber
from tests import pg_support
from tests.realtime.support import Closed, RealtimeCase, receive, receive_until


@pg_support.requires_postgres
class ReplayTests(RealtimeCase):
    def test_a_reconnecting_client_gets_exactly_what_it_missed(self):
        ws, _ = self.connect("reviewer")
        self.subscribe(ws, "queue")
        first = self.publish("queue", 1)
        self.event(ws, 1)
        ws.close()
        self.publish("queue", 2)
        self.publish("claim:CG-1", 99, claim_id="CG-1")  # not subscribed: not replayed
        self.publish("queue", 3)
        again, _ = self.connect("reviewer")
        self.subscribe(again, "queue")
        again.send_json({"op": "resume", "last_seq": first})
        replayed = [self.event(again, 2), self.event(again, 3)]
        self.assertEqual([m["data"]["n"] for m in replayed], [2, 3])
        self.publish("queue", 4)  # and live events follow
        self.assertEqual(self.event(again, 4)["data"], {"n": 4})

    def test_a_client_further_behind_than_the_kept_events_is_told_to_resync(self):
        first = self.publish("queue", 1)
        self.publish("queue", 2)
        self.publish("queue", 3)
        with pg_support.psycopg.connect(self.database_url, autocommit=True) as connection:
            connection.execute("DELETE FROM app.realtime_events WHERE seq <= %s", (first + 1,))
        ws, _ = self.connect("reviewer")
        self.subscribe(ws, "queue")
        ws.send_json({"op": "resume", "last_seq": first - 1})
        message, _ = receive_until(ws, lambda m: m.get("op") == "resync")
        self.assertEqual(message["reason"], "too_old")

    def test_retention_prunes_old_events(self):
        self.publish("queue", 1)
        hub = self.app.state.realtime
        with pg_support.psycopg.connect(self.database_url, autocommit=True) as connection:
            connection.execute("UPDATE app.realtime_events SET created_at = now() - interval '2 days'")
        self.assertGreaterEqual(hub.prune(), 1)

    def test_sse_streams_the_same_events_and_resumes_from_last_event_id(self):
        first = self.publish("queue", 1)
        self.publish("queue", 2)
        with mock.patch.dict(os.environ, {"CLAIMGUARD_REALTIME_SSE_MAX_SECONDS": "1"}):
            response = self.client.get("/api/v1/events/stream?topics=queue",
                                       headers={**self.bearer("auditor"), "Last-Event-ID": str(first)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"].split(";")[0], "text/event-stream")
        events = [json.loads(line[len("data: "):]) for line in response.text.splitlines() if line.startswith("data: ")]
        self.assertEqual([e["data"]["n"] for e in events if e.get("type") == "test.counter"], [2])
        self.assertIn(f"id: {first + 1}", response.text)

    def test_sse_also_signs_in_with_a_single_use_ticket(self):
        ticket = self.ticket("reviewer")
        self.publish("queue", 5)
        with mock.patch.dict(os.environ, {"CLAIMGUARD_REALTIME_SSE_MAX_SECONDS": "1"}):
            first = self.client.get(f"/api/v1/events/stream?topics=queue&ticket={ticket}")
            again = self.client.get(f"/api/v1/events/stream?topics=queue&ticket={ticket}")
            unknown = self.client.get("/api/v1/events/stream?topics=queue&ticket=" + "x" * 43)
        self.assertEqual(first.status_code, 200, first.text[:200])
        self.assertTrue(first.text.startswith("retry: 3000"))
        self.assertEqual((again.status_code, again.json()["code"]), (401, "invalid_ticket"))
        self.assertEqual(unknown.status_code, 401)

    def test_sse_refuses_topics_the_role_may_not_read(self):
        response = self.client.get("/api/v1/events/stream?topics=rules.drafts", headers=self.bearer("auditor"))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "forbidden")


@pg_support.requires_postgres
class PerAccountLimitTests(RealtimeCase):
    environment = {"CLAIMGUARD_REALTIME_MAX_PER_ACCOUNT": "2"}

    def test_the_oldest_socket_closes_when_an_account_opens_too_many(self):
        oldest, _ = self.connect("reviewer")
        self.connect("reviewer")
        self.connect("reviewer")
        with self.assertRaises(Closed) as closed:
            receive(oldest)
        self.assertEqual(closed.exception.code, 4429)


@pg_support.requires_postgres
class ProcessLimitTests(RealtimeCase):
    environment = {"CLAIMGUARD_REALTIME_MAX_SOCKETS": "1"}

    def test_a_full_process_refuses_new_sockets(self):
        self.connect("reviewer")
        ws = self.open_socket()
        ws.send_json({"op": "auth", "ticket": self.ticket("auditor")})
        with self.assertRaises(Closed) as closed:
            receive(ws)
        self.assertEqual(closed.exception.code, 1013)


@pg_support.requires_postgres
class MessageLimitTests(RealtimeCase):
    def test_a_message_too_large_closes_the_socket(self):
        ws, _ = self.connect("reviewer")
        ws.send_text(json.dumps({"op": "ping", "pad": "x" * 5000}))
        with self.assertRaises(Closed) as closed:
            receive_until(ws, lambda m: False)
        self.assertEqual(closed.exception.code, 1009)

    def test_too_many_messages_close_the_socket(self):
        ws, _ = self.connect("reviewer")
        for _ in range(30):
            ws.send_json({"op": "ping"})
        with self.assertRaises(Closed) as closed:
            receive_until(ws, lambda m: False)
        self.assertEqual(closed.exception.code, 1008)

    def test_topics_per_socket_are_capped_and_bad_messages_answered(self):
        ws, _ = self.connect("reviewer")
        ack = self.subscribe(ws, *[f"claim:CG-{n}" for n in range(60)])
        self.assertEqual(len(ack["topics"]), 49)  # 50 with "system"
        self.assertTrue(all(item["code"] == "too_many_topics" for item in ack["refused"]))
        ws.send_text("not json")
        self.assertEqual(receive(ws), {"op": "error", "code": "bad_message"})
        ws.send_json({"op": "dance"})
        self.assertEqual(receive(ws)["code"], "unknown_op")
        ws.send_json({"op": "resume", "last_seq": "1"})
        self.assertEqual(receive(ws)["code"], "bad_message")


class BackpressureTests(unittest.TestCase):
    def test_a_slow_readers_queue_is_replaced_by_one_resync(self):
        async def scenario():
            subscriber = Subscriber(user_id="u", role="reviewer", two_step=False, session_hash="0" * 64, kind="ws", queue_size=3)
            subscriber.delivered_seq = 7
            for seq in range(8, 14):
                subscriber.offer({"seq": seq, "type": "test.counter", "data": {}})
            return [subscriber.queue.get_nowait() for _ in range(subscriber.queue.qsize())]

        queued = asyncio.run(scenario())
        self.assertEqual(queued[0], {"op": "resync", "reason": "backpressure", "last_seq": 7})
        self.assertLessEqual(len(queued), 3)

    def test_sockets_get_their_own_concurrency_on_top_of_http(self):
        with mock.patch.dict(os.environ, {"CLAIMGUARD_REALTIME_MAX_SOCKETS": "50"}):
            options = server_options(100)
        self.assertEqual(options["limit_concurrency"], 150)
        self.assertEqual(options["ws_max_size"], 4096)
        self.assertNotIn("limit_concurrency", server_options())
