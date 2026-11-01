"""Presence over REST (docs/REALTIME.md, "Presence"). Advisory: it never blocks a workflow change.

    PUT    /api/v1/claims/{claim_id}/presence   I have this claim open (reviewers, administrators);
                                                sent again every 20 s while the reviewer is active
    DELETE /api/v1/claims/{claim_id}/presence   I closed it
    GET    /api/v1/claims/{claim_id}/presence   who has it open: display names and roles (everyone)

Who is announced comes from the signed-in account's session, never from the request. The live
presence.changed event carries a count only; names are read here.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Path, Request, Response

from api_app.accounts import _token_hash
from api_app.realtime.presence import PRESENCE_REFRESH_SECONDS, PresenceService, ttl_seconds
from api_app.security import bearer_token, require_role
from api_app.services import ApiProblem

router = APIRouter(prefix="/api/v1", tags=["presence"])

CLAIM_ID = Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


def _presence(request: Request) -> PresenceService:
    service = getattr(request.app.state, "presence", None)
    if service is None:
        raise ApiProblem(503, "presence_unavailable", "Presence is not available.")
    return service


def _session(request: Request) -> tuple[dict[str, Any] | None, str | None]:
    """The signed-in account and its session's hash; (None, None) for a non-account token."""
    token = bearer_token(request)
    store = getattr(request.app.state, "user_store", None)
    user = store.user_for_session(token) if token and store is not None else None
    return (user, _token_hash(token)) if user else (None, None)


def _answer(service: PresenceService, claim_id: str, session_hash: str | None) -> dict[str, Any]:
    return {"claim_id": claim_id, "viewers": service.viewers(claim_id, session_hash),
            "refresh_seconds": PRESENCE_REFRESH_SECONDS, "ttl_seconds": ttl_seconds()}


@router.put("/claims/{claim_id}/presence")
def announce_presence(request: Request, claim_id: str = CLAIM_ID):
    require_role(request, "reviewer", "administrator")
    user, session_hash = _session(request)
    if user is None:
        raise ApiProblem(403, "account_required", "Presence needs a signed-in account.")
    service = _presence(request)
    service.announce(claim_id, user, session_hash)
    return _answer(service, claim_id, session_hash)


@router.delete("/claims/{claim_id}/presence", status_code=204)
def leave_presence(request: Request, claim_id: str = CLAIM_ID):
    require_role(request, "reviewer", "administrator")
    _user, session_hash = _session(request)
    if session_hash is not None:
        _presence(request).leave(claim_id, session_hash)
    return Response(status_code=204)


@router.get("/claims/{claim_id}/presence")
def claim_presence(request: Request, claim_id: str = CLAIM_ID):
    require_role(request, "auditor", "reviewer", "administrator")
    _user, session_hash = _session(request)
    return _answer(_presence(request), claim_id, session_hash)
