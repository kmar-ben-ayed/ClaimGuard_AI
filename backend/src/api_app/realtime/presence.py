"""Who has a claim open: presence and soft locks (docs/REALTIME.md, "Presence").

A reviewer's Claim Review page announces itself (PUT /api/v1/claims/{id}/presence) when it opens a
claim and every PRESENCE_REFRESH_SECONDS while the reviewer is active, and leaves (DELETE) when it
closes. Other people on the claim then read "<name> is reviewing this claim".

ADVISORY ONLY. Presence never blocks anything: the workflow's own checks (409 invalid_transition,
the workflow lock) decide what may happen, exactly as before. Two reviewers may still act on one
claim, and the second meets the same 409 they always would.

A row expires when its page stops refreshing it for CLAIMGUARD_PRESENCE_TTL_SECONDS (the tab
closed, the reviewer went idle, the network dropped), and at once when its session's last live
socket in this process disconnects. The presence.changed event says only that a claim's viewers
changed and how many there are: the page fetches names over REST.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from db.connection import acting_as

from .events import ID_PATTERN, EventData, EventType, publish, register

log = logging.getLogger("claimguard.realtime")

PRESENCE_REFRESH_SECONDS = 20


def ttl_seconds() -> int:
    return int(os.getenv("CLAIMGUARD_PRESENCE_TTL_SECONDS", "") or 60)


class PresenceChanged(EventData):
    viewers: int


register(EventType("presence.changed", PresenceChanged, ("claim",)))


class PresenceService:
    def __init__(self, sql):
        self.sql = sql

    @staticmethod
    def valid_claim_id(claim_id: str) -> bool:
        return isinstance(claim_id, str) and re.fullmatch(ID_PATTERN, claim_id) is not None

    def _count(self, db, claim_id: str) -> int:
        return int(db.one("SELECT count(*) FROM claim_presence WHERE claim_id = ? "
                          "AND last_seen > now() - make_interval(secs => ?)", (claim_id, ttl_seconds()))[0])

    def _changed(self, db, claim_id: str) -> None:
        publish(db, "presence.changed", f"claim:{claim_id}", {"viewers": self._count(db, claim_id)}, claim_id=claim_id)

    def announce(self, claim_id: str, user: dict[str, Any], session_hash: str) -> None:
        """This session has the claim open (or still has). An event only when it just arrived."""
        with self.sql.transaction() as db:
            db.execute("DELETE FROM claim_presence WHERE claim_id = ? AND last_seen <= now() - make_interval(secs => ?)",
                       (claim_id, ttl_seconds()))
            db.execute("UPDATE claim_presence SET last_seen = now(), display_name = ? WHERE claim_id = ? AND session_hash = ?",
                       (user["display_name"], claim_id, session_hash))
            if db.rowcount:
                return
            db.execute("INSERT INTO claim_presence (claim_id, session_hash, user_id, display_name, role) VALUES (?, ?, ?, ?, ?)",
                       (claim_id, session_hash, user["user_id"], user["display_name"], user["role"]))
            self._changed(db, claim_id)

    def leave(self, claim_id: str, session_hash: str) -> None:
        with self.sql.transaction() as db:
            db.execute("DELETE FROM claim_presence WHERE claim_id = ? AND session_hash = ?", (claim_id, session_hash))
            if db.rowcount:
                self._changed(db, claim_id)

    def viewers(self, claim_id: str, session_hash: str | None) -> list[dict[str, Any]]:
        """Who has the claim open now, longest first; `you` marks the caller's own session."""
        rows = self.sql.query(
            "SELECT display_name, role, started_at, session_hash FROM claim_presence WHERE claim_id = ? "
            "AND last_seen > now() - make_interval(secs => ?) ORDER BY started_at",
            (claim_id, ttl_seconds()))
        return [{"display_name": row[0], "role": row[1], "since": _iso(row[2]), "you": row[3] == session_hash}
                for row in rows]

    def clear_session(self, session_hash: str) -> None:
        """The session's last live socket here disconnected: it has nothing open any more."""
        with acting_as("system", "realtime-presence"):
            with self.sql.transaction() as db:
                rows = db.execute("DELETE FROM claim_presence WHERE session_hash = ? RETURNING claim_id", (session_hash,))
                for claim_id in sorted({row[0] for row in rows}):
                    self._changed(db, claim_id)

    def sweep(self) -> int:
        """Remove rows past their time and tell those claims' pages. Returns how many went."""
        with acting_as("system", "realtime-presence"):
            with self.sql.transaction() as db:
                rows = db.execute("DELETE FROM claim_presence WHERE last_seen <= now() - make_interval(secs => ?) "
                                  "RETURNING claim_id", (ttl_seconds(),))
                for claim_id in sorted({row[0] for row in rows}):
                    self._changed(db, claim_id)
                return len(rows)


def _iso(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)
