"""HTTP routes for accounts: sign-in at /api/v1/auth, account management at /api/v1/users,
email invitations at /api/v1/users/invitations (accepted at /api/v1/auth/invitations/accept).

Sign-in is the one /api route that needs no token. Every account change needs an
administrator, and every sign-in, sign-out and account change goes to the audit log.
Passwords never do: the log records that a password was set, not what it was.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request

from api_app.accounts import AccountError, LoginThrottle, UserStore, email_hash
from api_app.schemas import (
    InvitationAcceptRequest,
    InvitationCreateRequest,
    LoginRequest,
    PasswordResetRequest,
    UserCreateRequest,
    UserUpdateRequest,
)
from api_app.security import acting_admin, bearer_token, require_admin
from api_app.services import ApiProblem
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


@auth_router.post("/login")
def login(payload: LoginRequest, request: Request):
    store = _store(request)
    throttle: LoginThrottle = request.app.state.login_throttle
    address = _client_address(request)
    if throttle.blocked(address):
        # Refused before any password is checked, so a blocked address learns nothing and costs nothing.
        raise ApiProblem(429, "too_many_attempts", LOGIN_THROTTLED)
    user, outcome = store.authenticate(payload.email, payload.password, address)
    if outcome != "ok":
        _audit(request, "login_failed", user["user_id"] if user else None, "anonymous",
               {"reason": outcome, **({} if user else {"email_hash": email_hash(payload.email)})})
        if throttle.record_failure(address):
            _audit(request, "login_rate_limited", None, "anonymous",
                   {"client_address": address, "failures": throttle.limit, "window_seconds": int(throttle.window)})
        raise ApiProblem(401, "login_failed", LOGIN_FAILED)
    token, expires_at = store.create_session(user["user_id"])
    _audit(request, "login_succeeded", user["user_id"], user["email"], {"role": user["role"]})
    return {"token": token, "expires_at": expires_at, "actor": user["email"],
            "display_name": user["display_name"], "role": user["role"]}


@auth_router.post("/logout")
def logout(request: Request):
    token = bearer_token(request)
    user = _store(request).revoke_session(token) if token else None
    if user is not None:
        _audit(request, "logout", user["user_id"], user["email"], {})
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
