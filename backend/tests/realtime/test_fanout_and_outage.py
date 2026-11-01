"""Fan-out between API processes through PostgreSQL LISTEN/NOTIFY, and the outage behaviour
(docs/REALTIME.md, "Fan-out" and "Outage")."""

import subprocess
import sys
from pathlib import Path

import psycopg

from tests import pg_support
from tests.realtime.support import RealtimeCase, receive_until

SRC = Path(__file__).resolve().parents[2] / "src"


@pg_support.requires_postgres
class FanOutTests(RealtimeCase):
    def test_an_event_from_one_app_reaches_a_socket_on_another(self):
        _other_app, other_client = self.start_app(self.audit_log_path)  # same database, its own hub and loop
        ws, _ = self.connect("reviewer", other_client)
        self.subscribe(ws, "queue")
        self.publish("queue", 11)
        self.assertEqual(self.event(ws, 11)["data"], {"n": 11})

    def test_an_event_published_by_another_process_reaches_the_socket(self):
        ws, _ = self.connect("auditor")
        self.subscribe(ws, "audit")
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "from api_app.realtime.events import EventData, EventType, Id, register, publish_now;"
            "from db.sql import Sql;"
            "Counter = type('Counter', (EventData,), {'__annotations__': {'n': int}});"
            "register(EventType('test.counter', Counter, ('audit',)));"
            "print(publish_now(Sql(sys.argv[2]), 'test.counter', 'audit', {'n': 21}))"
        )
        result = subprocess.run([sys.executable, "-c", script, str(SRC), self.database_url],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertEqual(self.event(ws, 21)["seq"], int(result.stdout.strip()))


@pg_support.requires_postgres
class OutageTests(RealtimeCase):
    def test_sockets_hear_about_an_outage_and_miss_nothing_after_it(self):
        hub = self.app.state.realtime
        ws, welcome = self.connect("reviewer")
        self.assertTrue(welcome["live"])
        self.subscribe(ws, "queue")
        working_connect = hub.connect

        def refused(url):
            raise psycopg.OperationalError("connection refused (test)")

        hub.connect = refused
        with pg_support.psycopg.connect(self.database_url, autocommit=True) as connection:
            connection.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                               "WHERE application_name = 'claimguard-realtime' AND datname = current_database()")
        receive_until(ws, lambda m: m.get("type") == "system.database_unavailable")
        self.publish("queue", 31)  # written while this hub's listener is away
        hub.connect = working_connect
        message, before = receive_until(ws, lambda m: m.get("type") == "system.database_available", timeout=20)
        self.assertIsNone(message["seq"])
        caught_up = [m for m in before if m.get("type") == "test.counter"]
        self.assertEqual([m["data"]["n"] for m in caught_up], [31])
        self.publish("queue", 32)
        self.assertEqual(self.event(ws, 32)["data"], {"n": 32})

    def test_a_ticket_cannot_be_issued_while_the_database_is_down(self):
        from unittest import mock

        from db.connection import DatabaseUnavailable

        with mock.patch("api_app.realtime.tickets.issue", side_effect=DatabaseUnavailable("down")):
            response = self.client.post("/api/v1/auth/ws-ticket", headers=self.bearer("reviewer"))
        self.assertEqual(response.status_code, 503)
