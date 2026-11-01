"""The hub on its own: the system topic's heartbeat, strictly increasing seq under concurrent
publishers, and starting and stopping while PostgreSQL is unreachable (docs/REALTIME.md)."""

import asyncio
import threading
import unittest

from api_app.realtime.hub import RealtimeHub
from tests import pg_support
from tests.realtime.support import RealtimeCase, receive_until


@pg_support.requires_postgres
class HeartbeatTests(RealtimeCase):
    environment = {"CLAIMGUARD_REALTIME_HEARTBEAT_SECONDS": "0.3"}

    def test_every_socket_gets_a_heartbeat_on_the_system_topic(self):
        ws, _ = self.connect("auditor")
        beat, _ = receive_until(ws, lambda m: m.get("type") == "system.heartbeat")
        self.assertEqual(beat["data"], {"live": True})
        self.assertIsNone(beat["seq"])  # never stored


@pg_support.requires_postgres
class SequenceTests(RealtimeCase):
    def test_seq_strictly_increases_even_with_concurrent_publishers(self):
        ws, _ = self.connect("reviewer")
        self.subscribe(ws, "queue")
        numbers = iter(range(1, 41))
        lock = threading.Lock()

        def publisher():
            for _ in range(10):
                with lock:
                    n = next(numbers)
                self.publish("queue", n)

        workers = [threading.Thread(target=publisher) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        received = []
        while len(received) < 40:
            message, _ = receive_until(ws, lambda m: m.get("type") == "test.counter")
            received.append(message)
        seqs = [message["seq"] for message in received]
        self.assertEqual(seqs, sorted(set(seqs)))  # strictly increasing, no duplicates
        self.assertEqual(sorted(m["data"]["n"] for m in received), list(range(1, 41)))  # none lost


class OutageStartTests(unittest.TestCase):
    def test_the_hub_starts_and_stops_without_postgresql(self):
        class NoUsers:
            def user_for_session_hash(self, token_hash):
                raise AssertionError("not called")

        async def scenario():
            hub = RealtimeHub("postgresql://nobody:nothing@127.0.0.1:1/none", NoUsers())
            hub.heartbeat_seconds = 0.1
            await hub.start()  # no exception: the listener keeps retrying in the background
            await asyncio.sleep(0.3)
            live = hub.available
            await hub.stop()
            return live

        self.assertFalse(asyncio.run(scenario()))
