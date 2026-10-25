"""Single-use tickets that sign a WebSocket in (docs/REALTIME.md).

A browser cannot put the Authorization header on a WebSocket, and the session cookie must not
be enough on its own (another site's page could open a socket with it). So the signed-in app
first asks POST /api/v1/auth/ws-ticket and sends the ticket as the socket's first message:
random, 32 bytes, valid TICKET_SECONDS, usable once, bound to the account and the session it
came from. Only its SHA-256 is stored. The WebSocket takes it only in a message, never from its
URL; the SSE stream takes it in its query string, because an EventSource cannot send headers.
URLs are not logged (uvicorn's access log is off; the app logs route groups only).
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from db.connection import acting_as

TICKET_SECONDS = 30


def _hash(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()


def issue(sql, user_id: str, session_hash: str) -> tuple[str, str]:
    """(ticket, expires_at). The ticket itself is returned once and never stored."""
    ticket = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(seconds=TICKET_SECONDS)
    with acting_as("system", "ws-ticket"):
        with sql.transaction() as db:
            db.execute("INSERT INTO ws_tickets (ticket_hash, user_id, session_hash, expires_at) VALUES (?, ?, ?, ?)",
                       (_hash(ticket), user_id, session_hash, expires.isoformat()))
    return ticket, expires.isoformat()


def redeem(sql, ticket: object) -> tuple[str, str] | None:
    """(user_id, session_hash) for a live, unused ticket, which is used up by this call."""
    if not isinstance(ticket, str) or not 20 <= len(ticket) <= 100:
        return None
    with acting_as("system", "ws-ticket"):
        with sql.transaction() as db:
            row = db.one("DELETE FROM ws_tickets WHERE ticket_hash = ? AND expires_at > ? RETURNING user_id, session_hash",
                         (_hash(ticket), datetime.now(timezone.utc).isoformat()))
    return (row[0], row[1]) if row is not None else None


def prune(sql) -> int:
    with acting_as("system", "ws-ticket"):
        with sql.transaction() as db:
            db.execute("DELETE FROM ws_tickets WHERE expires_at <= ?", (datetime.now(timezone.utc).isoformat(),))
            return db.rowcount
