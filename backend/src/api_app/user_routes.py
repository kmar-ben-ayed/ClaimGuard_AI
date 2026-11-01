"""HTTP routes for accounts: sign-in at /api/v1/auth, account management at /api/v1/users,
email invitations at /api/v1/users/invitations (accepted at /api/v1/auth/invitations/accept).

Sign-in is the one /api route that needs no token. Every account change needs an
administrator, and every sign-in, sign-out and account change goes to the audit log.
Passwords never do: the log records that a password was set, not what it was.
"""

import os
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request, Response

from api_app.accounts import AccountError, LoginThrottle, UserStore, email_hash, normalize_email
from db.connection import acting_as
from api_app.schemas import (
    InvitationAcceptRequest,
    InvitationCreateRequest,
    LoginRequest,
    PasswordResetRequest,
    TwoStepCodeRequest,
    UserCreateRequest,
    UserUpdateRequest,
)
from api_app import totp
from api_app.accounts import SESSION_LIFETIME, _token_hash
from api_app.realtime import tickets
from api_app.security import SESSION_COOKIE, acting_admin, bearer_token, csrf_token, require_admin
from api_app.services import ApiProblem
from keys.hashing import client_hash
from audit.logger import AuditWriteError

auth_router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])
users_router = APIRouter(prefix="/api/v1/users", tags=["users"], dependencies=[Depends(require_admin)])

UserId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
InvitationId = Annotated[str, Path(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]

LOGIN_FAILED = "Email or password is incorrect, or the account is locked or disabled. Ask an administrator if you need access."
LOGIN_THROTTLED = "Too many failed sign-in attempts from this address. Wait a few minutes and try again."
INVITATION_THROTTLED = "Too many invalid invitation links from this address. Wait a few minutes and try again."


def _store(request: Request) -> UserStore:
    return request.app.state.user_store


def _audit(request: Request, event_type: str, user_id: str | None, actor: str, payload: dict[str, Any]) -> None:
    try:
        request.app.state.audit_service.logger.log(event_type, f"user:{user_id or 'unknown'}", actor, payload)
    except AuditWriteError as error:
        raise ApiProblem(503, "audit_unavailable", "The audit log could not record this account event.") from error


def _account_call(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except AccountError as error:
        raise ApiProblem(error.status_code, error.code, error.message) from error


def _client_address(request: Request) -> str:
    # The direct peer. Behind a reverse proxy this is the proxy, so the proxy must pass the real
    # address on (uvicorn --proxy-headers with --forwarded-allow-ips) for the limit to be per client.
    return request.client.host if request.client else "unknown"


def _cookie_secure(request: Request) -> bool:
    """Secure cookies over HTTPS (behind the proxy too, with uvicorn --proxy-headers).
    CLAIMGUARD_COOKIE_SECURE=true forces it; plain http://localhost works for local testing."""
    return request.url.scheme == "https" or os.getenv("CLAIMGUARD_COOKIE_SECURE", "").strip().lower() in {"1", "true", "yes"}


@auth_router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response):
    store = _store(request)
    throttle: LoginThrottle = request.app.state.login_throttle
    address = _client_address(request)
    if throttle.blocked(address):
        # Refused before any password is checked, so a blocked address learns nothing and costs nothing.
        raise ApiProblem(429, "too_many_attempts", LOGIN_THROTTLED)
    with acting_as("signin", normalize_email(payload.email)):  # one account only, until the session exists
        return _sign_in(request, response, payload, store, throttle, address)


def _sign_in(request: Request, response: Response, payload: LoginRequest, store: UserStore, throttle, address: str):
    user, outcome = store.authenticate(payload.email, payload.password, address)
    if outcome != "ok":
        if user is None:  # no such account: counted, not one event each (UnknownAccountFailures)
            digest = email_hash(payload.email)
            write_now, summary = request.app.state.unknown_account_failures.record(digest)
            if summary:
                _audit(request, "login_failed_summary", None, "anonymous", summary)
            if write_now:
                _audit(request, "login_failed", None, "anonymous", {"reason": outcome, "email_hash": digest})
        else:
            _audit(request, "login_failed", user["user_id"], "anonymous", {"reason": outcome})
        if throttle.record_failure(address):
            _audit(request, "login_rate_limited", None, "anonymous",
                   {"client_hash": client_hash(address), "failures": throttle.limit, "window_seconds": int(throttle.window)})
        raise ApiProblem(401, "login_failed", LOGIN_FAILED)
    if store.two_step_enabled(user["user_id"]):
        # The password was right; the second step decides (review E3). No session before it.
        if not payload.code:
            raise ApiProblem(401, "two_step_required", "Enter the code from your authenticator app.")
        if not store.check_second_factor(user["user_id"], payload.code):
            locked_now = store.second_factor_failed(user["user_id"])
            _audit(request, "login_failed", user["user_id"], "anonymous",
                   {"reason": "wrong_two_step_code_locked_now" if locked_now else "wrong_two_step_code"})
            if throttle.record_failure(address):
                _audit(request, "login_rate_limited", None, "anonymous",
                       {"client_hash": client_hash(address), "failures": throttle.limit, "window_seconds": int(throttle.window)})
            raise ApiProblem(401, "two_step_failed", "That code is not right, or it was already used.")
        store.second_factor_passed(user["user_id"])
    token, expires_at = store.create_session(user["user_id"])
    _audit(request, "login_succeeded", user["user_id"], user["email"], {"role": user["role"]})
    # The browser keeps the session in an HttpOnly cookie its scripts cannot read (P4.2); the
    # token in the body is for API clients, and the web app does not store it.
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict", secure=_cookie_secure(request),
                        path="/api", max_age=int(SESSION_LIFETIME.total_seconds()) if payload.remember else None)
    return {"token": token, "expires_at": expires_at, "actor": user["email"],
            "display_name": user["display_name"], "role": user["role"], "csrf_token": csrf_token(token)}


