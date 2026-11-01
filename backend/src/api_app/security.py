"""Who is calling, and what their role lets them do.

Every caller is identified by a Bearer token: a signed-in account's session
(api_app.accounts), or a server-configured break-glass token from
CLAIMGUARD_AUTH_TOKENS. The identity written to the audit log always comes from
that token, never from a header or body field the client fills in.

Break-glass tokens are emergency passwords that skip the normal sign-in rules, so they are
off unless CLAIMGUARD_ALLOW_BREAK_GLASS=true, each one needs an "expires" date, and every use
is logged (and written to the audit log, at most once an hour per token).
"""

import hashlib
import hmac
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as day_time, timezone

from fastapi import HTTPException, Request

from db.connection import DatabaseUnavailable

MIN_TOKEN_LENGTH = 16
MAX_ACTOR_LENGTH = 128
AUTH_TOKENS_ENV = "CLAIMGUARD_AUTH_TOKENS"
ALLOW_BREAK_GLASS_ENV = "CLAIMGUARD_ALLOW_BREAK_GLASS"
BREAK_GLASS_AUDIT_SECONDS = 3600
ROLES = {"auditor", "reviewer", "administrator"}  # the same three roles as api_app.accounts.ROLES
READ_ONLY_METHODS = {"GET", "HEAD"}


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Principal:
    actor: str
    role: str
    # Set only for break-glass tokens read from CLAIMGUARD_AUTH_TOKENS.
    expires: datetime | None = None
    break_glass: bool = False
    # For accounts: whether two-step sign-in is on (None for tokens without an account).
    two_step: bool | None = None


def _expiry(value) -> datetime | None:
    """An ISO date (valid through that day, UTC) or date-time, else None."""
    if not isinstance(value, str):
        return None
    try:
        if len(value.strip()) == 10:
            return datetime.combine(date.fromisoformat(value.strip()), day_time.max, tzinfo=timezone.utc)
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def configured_auth_tokens() -> dict[str, Principal]:
    raw = os.getenv(AUTH_TOKENS_ENV, "")
    if not raw:
        return {}
    if os.getenv(ALLOW_BREAK_GLASS_ENV, "").strip().lower() not in {"1", "true", "yes"}:
        logger.warning("%s is set but ignored: break-glass tokens need %s=true", AUTH_TOKENS_ENV, ALLOW_BREAK_GLASS_ENV)
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(value, dict):
        return {}
    principals = {}
    now = datetime.now(timezone.utc)
    for token, details in value.items():
        if not isinstance(token, str) or len(token) < MIN_TOKEN_LENGTH or not isinstance(details, dict):
            continue
        actor = details.get("actor")
        role = details.get("role")
        expires = _expiry(details.get("expires"))
        if expires is None or expires <= now:
            logger.warning("A break-glass token for %r has no future \"expires\" date and is ignored", actor)
            continue
        if role != "administrator":
            # Break-glass access exists to repair the system in an emergency: an administrator's job (E2).
            logger.warning("A break-glass token for %r asks for role %r and is ignored: administrator only", actor, role)
            continue
        if isinstance(actor, str) and actor.strip():
            principals[token] = Principal(actor.strip()[:MAX_ACTOR_LENGTH], role, expires, break_glass=True)
    return principals


_break_glass_audited: dict[str, float] = {}
_break_glass_lock = threading.Lock()


def _allow_break_glass_use(request: Request, secret: str, principal: Principal) -> bool:
    """Log every use; audit the first use per token each hour. Unrecordable use is refused."""
    fingerprint = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]
    logger.warning("Break-glass token %s used by %r: %s %s", fingerprint, principal.actor, request.method, request.url.path)
    with _break_glass_lock:
        last = _break_glass_audited.get(fingerprint)
        if last is not None and time.monotonic() - last < BREAK_GLASS_AUDIT_SECONDS:
            return True
        audit_service = getattr(request.app.state, "audit_service", None)
        if audit_service is None:
            return False
        try:
            audit_service.logger.log("break_glass_used", "auth:break-glass", principal.actor, {
                "token_fingerprint": fingerprint, "role": principal.role,
                "method": request.method, "path": request.url.path,
                "expires": principal.expires.isoformat() if principal.expires else None,
            })
        except Exception:
            logger.error("Break-glass use could not be audited; the token is refused")
            return False
        _break_glass_audited[fingerprint] = time.monotonic()
        return True


