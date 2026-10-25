"""Request budgets per caller, shared by every API process (security plan P4.3).

Each budget is a fixed window counted in app.rate_limits (migration 0005): `limit` requests per
`window` seconds for one key. Keys name the caller by a keyed hash (keys.hashing), never by the
raw address or email. A request over budget gets 429 with Retry-After.

    write        every request that changes something, per signed-in caller
    upload       claim uploads and evidence documents, per caller
    explanation  AI explanations, per caller per day (each one may call a paid model)
    drafting     rule drafting steps, per administrator per day (each runs many model calls)
    login        failed sign-ins per client address (the sign-in throttle, LoginThrottle's role)

CLAIMGUARD_RATE_LIMIT_SCALE multiplies every limit (the test suite raises it; 0 turns budgets off).
"""

from __future__ import annotations

import os
import random
import time
from dataclasses import dataclass
from pathlib import Path

from db.connection import acting_as
from db.sql import Sql


@dataclass(frozen=True)
class Budget:
    limit: int
    window: int  # seconds


BUDGETS = {
    "write": Budget(600, 300),
    "upload": Budget(120, 3600),
    "explanation": Budget(1000, 86400),
    "drafting": Budget(200, 86400),
    "login": Budget(20, 600),
    # Live-update socket tickets: a reconnecting tab asks for one each time (backoff 1 s to 30 s).
    "realtime": Budget(120, 600),
}


def _scale() -> float:
    value = os.getenv("CLAIMGUARD_RATE_LIMIT_SCALE", "").strip()
    return float(value) if value else 1.0


class RateLimiter:
    def __init__(self, target: Path | str):
        self.sql = Sql(target)

    def _count(self, key: str, budget: Budget, *, add: int) -> tuple[int, int]:
        """(hits in the current window after adding, seconds until it ends)."""
        now = int(time.time())
        start = now - now % budget.window
        with acting_as("system", "rate-limit"):  # counting is the app's own work
            with self.sql.transaction() as db:
                if add:
                    row = db.one(
                        "INSERT INTO rate_limits (key, window_start, hits) VALUES (?, ?, ?) "
                        "ON CONFLICT (key, window_start) DO UPDATE SET hits = rate_limits.hits + excluded.hits "
                        "RETURNING hits", (key, start, add))
                else:
                    row = db.one("SELECT hits FROM rate_limits WHERE key = ? AND window_start = ?", (key, start))
                if add and random.random() < 0.01:  # forget windows that ended long ago
                    db.execute("DELETE FROM rate_limits WHERE window_start < ?", (now - 2 * 86400,))
        return (row[0] if row else 0), start + budget.window - now

    def allow(self, kind: str, caller: str) -> tuple[bool, int]:
        """Count one request; (still within budget, seconds until the window ends)."""
        budget = BUDGETS[kind]
        scale = _scale()
        if scale <= 0:
            return True, 0
        hits, retry = self._count(f"{kind}:{caller}", budget, add=1)
        return hits <= budget.limit * scale, retry


class DatabaseLoginThrottle:
    """Failed sign-ins per client address, counted in PostgreSQL (the same interface as the
    in-memory LoginThrottle it replaces in the app: a restart or a second process keeps the count)."""

    def __init__(self, limiter: RateLimiter, limit: int | None = None, window: int | None = None):
        self.limiter = limiter
        self.budget = Budget(limit or BUDGETS["login"].limit, window or BUDGETS["login"].window)

    @property
    def limit(self) -> int:
        return self.budget.limit

    @property
    def window(self) -> float:
        return float(self.budget.window)

    def _key(self, address: str) -> str:
        from keys.hashing import client_hash

        return "login:" + client_hash(address)

    def blocked(self, address: str) -> bool:
        hits, _ = self.limiter._count(self._key(address), self.budget, add=0)
        return hits >= self.budget.limit

    def record_failure(self, address: str) -> bool:
        """Count a failure. True when this one reaches the limit, so the block is audited once."""
        hits, _ = self.limiter._count(self._key(address), self.budget, add=1)
        return hits == self.budget.limit