def _own_account(request: Request) -> tuple[dict[str, Any], str]:
    """The signed-in account and its session token: these routes are about the caller's own sign-in."""
    token = bearer_token(request)
    user = _store(request).user_for_session(token) if token else None
    if user is None:
        raise ApiProblem(403, "account_required", "Only an account session can manage its own sign-in.")
    return user, token


@auth_router.get("/sessions")
def list_sessions(request: Request):
    user, token = _own_account(request)
    return {"sessions": _store(request).list_sessions(user["user_id"], token)}


@auth_router.post("/sessions/revoke-all")
def revoke_all_sessions(request: Request, response: Response):
    """Sign out everywhere, this browser included."""
    user, _token = _own_account(request)
    ended = _store(request).revoke_all_sessions(user["user_id"])
    _audit(request, "sessions_revoked", user["user_id"], user["email"], {"sessions": ended})
    response.delete_cookie(SESSION_COOKIE, path="/api", httponly=True, samesite="strict", secure=_cookie_secure(request))
    return {"status": "signed_out_everywhere", "sessions": ended}


@auth_router.post("/two-step/start")
def start_two_step(request: Request):
    """A new authenticator secret, shown once; two-step sign-in is on only after /confirm."""
    user, _token = _own_account(request)
    secret = _account_call(_store(request).start_two_step, user["user_id"])
    return {"secret": secret, "otpauth_uri": totp.provisioning_uri(secret, user["email"])}


@auth_router.post("/two-step/confirm")
def confirm_two_step(payload: TwoStepCodeRequest, request: Request):
    user, _token = _own_account(request)
    codes = _account_call(_store(request).confirm_two_step, user["user_id"], payload.code)
    _audit(request, "two_step_enabled", user["user_id"], user["email"], {})
    return {"status": "enabled", "recovery_codes": codes}


@auth_router.post("/two-step/disable")
def disable_two_step(payload: TwoStepCodeRequest, request: Request):
    user, _token = _own_account(request)
    _account_call(_store(request).disable_two_step, user["user_id"], payload.code)
    _audit(request, "two_step_disabled", user["user_id"], user["email"], {})
    return {"status": "disabled"}


