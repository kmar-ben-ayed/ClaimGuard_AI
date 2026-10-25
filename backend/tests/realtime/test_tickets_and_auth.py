"""Signing a WebSocket in: single-use tickets bound to an account session, the Origin check, and
sockets closing when their session ends (docs/REALTIME.md, "Authentication")."""

import hashlib

from starlette.websockets import WebSocketDisconnect

from tests import pg_support
from tests.realtime.support import Closed, RealtimeCase, receive

pg_support_required = pg_support.requires_postgres


@pg_support_required
class TicketTests(RealtimeCase):
    def test_a_ticket_signs_the_socket_in_as_its_account(self):
        _ws, welcome = self.connect("reviewer")
        self.assertEqual(welcome["role"], "reviewer")
        self.assertEqual(welcome["topics"], ["system"])
        _ws, welcome = self.connect("auditor")  # a ticket only opens a read-only socket: auditors get one
        self.assertEqual(welcome["role"], "auditor")

    def test_only_a_signed_in_account_gets_a_ticket(self):
        response = self.client.post("/api/v1/auth/ws-ticket")
        self.assertEqual(response.status_code, 401)
        bad = self.client.post("/api/v1/auth/ws-ticket", headers={"Authorization": "Bearer not-a-session-token-at-all"})
        self.assertEqual(bad.status_code, 401)

    def test_a_ticket_works_once(self):
        ticket = self.ticket("reviewer")
        first = self.open_socket()
        first.send_json({"op": "auth", "ticket": ticket})
        self.assertEqual(receive(first)["op"], "welcome")
        second = self.open_socket()
        second.send_json({"op": "auth", "ticket": ticket})
        with self.assertRaises(Closed) as closed:
            receive(second)
        self.assertEqual(closed.exception.code, 4401)

    def test_an_expired_ticket_is_refused(self):
        ticket = self.ticket("reviewer")
        with pg_support.psycopg.connect(self.database_url, autocommit=True) as connection:
            connection.execute("UPDATE app.ws_tickets SET expires_at = now() - interval '1 second'")
        ws = self.open_socket()
        ws.send_json({"op": "auth", "ticket": ticket})
        with self.assertRaises(Closed) as closed:
            receive(ws)
        self.assertEqual(closed.exception.code, 4401)

    def test_only_the_tickets_hash_is_stored(self):
        ticket = self.ticket("reviewer")
        with pg_support.psycopg.connect(self.database_url) as connection:
            stored = connection.execute("SELECT ticket_hash, session_hash FROM app.ws_tickets").fetchall()
        self.assertEqual(stored[0][0], hashlib.sha256(ticket.encode()).hexdigest())
        self.assertNotIn(ticket, str(stored))

    def test_a_ticket_in_the_url_or_a_cookie_alone_does_not_sign_in(self):
        ticket = self.ticket("reviewer")
        ws = self.open_socket(path=f"/api/v1/ws?ticket={ticket}")
        ws.send_json({"op": "auth"})  # the URL's ticket is never read
        with self.assertRaises(Closed) as closed:
            receive(ws)
        self.assertEqual(closed.exception.code, 4401)
        # The cookie of a signed-in browser is not enough either: the first message must be a ticket.
        browser = self.client
        browser.post("/api/v1/auth/login", json={"email": "reviewer@rt.example", "password": "a long enough password for tests"})
        ws = self.open_socket(browser)
        ws.send_json({"op": "ping"})
        with self.assertRaises(Closed) as closed:
            receive(ws)
        self.assertEqual(closed.exception.code, 4401)
        browser.cookies.clear()
        # The ticket from the URL was never used up.
        ws = self.open_socket()
        ws.send_json({"op": "auth", "ticket": ticket})
        self.assertEqual(receive(ws)["op"], "welcome")

    def test_another_sites_page_cannot_open_a_socket(self):
        with self.assertRaises(WebSocketDisconnect) as refused:
            self.open_socket(origin="https://evil.example")
        self.assertEqual(refused.exception.code, 4403)
        ws = self.open_socket(origin=None)  # API clients send no Origin: they still need a ticket
        ws.send_json({"op": "auth", "ticket": self.ticket("reviewer")})
        self.assertEqual(receive(ws)["op"], "welcome")

    def test_signing_out_closes_the_socket_at_once(self):
        ws, _ = self.connect("reviewer")
        self.client.post("/api/v1/auth/logout", headers=self.bearer("reviewer"))
        with self.assertRaises(Closed) as closed:
            for _ in range(5):
                receive(ws, timeout=5)
        self.assertEqual(closed.exception.code, 4401)

    def test_a_role_change_closes_the_socket(self):
        ws, _ = self.connect("reviewer")
        response = self.client.patch(f"/api/v1/users/{self.users['reviewer']['user_id']}",
                                     json={"role": "auditor"}, headers=self.bearer("administrator"))
        self.assertEqual(response.status_code, 200, response.text)
        with self.assertRaises(Closed) as closed:
            for _ in range(5):
                receive(ws, timeout=5)
        self.assertEqual(closed.exception.code, 4401)  # a role change ends the account's sessions


    def test_deactivating_the_account_closes_the_socket(self):
        ws, _ = self.connect("auditor")
        response = self.client.patch(f"/api/v1/users/{self.users['auditor']['user_id']}",
                                     json={"active": False}, headers=self.bearer("administrator"))
        self.assertEqual(response.status_code, 200, response.text)
        with self.assertRaises(Closed) as closed:
            for _ in range(5):
                receive(ws, timeout=5)
        self.assertEqual(closed.exception.code, 4401)


@pg_support_required
class BreakGlassTests(RealtimeCase):
    break_glass = True

    def test_break_glass_tokens_get_no_ticket_or_stream(self):
        from tests.security.support import headers

        self.assertEqual(self.client.post("/api/v1/auth/ws-ticket", headers=headers("admin")).status_code, 403)
        self.assertEqual(self.client.get("/api/v1/events/stream", headers=headers("admin")).status_code, 403)
