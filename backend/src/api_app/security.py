"""Who is calling, and what their role lets them do.

Every caller is identified by a Bearer token: a signed-in account's session
(api_app.accounts), or a server-configured break-glass token from
CLAIMGUARD_AUTH_TOKENS. The identity written to the audit log always comes from
that token, never from a header or body field the client fills in.
"""

import hmac
import json
import os
from dataclasses import dataclass

from fastapi import HTTPException, Request

from db.connection import DatabaseUnavailable

MIN_TOKEN_LENGTH = 16
MAX_ACTOR_LENGTH = 128
AUTH_TOKENS_ENV = "CLAIMGUARD_AUTH_TOKENS"
ROLES = {"auditor", "reviewer", "administrator"}  # the same three roles as api_app.accounts.ROLES
READ_ONLY_METHODS = {"GET", "HEAD"}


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


def bearer_token(request: Request) -> str | None:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return header[7:].strip() or None


def principal_from_request(request: Request) -> Principal | None:
    """The caller behind a Bearer token: a signed-in account's session, or a
    server-configured token from CLAIMGUARD_AUTH_TOKENS (kept for break-glass access)."""
    candidate = bearer_token(request)
    if candidate:
        for secret, principal in request.app.state.auth_tokens.items():
            if hmac.compare_digest(candidate.encode("utf-8"), secret.encode("utf-8")):
                return principal
        user_store = getattr(request.app.state, "user_store", None)
        if user_store is not None:
            try:
                user = user_store.user_for_session(candidate)
            except DatabaseUnavailable:
                # PostgreSQL is down. A session it confirmed in the last few minutes may still
                # read (the cached claims and evidence); anything else waits for it to return.
                user = user_store.recent_session_user(candidate)
                if user is None or request.method not in READ_ONLY_METHODS:
                    raise
            if user is not None:
                return Principal(user["email"], user["role"])
    return getattr(request.state, "principal", None)


def require_role(request: Request, *allowed_roles: str) -> Principal:
    principal = principal_from_request(request)
    if principal is None:
        raise HTTPException(status_code=401, detail="A valid Bearer token is required.")
    if principal.role not in allowed_roles:
        raise HTTPException(status_code=403, detail="The authenticated role is not permitted for this action.")
    return principal


def require_admin(request: Request) -> None:
    """Changes to rules, reference data, claims and accounts take effect immediately: administrators only."""
    require_role(request, "administrator")


def acting_admin(request: Request) -> str:
    """The administrator making a change, for the audit log."""
    return require_role(request, "administrator").actor


def require_audit_reader(request: Request) -> str:
    """Any role may read the audit trail; auditors exist to read it."""
    return require_role(request, "auditor", "reviewer", "administrator").actor