@auth_router.post("/ws-ticket")
def ws_ticket(request: Request):
    """A single-use, 30-second ticket that signs a live-update WebSocket in (docs/REALTIME.md).
    Only an account session gets one: the socket closes when that session ends."""
    user, token = _own_account(request)
    hub = getattr(request.app.state, "realtime", None)
    if hub is None:
        raise ApiProblem(503, "realtime_unavailable", "Live updates are not available.")
    ticket, expires_at = tickets.issue(hub.sql, user["user_id"], _token_hash(token))
    return {"ticket": ticket, "expires_at": expires_at, "url": "/api/v1/ws"}


@auth_router.post("/logout")
def logout(request: Request, response: Response):
    token = bearer_token(request)
    user = _store(request).revoke_session(token) if token else None
    if user is not None:
        _audit(request, "logout", user["user_id"], user["email"], {})
    response.delete_cookie(SESSION_COOKIE, path="/api", httponly=True, samesite="strict", secure=_cookie_secure(request))
    return {"status": "signed_out"}


@users_router.get("")
def list_users(request: Request):
    return {"users": _store(request).list_users()}


@users_router.post("", status_code=201)
def create_user(payload: UserCreateRequest, request: Request, actor: str = Depends(acting_admin)):
    user = _account_call(_store(request).create_user, payload.email, payload.display_name, payload.role, payload.password)
    _audit(request, "user_created", user["user_id"], actor,
           {"email": user["email"], "display_name": user["display_name"], "role": user["role"]})
    return user


@users_router.patch("/{user_id}")
def update_user(payload: UserUpdateRequest, request: Request, user_id: UserId, actor: str = Depends(acting_admin)):
    user, changes = _account_call(_store(request).update_user, user_id, display_name=payload.display_name,
                                  role=payload.role, active=payload.active)
    if changes:
        _audit(request, "user_updated", user_id, actor, {"email": user["email"], "changes": changes})
    return user


@users_router.post("/{user_id}/two-step/reset")
def reset_two_step(request: Request, user_id: UserId, actor: str = Depends(acting_admin)):
    """For a lost phone: the person signs in with their password alone and sets it up again."""
    store = _store(request)
    _account_call(store.reset_two_step, user_id)
    store.revoke_all_sessions(user_id)
    _audit(request, "two_step_reset", user_id, actor, {"sessions_revoked": True})
    return {"status": "reset"}


@users_router.post("/{user_id}/password")
def reset_password(payload: PasswordResetRequest, request: Request, user_id: UserId, actor: str = Depends(acting_admin)):
    user = _account_call(_store(request).set_password, user_id, payload.password)
    _audit(request, "user_password_reset", user_id, actor, {"email": user["email"], "sessions_revoked": True})
    return {"status": "ok", "user": user}


@auth_router.post("/invitations/accept")
def accept_invitation(payload: InvitationAcceptRequest, request: Request):
    """Public: the invitee sets their password. Failures count toward the same per-address
    limit as sign-in, so invitation tokens cannot be guessed at scale."""
    throttle: LoginThrottle = request.app.state.login_throttle
    address = _client_address(request)
    if throttle.blocked(address):
        raise ApiProblem(429, "too_many_attempts", INVITATION_THROTTLED)
    try:
        user = request.app.state.invitations.accept(payload.token, payload.display_name, payload.password)
    except AccountError as error:
        if error.code == "invitation_invalid":
            throttle.record_failure(address)
        raise ApiProblem(error.status_code, error.code, error.message) from error
    return {"status": "accepted", "email": user["email"], "role": user["role"]}


@users_router.get("/invitations")
def list_invitations(request: Request):
    return {"invitations": request.app.state.invitations.list()}


@users_router.post("/invitations", status_code=201)
def create_invitation(payload: InvitationCreateRequest, request: Request, actor: str = Depends(acting_admin)):
    return _account_call(request.app.state.invitations.create, payload.email, payload.display_name, payload.role, actor)


@users_router.post("/invitations/{invitation_id}/resend")
def resend_invitation(request: Request, invitation_id: InvitationId, actor: str = Depends(acting_admin)):
    return _account_call(request.app.state.invitations.resend, invitation_id, actor)


@users_router.post("/invitations/{invitation_id}/revoke")
def revoke_invitation(request: Request, invitation_id: InvitationId, actor: str = Depends(acting_admin)):
    return _account_call(request.app.state.invitations.revoke, invitation_id, actor)
