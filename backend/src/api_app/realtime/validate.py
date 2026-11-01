"""Streaming claim validation for integrations: WebSocket /api/v1/ws/validate (docs/REALTIME.md,
"Streaming validation").

An integration (Velodoc, say) sends a normalised claim and receives each rule's result as soon as
that rule has run, then a summary. It is POST /api/v1/claims/evaluate over a socket:

- the same checks (ClaimService.validate_claim, unchanged) and the same engine (baseline, unchanged,
  run for one active rule at a time), so the results equal the REST answer, in the same order;
- the same audit: one rule_execution event per result, actor "system", with the same payload, and
  each result is audited BEFORE it is sent (audit-before-apply: if the write fails, the client gets
  `audit_unavailable` and nothing more for that claim);
- reviewers and administrators only, signed in with a single-use ticket (POST /auth/ws-ticket),
  the Origin checked like /api/v1/ws, the session re-checked before every claim.

Unlike the live-update topics this is a request and its answer, to the one socket that asked:
nothing here is stored in app.realtime_events or sent to anyone else. The results carry what the
REST answer carries (rule messages included), never more.

Client to server, one JSON object per message:
    {"op": "auth", "ticket": "..."}                         first, within AUTH_SECONDS
    {"op": "validate", "id": "req-1", "claim": {...}}       a normalised claim
    {"op": "ping", "id": "..."}
Server to client:
    {"op": "welcome", "role", "max_message_bytes", "claims_per_minute"}
    {"op": "rule", "id", "evaluation_id", "claim_id", "index", "total", "result": {...}}   per rule
    {"op": "summary", "id", "evaluation_id", "claim_id", "total", "counts": {status: n}, "rules_version"}
    {"op": "error", "id", "code", "message"}    invalid_claim, rate_limited, audit_unavailable,
                                                database_unavailable, bad_message, unknown_op
    {"op": "pong", "id"}
Close codes: 4401 not signed in / session ended, 4403 origin or role refused, 1008 flooding,
1009 message too large, 1013 too many validation sockets.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from audit.logger import AuditWriteError
from db.connection import DatabaseUnavailable, acting_as
from rule_engine.engine_core import active_rules, baseline, rules_version

from . import tickets

router = APIRouter()

AUTH_SECONDS = 5.0
ROLES = {"reviewer", "administrator"}
# Messages refused for the rate limit before the socket is closed as flooding (1008).
MAX_REFUSALS = 20


def _setting(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def max_message_bytes() -> int:
    """The largest message accepted (a claim and its envelope); larger closes the socket (1009)."""
    return _setting("CLAIMGUARD_WS_VALIDATE_MAX_BYTES", 256 * 1024)


def claims_per_minute() -> int:
    """Claims one socket may validate per minute; more are refused with `rate_limited`."""
    return _setting("CLAIMGUARD_WS_VALIDATE_PER_MINUTE", 30)


def max_sockets() -> int:
    """Validation sockets open at once on one API process (each account: at most 2)."""
    return _setting("CLAIMGUARD_WS_VALIDATE_MAX_SOCKETS", 20)


PER_ACCOUNT = 2
_open: dict[str, int] = {}  # user_id -> open validation sockets on this process


def audit_payload(evaluation_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """The rule_execution payload, field for field as ClaimService.evaluate_many records it."""
    return {
        "evaluation_id": evaluation_id,
        "rule_id": result["rule_id"],
        "rule_version": result["rule_version"],
        "status": result["status"],
        "severity": result["severity"],
        "requires_human_review": result["requires_human_review"],
        "confidence": result.get("confidence"),
        "confidence_kind": result.get("confidence_kind"),
        "method": result.get("method"),
    }


class Validation:
    """One claim, one rule at a time: run it (the unchanged engine), audit it, hand it back."""

    def __init__(self, claim_service, claim: dict[str, Any], principal: tuple[str, str]):
        self.claim_service = claim_service
        self.claim = claim
        self.principal = principal  # (role, actor): the database work acts as the signed-in caller
        self.evaluation_id = uuid4().hex
        self.cfg: dict[str, Any] = {}
        self.rules: list[dict[str, Any]] = []

    def prepare(self) -> int:
        with acting_as(*self.principal):
            self.claim_service.validate_claim(self.claim)  # ApiProblem 422 invalid_claim, unchanged
            self.cfg = self.claim_service.rules_config
            self.rules = active_rules(self.cfg)
        return len(self.rules)

    def run(self, index: int) -> dict[str, Any]:
        rule = self.rules[index]
        result = baseline(self.claim, {**self.cfg, "rules": [rule]})[0]
        with acting_as(*self.principal):
            try:
                self.claim_service.audit_logger.log("rule_execution", self.claim["claim_id"], "system",
                                                    audit_payload(self.evaluation_id, result))
            except AuditWriteError:
                raise _Refused("audit_unavailable", "Could not safely record the evaluation") from None
        return result

    def version(self) -> str:
        return rules_version(self.cfg)


class _Refused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


async def _close(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:  # already closed by the client
        pass


@router.websocket("/api/v1/ws/validate")
async def validate_socket(websocket: WebSocket) -> None:
    app = websocket.app
    hub = getattr(app.state, "realtime", None)
    origin = websocket.headers.get("origin")
    if hub is None or (origin is not None and origin not in app.state.cors_origins):
        await websocket.close(code=4403)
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
    if user["role"] not in ROLES:
        await _close(websocket, 4403, "role_refused")  # auditors read; validation records audit events
        return
    if sum(_open.values()) >= max_sockets() or _open.get(user["user_id"], 0) >= PER_ACCOUNT:
        await _close(websocket, 1013, "too_many_sockets")
        return
    _open[user["user_id"]] = _open.get(user["user_id"], 0) + 1
    try:
        await _serve(websocket, app, hub, user, redeemed[1])
    finally:
        _open[user["user_id"]] -= 1
        if _open[user["user_id"]] <= 0:
            del _open[user["user_id"]]


async def _serve(websocket: WebSocket, app, hub, user: dict[str, Any], session_hash: str) -> None:
    limit_bytes, per_minute = max_message_bytes(), claims_per_minute()
    principal = (user["role"], user["email"])
    send = websocket.send_json
    await send({"op": "welcome", "role": user["role"], "max_message_bytes": limit_bytes, "claims_per_minute": per_minute})
    recent: deque[float] = deque()
    refusals = 0
    while True:
        try:
            text = await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError, KeyError):
            return
        if len(text.encode("utf-8")) > limit_bytes:
            await _close(websocket, 1009, "message_too_large")
            return
        try:
            message = json.loads(text)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            await send({"op": "error", "id": None, "code": "bad_message", "message": "Send one JSON object per message."})
            continue
        request_id = message.get("id") if isinstance(message.get("id"), str) and len(message["id"]) <= 64 else None
        op = message.get("op")
        if op == "ping":
            await send({"op": "pong", "id": request_id})
            continue
        if op != "validate":
            await send({"op": "error", "id": request_id, "code": "unknown_op", "message": "Unknown op."})
            continue

        now = time.monotonic()
        while recent and now - recent[0] >= 60:
            recent.popleft()
        if len(recent) >= per_minute:
            refusals += 1
            if refusals > MAX_REFUSALS:
                await _close(websocket, 1008, "too_many_messages")
                return
            await send({"op": "error", "id": request_id, "code": "rate_limited",
                        "message": f"At most {per_minute} claims per minute on one connection.",
                        "retry_after": max(1, int(60 - (now - recent[0])) + 1)})
            continue
        recent.append(now)
        refusals = 0  # 1008 is for refusals in a row: a client that backs off is fine

        # The session may have ended (signed out, deactivated, role changed) since the ticket.
        try:
            current = await asyncio.to_thread(hub.user_store.user_for_session_hash, session_hash)
        except DatabaseUnavailable:
            await send({"op": "error", "id": request_id, "code": "database_unavailable", "message": "Try again shortly."})
            continue
        if current is None or current["role"] != user["role"]:
            await _close(websocket, 4401 if current is None else 4403, "session_ended" if current is None else "role_changed")
            return
        claim = message.get("claim")
        if not isinstance(claim, dict):
            await send({"op": "error", "id": request_id, "code": "invalid_claim", "message": "`claim` must be a JSON object."})
            continue
        await _validate(send, app, claim, principal, request_id)


async def _validate(send, app, claim: dict[str, Any], principal: tuple[str, str], request_id: str | None) -> None:
    from api_app.services import ApiProblem  # services imports the realtime package: import here

    validation = Validation(app.state.claim_service, claim, principal)
    try:
        total = await asyncio.to_thread(validation.prepare)
        counts: dict[str, int] = {}
        for index in range(total):
            result = await asyncio.to_thread(validation.run, index)  # audited before it is sent
            counts[result["status"]] = counts.get(result["status"], 0) + 1
            await send({"op": "rule", "id": request_id, "evaluation_id": validation.evaluation_id,
                        "claim_id": claim["claim_id"], "index": index, "total": total, "result": result})
        await send({"op": "summary", "id": request_id, "evaluation_id": validation.evaluation_id,
                    "claim_id": claim["claim_id"], "total": total, "counts": counts,
                    "rules_version": await asyncio.to_thread(validation.version)})
    except ApiProblem as problem:
        await send({"op": "error", "id": request_id, "code": problem.code, "message": problem.message})
    except _Refused as refused:
        await send({"op": "error", "id": request_id, "code": refused.code, "message": refused.message})
    except DatabaseUnavailable:
        await send({"op": "error", "id": request_id, "code": "database_unavailable", "message": "Try again shortly."})