# The browser's session lives in an HttpOnly cookie (security plan P4.2): page scripts cannot
# read it, so an injected script cannot steal it. API clients keep sending Authorization: Bearer.
SESSION_COOKIE = "cg_session"
CSRF_HEADER = "X-CSRF-Token"


def bearer_token(request: Request) -> str | None:
    """The session token: the Authorization header's, else the session cookie's."""
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header[7:].strip() or None
    return request.cookies.get(SESSION_COOKIE) or None


def csrf_token(session_token: str) -> str:
    """The token a cookie-signed request must echo in X-CSRF-Token. Derived from the session, so
    another site can neither read it nor compute it (and SameSite=Strict already withholds the cookie)."""
    return hmac.new(session_token.encode("utf-8"), b"claimguard-csrf/v1", hashlib.sha256).hexdigest()[:40]


def csrf_ok(request: Request) -> bool:
    """False for a request that changes something, is signed only by the session cookie, and does
    not carry that session's CSRF token. Bearer-signed requests cannot be forged by another site."""
    if request.method in READ_ONLY_METHODS or request.headers.get("Authorization", "").startswith("Bearer "):
        return True
    cookie = request.cookies.get(SESSION_COOKIE)
    if not cookie:
        return True
    return hmac.compare_digest(request.headers.get(CSRF_HEADER, "").encode("utf-8"), csrf_token(cookie).encode("utf-8"))


def principal_from_request(request: Request) -> Principal | None:
    """The caller behind a Bearer token: a signed-in account's session, or a
    server-configured token from CLAIMGUARD_AUTH_TOKENS (kept for break-glass access)."""
    candidate = bearer_token(request)
    if candidate:
        for secret, principal in request.app.state.auth_tokens.items():
            if hmac.compare_digest(candidate.encode("utf-8"), secret.encode("utf-8")):
                expires = getattr(principal, "expires", None)
                if expires is not None and expires <= datetime.now(timezone.utc):
                    return None
                if getattr(principal, "break_glass", False) and not _allow_break_glass_use(request, secret, principal):
                    return None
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
                return Principal(user["email"], user["role"], two_step=bool(user.get("two_step_enabled")))
    return getattr(request.state, "principal", None)


def require_role(request: Request, *allowed_roles: str) -> Principal:
    principal = principal_from_request(request)
    if principal is None:
        raise HTTPException(status_code=401, detail="A valid Bearer token is required.")
    if principal.role not in allowed_roles:
        raise HTTPException(status_code=403, detail="The authenticated role is not permitted for this action.")
    if allowed_roles == ("administrator",) and getattr(principal, "two_step", None) is False and admin_two_step_required():
        # An administrator changes rules, reference data and accounts: a password alone is not enough (E3).
        raise HTTPException(status_code=403, detail={
            "error": "Administrators must turn on two-step sign-in (Profile) before changing rules, data or accounts.",
            "code": "two_step_required"})
    return principal


def admin_two_step_required() -> bool:
    """On unless CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP=false (the local Docker setup for testers)."""
    return os.getenv("CLAIMGUARD_REQUIRE_ADMIN_TWO_STEP", "true").strip().lower() not in {"0", "false", "no"}


def require_admin(request: Request) -> None:
    """Changes to rules, reference data, claims and accounts take effect immediately: administrators only."""
    require_role(request, "administrator")


def acting_admin(request: Request) -> str:
    """The administrator making a change, for the audit log."""
    return require_role(request, "administrator").actor


def require_audit_reader(request: Request) -> str:
    """Any role may read the audit trail; auditors exist to read it."""
    return require_role(request, "auditor", "reviewer", "administrator").actor
