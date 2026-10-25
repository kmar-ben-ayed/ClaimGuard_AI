"""Refused requests, counted and written to the audit log once per window (review E4).

401, 403 and 429 answers were not logged at all, so a burst of probing or of refused actions
left no trace to alert on. Logging each one would let anyone grow the audit log, so they are
counted per (route group, status, caller) and written as one `requests_refused` event per window.
Callers are named by a keyed hash (keys.hashing), never by token, address or request body.
"""

from __future__ import annotations

import threading
from collections import Counter
from datetime import timedelta
from typing import Any

REFUSED_STATUSES = {401, 403, 429}


def route_group(path: str) -> str:
    """/api/v1/claims/CG-1/workflow -> /api/v1/claims: enough to see what was probed, no ids."""
    return "/".join(path.split("/")[:4]) or "/"


class RefusalCounter:
    def __init__(self, window: timedelta = timedelta(minutes=5)):
        self.window = window.total_seconds()
        self._lock = threading.Lock()
        self._counts: Counter[tuple[str, int]] = Counter()
        self._callers: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def record(self, path: str, status: int, caller_hash: str) -> None:
        if status not in REFUSED_STATUSES:
            return
        with self._lock:
            self._counts[(route_group(path), status)] += 1
            if len(self._callers) < 10_000:
                self._callers.add(caller_hash)

    def take(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._counts:
                return None
            summary = {
                "window_seconds": int(self.window),
                "refused": [{"route_group": group, "status": status, "count": count}
                            for (group, status), count in sorted(self._counts.items())],
                "total": sum(self._counts.values()),
                "distinct_callers": len(self._callers),
            }
            self._counts.clear()
            self._callers.clear()
            return summary

    def start(self, write) -> None:
        def loop() -> None:
            while not self._stop.wait(self.window):
                summary = self.take()
                if summary:
                    try:
                        write(summary)
                    except Exception:  # the audit log is down: these counts are lost, not the app
                        pass

        self._thread = threading.Thread(target=loop, name="refused-requests", daemon=True)
        self._thread.start()

    def stop(self) -> dict[str, Any] | None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        return self.take()


class ModelCallCounter(RefusalCounter):
    """Calls to the AI model, by feature and model, written as one `ai_model_calls` event per
    window (review E6): a leaked key or a runaway loop shows up as a jump in this count. With
    CLAIMGUARD_AI_MAX_CALLS_PER_HOUR set, calls past that many in an hour (per process) are refused
    and the feature falls back to its engine-only answer, a hard cap on what a leak can spend."""

    def __init__(self, window: timedelta = timedelta(minutes=5)):
        super().__init__(window)
        self._models: Counter[tuple[str, str, str]] = Counter()
        self._hour: list[float] = []

    def allow(self, feature: str, model: str) -> bool:
        import os
        import time

        cap = int(os.getenv("CLAIMGUARD_AI_MAX_CALLS_PER_HOUR", "0") or 0)
        now = time.monotonic()
        with self._lock:
            self._hour = [t for t in self._hour if now - t < 3600]
            if cap and len(self._hour) >= cap:
                self._models[(feature, model, "capped")] += 1
                return False
            self._hour.append(now)
            return True

    def record(self, feature: str, model: str, outcome: str = "ok") -> None:  # type: ignore[override]
        with self._lock:
            self._models[(feature, str(model)[:80], outcome)] += 1

    def take(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._models:
                return None
            summary = {
                "window_seconds": int(self.window),
                "calls": [{"feature": feature, "model": model, "outcome": outcome, "count": count}
                          for (feature, model, outcome), count in sorted(self._models.items())],
                "total": sum(count for (_, _, outcome), count in self._models.items() if outcome != "capped"),
            }
            self._models.clear()
            return summary


model_calls = ModelCallCounter()  # one per process: the model clients live deep in the AI packages
