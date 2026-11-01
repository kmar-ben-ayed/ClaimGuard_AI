"""Shared helpers for the real-time tests (docs/REALTIME.md): an app on a throwaway database,
signed-in accounts, sockets that never hang a test, and a test-only event type."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import anyio
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api_app.accounts import UserStore
from api_app.main import create_app
from api_app.realtime.events import EVENT_TYPES, EventData, EventType, Id, publish_now, register
from db.connection import acting_as
from db.sql import Sql

from tests import pg_support

PASSWORD = "a long enough password for tests"
ORIGIN = "http://localhost:8443"
ACCOUNTS = {
    "administrator": ("admin@rt.example", "Admin Live"),
    "reviewer": ("reviewer@rt.example", "Reviewer Live"),
    "reviewer2": ("reviewer2@rt.example", "Second Reviewer"),
    "auditor": ("auditor@rt.example", "Auditor Live"),
}


class Counter(EventData):
    n: int
    item: Id | None = None


# A test-only event, on every topic family a client can subscribe to.
if "test.counter" not in EVENT_TYPES:
    register(EventType("test.counter", Counter, ("system", "queue", "claim", "jobs", "audit", "rules.drafts")))


class Closed(Exception):
    def __init__(self, code: int, reason: str = ""):
        super().__init__(f"closed {code} {reason}")
        self.code = code
        self.reason = reason


def receive(ws, timeout: float = 5.0) -> dict:
    """The next message, or Closed(code); fails the test instead of hanging after `timeout`."""
    async def get():
        with anyio.fail_after(timeout):
            return await ws._send_rx.receive()

    try:
        message = ws.portal.call(get)
    except TimeoutError:
        raise AssertionError(f"no message within {timeout} s") from None
    if message["type"] == "websocket.close":
        raise Closed(message.get("code", 1000), message.get("reason") or "")
    return json.loads(message["text"])


def receive_until(ws, predicate, timeout: float = 8.0) -> tuple[dict, list[dict]]:
    """Read until a message matches; returns it and everything read before it."""
    seen = []
    for _ in range(200):
        message = receive(ws, timeout)
        if predicate(message):
            return message, seen
        seen.append(message)
    raise AssertionError("predicate never matched")


def nothing_within(ws, seconds: float = 0.6) -> bool:
    try:
        receive(ws, seconds)
    except AssertionError:
        return True
    return False


class RealtimeCase(unittest.TestCase):
    """An app with real accounts (sessions, not break-glass tokens) on its own database."""

    environment: dict[str, str] = {}
    break_glass = False

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP": "false", **self.environment})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.audit_log_path = Path(self.temp_dir.name) / "audit.jsonl"
        self.app, self.client = self.start_app()
        self.database_url = pg_support.app_database_url(self.audit_log_path)
        # publish() opens a pool on this (superuser) URL: close it when the test ends, or every
        # test leaves connections open and the server runs out of them.
        from db.connection import database

        self.addCleanup(lambda: database(self.database_url).close())
        self.users = {}
        store = UserStore(pg_support.app_login_url(self.database_url))
        with acting_as("system", "test"):
            for key, (email, name) in ACCOUNTS.items():
                role = "reviewer" if key == "reviewer2" else key
                self.users[key] = store.create_user(email, name, role, PASSWORD)
        self.tokens = {}

    def start_app(self, folder: Path | None = None):
        from tests.security.support import TOKENS

        app = create_app(audit_log_path=folder or self.audit_log_path, load_models_from_environment=False,
                         compatibility_mode=False,
                         auth_tokens={token: principal for token, principal in TOKENS.values()} if self.break_glass else {})
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return app, client

    # ----------------------------------------------------------------- accounts

    def token(self, who: str) -> str:
        if who not in self.tokens:
            response = self.client.post("/api/v1/auth/login", json={"email": ACCOUNTS[who][0], "password": PASSWORD})
            self.assertEqual(response.status_code, 200, response.text)
            self.client.cookies.clear()  # each account is used by its Bearer token
            self.tokens[who] = response.json()["token"]
        return self.tokens[who]

    def bearer(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token(who)}"}

    def ticket(self, who: str, client: TestClient | None = None) -> str:
        response = (client or self.client).post("/api/v1/auth/ws-ticket", headers=self.bearer(who))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["ticket"]

    # ----------------------------------------------------------------- sockets

    def open_socket(self, client: TestClient | None = None, path: str = "/api/v1/ws", origin: str | None = ORIGIN):
        ws = (client or self.client).websocket_connect(path, headers={"origin": origin} if origin else {})
        session = ws.__enter__()
        self.addCleanup(self._leave, ws)
        return session

    @staticmethod
    def _leave(ws) -> None:
        try:
            ws.__exit__(None, None, None)
        except (WebSocketDisconnect, Exception):
            pass

    def connect(self, who: str, client: TestClient | None = None) -> tuple[object, dict]:
        """A signed-in socket and its welcome message."""
        ws = self.open_socket(client)
        ws.send_json({"op": "auth", "ticket": self.ticket(who, client)})
        welcome = receive(ws)
        self.assertEqual(welcome["op"], "welcome", welcome)
        return ws, welcome

    def subscribe(self, ws, *topics: str) -> dict:
        ws.send_json({"op": "subscribe", "topics": list(topics), "id": "s"})
        return receive_until(ws, lambda m: m.get("op") == "ack")[0]

    # ----------------------------------------------------------------- events

    def publish(self, topic: str, n: int, audience: str | None = None, **ids) -> int:
        sql = Sql(self.database_url)
        try:
            return publish_now(sql, "test.counter", topic, {"n": n}, audience=audience, **ids)
        finally:
            sql.close()

    def event(self, ws, n: int, timeout: float = 8.0) -> dict:
        return receive_until(ws, lambda m: m.get("type") == "test.counter" and m["data"]["n"] == n, timeout)[0]
