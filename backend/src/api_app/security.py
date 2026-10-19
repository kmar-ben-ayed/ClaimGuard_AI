"""Protection for endpoints that change how claims are evaluated.

Rule and reference-data changes take effect immediately, so they require a
shared admin token. If no token is configured on the server, those endpoints
are disabled (fail closed) rather than open to anyone who can reach the API.

This is a minimal Phase 1 safeguard, not user authentication: everyone who
holds the token is "an admin". The acting person's name comes from X-Actor.
"""

import hmac
import json
import os
from dataclasses import dataclass

from fastapi import Header, HTTPException, Request

ADMIN_TOKEN_ENV = "CLAIMGUARD_ADMIN_TOKEN"
MIN_TOKEN_LENGTH = 16
MAX_ACTOR_LENGTH = 128
AUTH_TOKENS_ENV = "CLAIMGUARD_AUTH_TOKENS"
ROLES = {"auditor", "reviewer", "administrator"}


@dataclass(frozen=True)
class Principal:
    actor: str
    role: str


def configured_auth_tokens() -> dict[str, Principal]:
    raw = os.getenv(AUTH_TOKENS_ENV, "")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(value, dict):
        return {}
    principals = {}
    for token, details in value.items():
        if not isinstance(token, str) or len(token) < MIN_TOKEN_LENGTH or not isinstance(details, dict):
            continue
        actor = details.get("actor")
        role = details.get("role")
        if isinstance(actor, str) and actor.strip() and role in ROLES:
            principals[token] = Principal(actor.strip()[:MAX_ACTOR_LENGTH], role)
    return principals


def principal_from_request(request: Request) -> Principal | None:
    token = request.headers.get("Authorization", "")
    if token.startswith("Bearer "):
        candidate = token[7:].strip()
        for secret, principal in request.app.state.auth_tokens.items():
            if hmac.compare_digest(candidate.encode("utf-8"), secret.encode("utf-8")):
                return principal
    return getattr(request.state, "principal", None)


def require_role(request: Request, *allowed_roles: str) -> Principal:
    principal = principal_from_request(request)
    if principal is None:
        raise HTTPException(status_code=401, detail="A valid Bearer token is required.")
    if principal.role not in allowed_roles:
        raise HTTPException(status_code=403, detail="The authenticated role is not permitted for this action.")
    return principal


def configured_admin_token() -> str | None:
    token = os.getenv(ADMIN_TOKEN_ENV, "").strip()
    return token if len(token) >= MIN_TOKEN_LENGTH else None


def require_admin(request: Request, x_admin_token: str | None = Header(default=None)) -> None:
    principal = principal_from_request(request)
    if principal is not None:
        if principal.role != "administrator":
            raise HTTPException(status_code=403, detail="Administrator role required.")
        return
    expected = request.app.state.admin_token
    if not expected:
        raise HTTPException(
            status_code=503,
            detail=f"Admin changes are disabled: set {ADMIN_TOKEN_ENV} (at least {MIN_TOKEN_LENGTH} characters) on the server.",
        )
    if x_admin_token is None or not hmac.compare_digest(x_admin_token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="A valid X-Admin-Token header is required.")


def acting_admin(request: Request, x_actor: str | None = Header(default=None)) -> str:
    """Return the actor from validated authentication, never from a client header."""
    principal = principal_from_request(request)
    if principal is not None:
        if principal.role != "administrator":
            raise HTTPException(status_code=403, detail="Administrator role required.")
        return principal.actor
    if not getattr(request.app.state, "compatibility_mode", False):
        raise HTTPException(status_code=401, detail="Authenticated administrator context required.")
    if x_actor is None:
        return "admin"
    actor = x_actor.strip()
    if not actor or len(actor) > MAX_ACTOR_LENGTH:
        raise HTTPException(
            status_code=422,
            detail={"errors": [f"X-Actor must be 1 to {MAX_ACTOR_LENGTH} characters."]},
        )
    return actor


def require_audit_reader(
    request: Request,
    x_reviewer_token: str | None = Header(default=None),
    x_admin_token: str | None = Header(default=None),
) -> str:
    """Authenticate audit readers using server-mapped reviewer or admin credentials."""
    admin_token = request.app.state.admin_token
    if admin_token and x_admin_token and hmac.compare_digest(x_admin_token.encode("utf-8"), admin_token.encode("utf-8")):
        return "admin"
    tokens = getattr(request.app.state, "reviewer_tokens", {})
    if not tokens:
        raise HTTPException(status_code=503, detail="Audit access is disabled until reviewer authentication is configured.")
    if x_reviewer_token:
        for secret, actor in tokens.items():
            if hmac.compare_digest(x_reviewer_token.encode("utf-8"), secret.encode("utf-8")):
                return actor
    raise HTTPException(status_code=401, detail="A valid reviewer or admin credential is required to read audit data.")
