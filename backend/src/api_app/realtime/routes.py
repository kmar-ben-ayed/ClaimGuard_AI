"""The WebSocket (/api/v1/ws) and its SSE fallback (/api/v1/events/stream). Protocol: docs/REALTIME.md.

WebSocket, client to server, one JSON object per message (at most MAX_INBOUND_BYTES):
    {"op": "auth", "ticket": "..."}                    first message, within AUTH_SECONDS
    {"op": "subscribe", "topics": [...], "id": "..."}   answered by {"op": "ack", ...}
    {"op": "unsubscribe", "topics": [...]}
    {"op": "resume", "last_seq": 41}                    the stored events after 41 (or "resync")
    {"op": "ping"}                                      answered by {"op": "pong"}
Server to client: events {seq, type, ts, claim_id?, job_id?, data} and control messages
{"op": "welcome" | "ack" | "pong" | "resync" | "error", ...}. Close codes: 4401 not signed in or
session ended, 4403 origin or role refused, 4429 too many sockets for this account, 1008 too
many messages, 1009 message too large, 1012 server restarting, 1013 try again later.

The SSE stream signs in like any GET (the session cookie or a Bearer token) or with a ticket in its
query string (an EventSource cannot send headers; the ticket is single use and expires in 30 s),
takes its topics in the query string, and resumes from the Last-Event-ID header the browser
sends by itself.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

from api_app.accounts import _token_hash
from api_app.security import admin_two_step_required, bearer_token
from api_app.services import ApiProblem
from db.connection import DatabaseUnavailable

from . import tickets
from .events import TopicError, may_subscribe
from .hub import HubFull, RealtimeHub, Subscriber

AUTH_SECONDS = 5.0
MAX_INBOUND_BYTES = 4096
MAX_TOPICS = 50
MESSAGES_PER_SECOND = 20
SSE_PING_SECONDS = 15.0

router = APIRouter()


def session_check_seconds() -> float:
    """How often an open socket re-checks its session (and at once when a session ends)."""
    return float(os.getenv("CLAIMGUARD_REALTIME_SESSION_CHECK_SECONDS", "") or 25)


def sse_max_seconds() -> float:
    """An SSE stream ends after this; the browser reconnects at once with Last-Event-ID."""
    return float(os.getenv("CLAIMGUARD_REALTIME_SSE_MAX_SECONDS", "") or 300)


def _hub(app) -> RealtimeHub | None:
    return getattr(app.state, "realtime", None)


def _subscribe(subscriber: Subscriber, topics: Any) -> tuple[list[str], list[dict[str, str]]]:
    granted, refused = [], []
    if not isinstance(topics, list):
        return granted, [{"topic": "", "code": "bad_message"}]
    for topic in topics:
        if not isinstance(topic, str):
            refused.append({"topic": "", "code": "unknown_topic"})
            continue
        if topic not in subscriber.topics and len(subscriber.topics) >= MAX_TOPICS:
            refused.append({"topic": topic[:160], "code": "too_many_topics"})
            continue
        try:
            may_subscribe(topic, subscriber.role, two_step=subscriber.two_step, two_step_required=admin_two_step_required())
        except TopicError as error:
            refused.append({"topic": topic[:160], "code": error.code})
            continue
        subscriber.topics.add(topic)
        granted.append(topic)
    return granted, refused


async def _session_still_valid(hub: RealtimeHub, subscriber: Subscriber) -> tuple[int, str] | None:
    """None while the session lives with the same role; else the close code and reason."""
    try:
        user = await asyncio.to_thread(hub.user_store.user_for_session_hash, subscriber.session_hash)
    except DatabaseUnavailable:
        return None  # the outage is announced separately; the session is checked again later
    if user is None:
        return 4401, "session_ended"
    if user["role"] != subscriber.role:
        return 4403, "role_changed"
    return None


# ------------------------------------------------------------------------ WebSocket

@router.websocket("/api/v1/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    hub = _hub(websocket.app)
    origin = websocket.headers.get("origin")
    if hub is None or (origin is not None and origin not in websocket.app.state.cors_origins):
        await websocket.close(code=4403)  # before accepting: the browser sees a refused handshake
        return
    await websocket.accept()

    try:
        first = json.loads(await asyncio.wait_for(websocket.receive_text(), AUTH_SECONDS))
    except (asyncio.TimeoutError, ValueError, WebSocketDisconnect, KeyError):
        await _close(websocket, 4401, "auth_required")
        return
    if not isinstance(first, dict) or first.get("op") != "auth":
        await _close(websocket, 4401, "auth_required")
        return
    try:
        redeemed = await asyncio.to_thread(tickets.redeem, hub.sql, first.get("ticket"))
        user = await asyncio.to_thread(hub.user_store.user_for_session_hash, redeemed[1]) if redeemed else None
    except DatabaseUnavailable:
        await _close(websocket, 1013, "database_unavailable")
        return
    if user is None or user["user_id"] != redeemed[0]:
        await _close(websocket, 4401, "invalid_ticket")
        return

    subscriber = Subscriber(user_id=user["user_id"], role=user["role"], two_step=bool(user.get("two_step_enabled")),
                            session_hash=redeemed[1], kind="ws", queue_size=hub.queue_size)
    try:
        hub.register(subscriber)
    except HubFull:
        await _close(websocket, 1013, "too_many_sockets")
        return
    subscriber.put({"op": "welcome", "seq": hub.dispatched_seq, "role": subscriber.role, "topics": ["system"],
                    "live": hub.available})
    tasks = [asyncio.create_task(_send(websocket, subscriber)),
             asyncio.create_task(_receive(websocket, subscriber, hub)),
             asyncio.create_task(_watch(hub, subscriber))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        hub.unregister(subscriber)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if subscriber.closing is None:
            await _close(websocket, 1000, "")


async def _close(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:  # already closed by the client
        pass


async def _send(websocket: WebSocket, subscriber: Subscriber) -> None:
    while True:
        message = await subscriber.queue.get()
        if message is Subscriber.CLOSE:
            code, reason = subscriber.closing or (1000, "")
            await _close(websocket, code, reason)
            return
        await websocket.send_text(json.dumps(message, separators=(",", ":")))
        if message.get("seq") is not None:
            subscriber.delivered_seq = message["seq"]


async def _receive(websocket: WebSocket, subscriber: Subscriber, hub: RealtimeHub) -> None:
    window_start, count = time.monotonic(), 0
    while True:
        try:
            text = await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError, KeyError):
            return
        if len(text.encode("utf-8")) > MAX_INBOUND_BYTES:
            subscriber.close(1009, "message_too_large")
            return
        now = time.monotonic()
        if now - window_start >= 1.0:
            window_start, count = now, 0
        count += 1
        if count > MESSAGES_PER_SECOND:
            subscriber.close(1008, "too_many_messages")
            return
        try:
            message = json.loads(text)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            subscriber.put({"op": "error", "code": "bad_message"})
            continue
        op, request_id = message.get("op"), message.get("id")
        reply_id = request_id if isinstance(request_id, str) and len(request_id) <= 40 else None
        if op == "subscribe":
            granted, refused = _subscribe(subscriber, message.get("topics"))
            subscriber.put({"op": "ack", "id": reply_id, "topics": granted, "refused": refused})
        elif op == "unsubscribe":
            topics = message.get("topics") if isinstance(message.get("topics"), list) else []
            subscriber.topics.difference_update(topic for topic in topics if isinstance(topic, str) and topic != "system")
            subscriber.put({"op": "ack", "id": reply_id, "topics": sorted(subscriber.topics), "refused": []})
        elif op == "resume":
            last_seq = message.get("last_seq")
            if not isinstance(last_seq, int) or isinstance(last_seq, bool) or last_seq < 0:
                subscriber.put({"op": "error", "id": reply_id, "code": "bad_message"})
            else:
                await hub.replay(subscriber, last_seq)
        elif op == "ping":
            subscriber.put({"op": "pong", "id": reply_id})
        else:
            subscriber.put({"op": "error", "id": reply_id, "code": "unknown_op"})


async def _watch(hub: RealtimeHub, subscriber: Subscriber) -> None:
    """Re-check the session every few seconds, and at once when a session.ended event says so."""
    while subscriber.closing is None:
        try:
            await asyncio.wait_for(subscriber.recheck.wait(), session_check_seconds())
        except asyncio.TimeoutError:
            pass
        subscriber.recheck.clear()
        verdict = await _session_still_valid(hub, subscriber)
        if verdict is not None:
            subscriber.close(*verdict)
            return
    await asyncio.Event().wait()  # closing: the sender finishes the job


# ------------------------------------------------------------------------ SSE fallback

@router.get("/api/v1/events/stream", tags=["realtime"])
async def event_stream(request: Request, topics: str = "", ticket: str | None = None):
    """Server-sent events: the same events as the WebSocket, for clients that cannot open one.
    Signs in with a session (cookie or Bearer) or a ticket from POST /api/v1/auth/ws-ticket."""
    hub = _hub(request.app)
    if hub is None:
        raise ApiProblem(503, "realtime_unavailable", "Live updates are not available.")
    try:
        if ticket is not None:
            redeemed = await asyncio.to_thread(tickets.redeem, hub.sql, ticket)
            if redeemed is None:
                raise ApiProblem(401, "invalid_ticket", "This ticket is unknown, used or expired. Ask for a new one.")
            session_hash = redeemed[1]
            user = await asyncio.to_thread(hub.user_store.user_for_session_hash, session_hash)
            if user is not None and user["user_id"] != redeemed[0]:
                user = None
        else:
            token = bearer_token(request)
            session_hash = _token_hash(token) if token else ""
            user = await asyncio.to_thread(hub.user_store.user_for_session, token) if token else None
    except DatabaseUnavailable:
        raise ApiProblem(503, "database_unavailable", "Live updates are paused until the database is back.") from None
    if user is None:
        raise ApiProblem(401 if ticket is not None else 403, "invalid_ticket" if ticket is not None else "account_required",
                         "Live updates need an account session.")
    subscriber = Subscriber(user_id=user["user_id"], role=user["role"], two_step=bool(user.get("two_step_enabled")),
                            session_hash=session_hash, kind="sse", queue_size=hub.queue_size)
    wanted = [topic for topic in topics.split(",") if topic] if topics else []
    if len(wanted) > MAX_TOPICS:
        raise ApiProblem(422, "too_many_topics", f"At most {MAX_TOPICS} topics.")
    _granted, refused = _subscribe(subscriber, wanted)
    if refused:
        raise ApiProblem(403, refused[0]["code"], f"Topic {refused[0]['topic']!r} is not available to this account.")
    try:
        hub.register(subscriber)
    except HubFull:
        raise ApiProblem(503, "too_many_sockets", "Too many live connections; try again shortly.") from None

    last_event_id = request.headers.get("last-event-id", "")
    resume_from = int(last_event_id) if last_event_id.isdigit() else None

    async def events():
        deadline = time.monotonic() + sse_max_seconds()
        next_check = time.monotonic() + session_check_seconds()
        try:
            yield "retry: 3000\n\n"
            if resume_from is not None:
                await hub.replay(subscriber, resume_from)
            while time.monotonic() < deadline and subscriber.closing is None:
                if await request.is_disconnected():
                    return
                try:
                    message = await asyncio.wait_for(subscriber.queue.get(), min(SSE_PING_SECONDS, max(0.05, deadline - time.monotonic())))
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    message = None
                if message is Subscriber.CLOSE:
                    return
                if message is not None:
                    yield _sse(message)
                    if message.get("seq") is not None:
                        subscriber.delivered_seq = message["seq"]
                if subscriber.recheck.is_set() or time.monotonic() >= next_check:
                    subscriber.recheck.clear()
                    next_check = time.monotonic() + session_check_seconds()
                    verdict = await _session_still_valid(hub, subscriber)
                    if verdict is not None:
                        yield _sse({"op": "closed", "code": verdict[0], "reason": verdict[1]})
                        return
        finally:
            hub.unregister(subscriber)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _sse(message: dict[str, Any]) -> str:
    data = json.dumps(message, separators=(",", ":"))
    if "op" in message:
        return f"event: control\ndata: {data}\n\n"
    head = f"id: {message['seq']}\n" if message.get("seq") is not None else ""
    return f"{head}event: {message['type']}\ndata: {data}\n\n"
