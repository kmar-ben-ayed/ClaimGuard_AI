"""One hub per API process: the open sockets, what each subscribed to, and the PostgreSQL listener.

Fan-out across processes needs no broker. An event is a row in app.realtime_events, committed with
the change it describes, followed by pg_notify (events.publish). Each hub keeps one connection of
its own LISTENing on a thread (the same code on every platform), reads the rows after the last
seq it delivered, and hands each to the sockets whose topics and role match. Missed a wake-up?
The thread also reads every few seconds. Reconnecting clients send the last seq they saw and get
the rows after it (replay), or "resync" when those rows were already pruned.

Outage: when the listener loses PostgreSQL, every socket gets system.database_unavailable (the
app shows "live updates paused"); the listener retries with backoff, catches up from its last
seq, and sends system.database_available. Writes fail during an outage anyway, so no event is
lost: an event commits only with its change.

Limits (docs/REALTIME.md): sockets per process and per account, a bounded queue per socket (a
slow reader's queue is dropped and replaced by one "resync"), and replay size.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import random
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

import psycopg

from db.connection import DatabaseUnavailable, acting_as
from db.sql import Sql

from . import tickets
from .events import NOTIFY_CHANNEL, build, envelope, publish_now, topic_family

log = logging.getLogger("claimguard.realtime")

READ_BATCH = 500
REPLAY_LIMIT = 1000
LISTENER_NAME = "claimguard-realtime"  # shown in pg_stat_activity


def _setting(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except ValueError:
        return default


class HubFull(RuntimeError):
    pass


class Subscriber:
    """One open WebSocket or SSE stream, as the hub sees it."""

    _ids = itertools.count(1)
    CLOSE = object()  # put on the queue to make the sender close the socket

    def __init__(self, *, user_id: str, role: str, two_step: bool, session_hash: str, kind: str, queue_size: int):
        self.id = next(self._ids)
        self.user_id = user_id
        self.role = role
        self.two_step = two_step
        self.session_hash = session_hash
        self.kind = kind  # "ws" or "sse"
        self.topics: set[str] = {"system"}
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=queue_size)
        self.delivered_seq = 0
        self.opened = time.monotonic()
        self.closing: tuple[int, str] | None = None
        self.recheck = asyncio.Event()
        self._held: list[dict[str, Any]] | None = None  # live events held back while a replay runs

    def wants(self, topic: str, audience: str | None) -> bool:
        return topic in self.topics and (audience is None or audience == self.user_id)

    def offer(self, message: dict[str, Any]) -> None:
        if self._held is not None:
            self._held.append(message)
        else:
            self.put(message)

    def put(self, message: Any) -> None:
        """Queue a message; a full queue is dropped and replaced by one resync (backpressure)."""
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait({"op": "resync", "reason": "backpressure", "last_seq": self.delivered_seq})
            if message is Subscriber.CLOSE:
                self.queue.put_nowait(message)

    def close(self, code: int, reason: str) -> None:
        if self.closing is None:
            self.closing = (code, reason)
            self.put(Subscriber.CLOSE)


class RealtimeHub:
    def __init__(self, url: str, user_store, *, connect: Callable[..., psycopg.Connection] | None = None):
        self.sql = Sql(url)
        self.url = self.sql.url
        self.user_store = user_store
        self.max_sockets = _setting("CLAIMGUARD_REALTIME_MAX_SOCKETS", 200)
        self.max_per_account = _setting("CLAIMGUARD_REALTIME_MAX_PER_ACCOUNT", 5)
        self.queue_size = _setting("CLAIMGUARD_REALTIME_QUEUE", 256)
        self.retention_hours = _setting("CLAIMGUARD_REALTIME_RETENTION_HOURS", 24)
        self.max_events = _setting("CLAIMGUARD_REALTIME_MAX_EVENTS", 100_000)
        self.pulse = 2.0  # seconds between reads when no wake-up arrives
        self.heartbeat_seconds = float(os.getenv("CLAIMGUARD_REALTIME_HEARTBEAT_SECONDS", "") or 25)
        self._heartbeat: asyncio.Task | None = None
        self.housekeeping_seconds = 300.0
        self.connect = connect or (lambda url: psycopg.connect(
            url, autocommit=True, connect_timeout=5, application_name=LISTENER_NAME,
            options="-c search_path=app,public -c TimeZone=UTC"))
        self.subscribers: dict[int, Subscriber] = {}
        self.available = True
        self.dispatched_seq = 0  # the last seq handed to sockets (event-loop side)
        self._read_seq = 0  # the last seq the listener read (listener side)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_housekeeping = 0.0
        # Presence (realtime/presence.py), when the app keeps it: swept every PRESENCE_SWEEP_SECONDS
        # by the listener thread, and cleared for a session when its last socket here closes.
        self.presence = None
        self.presence_sweep_seconds = 15.0
        self._next_presence_sweep = 0.0

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            self.dispatched_seq = self._read_seq = await asyncio.to_thread(self._max_seq)
        except DatabaseUnavailable:
            self.available = False  # the listener retries and catches up from 0 when it is back
        self._thread = threading.Thread(target=self._listen_forever, name="realtime-listener", daemon=True)
        self._thread.start()
        self._heartbeat = asyncio.create_task(self._beat())

    async def _beat(self) -> None:
        """system.heartbeat to every socket: proves the hub is alive and says whether it is live."""
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            message = self._local("system.heartbeat", {"live": self.available})
            for subscriber in list(self.subscribers.values()):
                subscriber.offer(message)

    async def stop(self) -> None:
        if self._heartbeat is not None:
            self._heartbeat.cancel()
        for subscriber in list(self.subscribers.values()):
            subscriber.put(self._local("system.server_restarting"))
            subscriber.close(1012, "server_restarting")
        self._stop.set()
        if self._thread is not None:
            await asyncio.to_thread(self._wake_listener)
            await asyncio.to_thread(self._thread.join, 10)
        self.sql.close()

    def _wake_listener(self) -> None:
        """A wake-up on the channel, so the listener sees the stop now rather than at its next pulse."""
        try:
            with self.sql.transaction() as db:
                db.execute("SELECT pg_notify(?, '')", (NOTIFY_CHANNEL,))
        except Exception:  # PostgreSQL is down: the listener is waiting on the stop event already
            pass

    def _max_seq(self) -> int:
        with acting_as("system", "realtime-hub"):
            row = self.sql.query_one("SELECT coalesce(max(seq), 0) FROM realtime_events")
        return int(row[0])

    # ---------------------------------------------------------------- sockets

    def register(self, subscriber: Subscriber) -> None:
        if len(self.subscribers) >= self.max_sockets:
            raise HubFull()
        mine = sorted((s for s in self.subscribers.values() if s.user_id == subscriber.user_id and s.closing is None),
                      key=lambda s: s.opened)
        for oldest in mine[: max(0, len(mine) - self.max_per_account + 1)]:
            oldest.close(4429, "too_many_sockets")
        self.subscribers[subscriber.id] = subscriber

    def unregister(self, subscriber: Subscriber) -> None:
        self.subscribers.pop(subscriber.id, None)
        if self.presence is not None and subscriber.kind == "ws" and self._loop is not None and not any(
                other.session_hash == subscriber.session_hash for other in self.subscribers.values()):
            # Its last socket here: whatever it had open is no longer being looked at.
            self._loop.run_in_executor(None, self._clear_presence, subscriber.session_hash)

    def _clear_presence(self, session_hash: str) -> None:
        try:
            self.presence.clear_session(session_hash)
        except Exception:  # PostgreSQL down: the row expires on its own (CLAIMGUARD_PRESENCE_TTL_SECONDS)
            log.warning("Could not clear a closed socket's presence; it expires on its own")

    def announce_session_ended(self, *, user_id: str | None = None, token_hash: str | None = None) -> None:
        """Tell every hub (this one included, through the outbox) that sessions ended."""
        publish_now(self.sql, "session.ended", "_internal", {"user_id": user_id, "session_hash": token_hash})

    # ---------------------------------------------------------------- replay

    async def replay(self, subscriber: Subscriber, last_seq: int) -> None:
        """The stored events after last_seq that this subscriber may receive, before any live one."""
        subscriber._held = []
        upper = self.dispatched_seq
        highest = last_seq
        try:
            rows, too_old = await asyncio.to_thread(self._rows_between, last_seq, upper)
            if too_old or len(rows) > REPLAY_LIMIT:
                subscriber.put({"op": "resync", "reason": "too_old" if too_old else "too_many", "last_seq": upper})
                highest = upper
            else:
                for row in rows:
                    if subscriber.wants(row["topic"], row["audience"]):
                        subscriber.put(self._message(row))
                    highest = row["seq"]
        except DatabaseUnavailable:
            subscriber.put({"op": "resync", "reason": "database_unavailable", "last_seq": last_seq})
        finally:
            held, subscriber._held = subscriber._held or [], None
            for message in held:
                if message.get("seq") is None or message["seq"] > highest:
                    subscriber.put(message)

    def _rows_between(self, after: int, upper: int) -> tuple[list[dict[str, Any]], bool]:
        with acting_as("system", "realtime-hub"):
            oldest = self.sql.query_one("SELECT min(seq) FROM realtime_events")[0]
            rows = self.sql.query(
                "SELECT seq, type, topic, claim_id, job_id, audience, data, created_at FROM realtime_events "
                "WHERE seq > ? AND seq <= ? AND topic <> '_internal' ORDER BY seq LIMIT ?",
                (after, upper, REPLAY_LIMIT + 1))
        too_old = oldest is not None and after + 1 < int(oldest) and after < upper
        return [self._row(row) for row in rows], too_old

    # ---------------------------------------------------------------- listener (its own thread)

    def _listen_forever(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                with self.connect(self.url) as connection:
                    connection.execute(
                        "SELECT set_config('claimguard.role', 'system', false), "
                        "set_config('claimguard.actor', 'realtime-hub', false), set_config('claimguard.payers', '', false)")
                    connection.execute(f"LISTEN {NOTIFY_CHANNEL}")
                    self._catch_up(connection)
                    self._call(self._set_available, True)
                    backoff = 1.0
                    while not self._stop.is_set():
                        for _ in connection.notifies(timeout=self.pulse, stop_after=1):
                            pass
                        self._catch_up(connection)
                        self._housekeeping()
                        self._sweep_presence()
            except (psycopg.Error, OSError) as error:
                if self._stop.is_set():
                    break
                log.warning("Realtime listener lost PostgreSQL (%s); retrying in %.0f s", type(error).__name__, backoff)
                self._call(self._set_available, False)
                self._stop.wait(backoff + random.random())
                backoff = min(30.0, backoff * 2)

    def _catch_up(self, connection: psycopg.Connection) -> None:
        while True:
            rows = connection.execute(
                "SELECT seq, type, topic, claim_id, job_id, audience, data, created_at FROM realtime_events "
                "WHERE seq > %s ORDER BY seq LIMIT %s", (self._read_seq, READ_BATCH)).fetchall()
            if not rows:
                return
            batch = [self._row(dict(zip(("seq", "type", "topic", "claim_id", "job_id", "audience", "data", "created_at"), row)))
                     for row in rows]
            self._read_seq = batch[-1]["seq"]
            self._call(self._dispatch, batch)
            if len(rows) < READ_BATCH:
                return

    def _housekeeping(self) -> None:
        if time.monotonic() < self._next_housekeeping:
            return
        self._next_housekeeping = time.monotonic() + self.housekeeping_seconds
        try:
            self.prune()
            tickets.prune(self.sql)
        except Exception:
            log.exception("Realtime housekeeping failed; it runs again later")

    def _sweep_presence(self) -> None:
        if self.presence is None or time.monotonic() < self._next_presence_sweep:
            return
        self._next_presence_sweep = time.monotonic() + self.presence_sweep_seconds
        try:
            self.presence.sweep()
        except Exception:
            log.exception("Presence sweep failed; it runs again shortly")

    def prune(self) -> int:
        """Retention: events older than CLAIMGUARD_REALTIME_RETENTION_HOURS, and beyond the newest
        CLAIMGUARD_REALTIME_MAX_EVENTS. A client further behind gets "resync" and refetches."""
        with acting_as("system", "realtime-hub"):
            with self.sql.transaction() as db:
                db.execute("DELETE FROM realtime_events WHERE created_at < now() - make_interval(hours => ?) "
                           "OR seq <= (SELECT coalesce(max(seq), 0) FROM realtime_events) - ?",
                           (self.retention_hours, self.max_events))
                return db.rowcount

    def _call(self, function, *args) -> None:
        if self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(function, *args)
            except RuntimeError:  # the loop is shutting down
                pass

    # ---------------------------------------------------------------- event loop side

    def _set_available(self, available: bool) -> None:
        if available == self.available:
            return
        self.available = available
        message = self._local("system.database_available" if available else "system.database_unavailable")
        for subscriber in list(self.subscribers.values()):
            subscriber.offer(message)

    def _dispatch(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            if row["seq"] <= self.dispatched_seq:
                continue
            self.dispatched_seq = row["seq"]
            if topic_family(row["topic"]) == "_internal":
                self._internal(row)
                continue
            message = self._message(row)
            for subscriber in list(self.subscribers.values()):
                if subscriber.wants(row["topic"], row["audience"]):
                    subscriber.offer(message)

    def _internal(self, row: dict[str, Any]) -> None:
        if row["type"] == "session.ended":
            user_id, session_hash = row["data"].get("user_id"), row["data"].get("session_hash")
            for subscriber in list(self.subscribers.values()):
                if (user_id and subscriber.user_id == user_id) or (session_hash and subscriber.session_hash == session_hash):
                    subscriber.recheck.set()

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _row(row) -> dict[str, Any]:
        row = dict(row) if not isinstance(row, dict) else row
        data = row["data"]
        created = row["created_at"]
        return {**row, "seq": int(row["seq"]), "data": json.loads(data) if isinstance(data, str) else data,
                "created_at": created.isoformat() if isinstance(created, datetime) else str(created)}

    @staticmethod
    def _message(row: dict[str, Any]) -> dict[str, Any]:
        return envelope(row["seq"], row["type"], row["created_at"], row["data"],
                        claim_id=row.get("claim_id"), job_id=row.get("job_id"))

    @staticmethod
    def _local(type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """A hub's own system.* message: checked against its schema, never stored (seq is null)."""
        event = build(type, "system", data or {})
        return envelope(None, event.type, datetime.now(timezone.utc).isoformat(), event.data)
