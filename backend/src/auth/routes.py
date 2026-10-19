import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from math import ceil
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from audit.logger import AuditWriteError
from db.models import InvitationEmailOutbox, User, UserInvitation, UserRole
from db.session import get_db

from .deps import ACCESS_TOKEN_TTL, create_access_token, current_user, require_role
from .outbox import InvitationOutboxConfigurationError, enqueue_invitation_email
from .schemas import AcceptInvitationRequest, CreateInvitationRequest


router = APIRouter()
logger = logging.getLogger(__name__)
password_hasher = PasswordHasher()
MAX_FAILED_LOGINS = 5
LOCKOUT_DURATION = timedelta(minutes=15)
INVITATION_TTL = timedelta(hours=24)
MAX_INVITATIONS_PER_ADMIN_PER_HOUR = 20


def _user_response(user: User) -> dict[str, str]:
    return {
        "id": str(user.id),
        "display_name": user.display_name,
        "email": user.email,
        "role": user.role.value,
        "created_at": user.created_at.isoformat(),
    }


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid email or password",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _audit_auth_event(
    request: Request,
    db: Session,
    event_type: str,
    actor_id: UUID,
    payload: dict,
) -> None:
    try:
        logger = request.app.state.audit_service.logger
        connection = db.connection() if logger.store.shared else None
        logger.log(
            event_type,
            "",
            str(actor_id),
            payload,
            connection=connection,
        )
    except (AttributeError, AuditWriteError, OSError) as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not safely record the account audit event",
        ) from error


def _commit_account_change(
    db: Session,
    request: Request,
    event_type: str,
    actor_id: UUID,
    payload: dict,
    conflict_detail: str,
) -> None:
    try:
        _audit_auth_event(request, db, event_type, actor_id, payload)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=conflict_detail,
        ) from error
    except SQLAlchemyError as error:
        db.rollback()
        logger.exception("Could not commit the account and audit transaction")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not safely persist the account change and its audit event",
        ) from error


def _cancel_pending_invitation_emails(db: Session, invitation_id: UUID) -> None:
    db.execute(
        update(InvitationEmailOutbox)
        .where(
            InvitationEmailOutbox.invitation_id == invitation_id,
            InvitationEmailOutbox.status == "pending",
        )
        .values(
            status="cancelled",
            encrypted_token=None,
            locked_until=None,
            last_error="invitation_superseded",
        )
    )


def _check_invitation_rate(db: Session, admin_id: UUID, now: datetime) -> None:
    count = db.scalar(
        select(func.count())
        .select_from(UserInvitation)
        .where(
            UserInvitation.invited_by == admin_id,
            UserInvitation.created_at >= now - timedelta(hours=1),
        )
    )
    if count >= MAX_INVITATIONS_PER_ADMIN_PER_HOUR:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Invitation limit reached; try again later",
            headers={"Retry-After": "3600"},
        )


def _invitation_status(invitation: UserInvitation, now: datetime) -> str:
    if invitation.accepted_at is not None:
        return "accepted"
    if invitation.revoked_at is not None:
        return "revoked"
    if invitation.expires_at <= now:
        return "expired"
    return "pending"


def _invitation_response(
    invitation: UserInvitation,
    now: datetime,
    email_status: str | None = None,
) -> dict:
    return {
        "id": str(invitation.id),
        "email": invitation.email,
        "display_name": invitation.display_name,
        "role": invitation.role.value,
        "status": _invitation_status(invitation, now),
        "email_status": email_status,
        "created_at": invitation.created_at.isoformat(),
        "expires_at": invitation.expires_at.isoformat(),
    }


@router.post("/api/v1/auth/login", tags=["auth"])
def login(
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
) -> dict[str, str | int]:
    now = datetime.now(timezone.utc)
    user = db.execute(
        select(User).where(User.email == form.username.strip()).with_for_update()
    ).scalar_one_or_none()
    if user is None:
        raise _unauthorized()
    if not user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accept your ClaimGuard invitation before signing in",
        )

    if user.locked_until is not None:
        locked_until = user.locked_until
        if locked_until.tzinfo is None:
            locked_until = locked_until.replace(tzinfo=timezone.utc)
        if locked_until > now:
            retry_after = max(1, ceil((locked_until - now).total_seconds()))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Account temporarily locked after failed login attempts",
                headers={"Retry-After": str(retry_after)},
            )
        user.failed_logins = 0
        user.locked_until = None

    try:
        password_hasher.verify(user.password_hash, form.password)
    except (VerifyMismatchError, VerificationError, ValueError):
        user.failed_logins += 1
        if user.failed_logins >= MAX_FAILED_LOGINS:
            user.locked_until = now + LOCKOUT_DURATION
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Account temporarily locked after failed login attempts",
                headers={"Retry-After": str(int(LOCKOUT_DURATION.total_seconds()))},
            )
        db.commit()
        raise _unauthorized()

    access_token = create_access_token(user.id)
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = now
    db.commit()
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": int(ACCESS_TOKEN_TTL.total_seconds()),
    }


@router.get("/api/v1/auth/me", tags=["auth"])
def get_current_account(
    user: User = Depends(current_user),
) -> dict[str, str]:
    return _user_response(user)


@router.post("/api/v1/auth/invitations", status_code=status.HTTP_201_CREATED, tags=["auth"])
def create_invitation(
    payload: CreateInvitationRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_role(UserRole.admin)),
) -> dict:
    email = payload.email
    now = datetime.now(timezone.utc)
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account already exists for this email",
        )
    active_invitation = db.scalar(
        select(UserInvitation)
        .where(
            UserInvitation.email == email,
            UserInvitation.accepted_at.is_(None),
            UserInvitation.revoked_at.is_(None),
        )
        .with_for_update()
    )
    if active_invitation is not None and active_invitation.expires_at > now:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An invitation is already pending for this email",
        )
    _check_invitation_rate(db, admin.id, now)
    if active_invitation is not None:
        active_invitation.revoked_at = now
        _cancel_pending_invitation_emails(db, active_invitation.id)

    token = secrets.token_urlsafe(32)
    invitation = UserInvitation(
        id=uuid4(),
        email=email,
        display_name=payload.display_name,
        role=payload.role,
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        invited_by=admin.id,
        created_at=now,
        expires_at=now + INVITATION_TTL,
    )
    db.add(invitation)
    try:
        db.flush()
        enqueue_invitation_email(
            db,
            invitation.id,
            email,
            payload.display_name,
            token,
        )
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account or invitation already exists for this email",
        ) from error
    except InvitationOutboxConfigurationError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Invitation email encryption is not configured",
        ) from error
    _commit_account_change(
        db,
        request,
        "user_invited",
        admin.id,
        {"invitation_id": str(invitation.id), "role": invitation.role.value},
        "An account or invitation already exists for this email",
    )
    return _invitation_response(invitation, now, "pending")


@router.get("/api/v1/auth/invitations", tags=["auth"])
def list_invitations(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_role(UserRole.admin)),
) -> dict[str, list[dict]]:
    now = datetime.now(timezone.utc)
    email_status = (
        select(InvitationEmailOutbox.status)
        .where(InvitationEmailOutbox.invitation_id == UserInvitation.id)
        .order_by(InvitationEmailOutbox.created_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    invitations = db.execute(
        select(UserInvitation, email_status.label("email_status")).order_by(
            UserInvitation.created_at.desc()
        )
    ).all()
    return {
        "invitations": [
            _invitation_response(invitation, now, delivery_status)
            for invitation, delivery_status in invitations
        ]
    }


@router.post("/api/v1/auth/invitations/{invitation_id}/resend", tags=["auth"])
def resend_invitation(
    invitation_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_role(UserRole.admin)),
) -> dict:
    now = datetime.now(timezone.utc)
    invitation = db.scalar(
        select(UserInvitation)
        .where(UserInvitation.id == invitation_id)
        .with_for_update()
    )
    if invitation is None or invitation.accepted_at is not None or invitation.revoked_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation is unavailable")
    if db.scalar(select(User.id).where(User.email == invitation.email)) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An account already exists")
    _check_invitation_rate(db, admin.id, now)

    token = secrets.token_urlsafe(32)
    _cancel_pending_invitation_emails(db, invitation.id)
    invitation.token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    invitation.invited_by = admin.id
    invitation.created_at = now
    invitation.expires_at = now + INVITATION_TTL
    try:
        enqueue_invitation_email(
            db,
            invitation.id,
            invitation.email,
            invitation.display_name,
            token,
        )
    except InvitationOutboxConfigurationError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Invitation email encryption is not configured",
        ) from error
    _commit_account_change(
        db,
        request,
        "user_invitation_resent",
        admin.id,
        {"invitation_id": str(invitation.id), "role": invitation.role.value},
        "Invitation could not be refreshed",
    )
    return _invitation_response(invitation, now, "pending")


@router.post("/api/v1/auth/invitations/{invitation_id}/revoke", tags=["auth"])
def revoke_invitation(
    invitation_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_role(UserRole.admin)),
) -> dict[str, str]:
    invitation = db.scalar(
        select(UserInvitation)
        .where(UserInvitation.id == invitation_id)
        .with_for_update()
    )
    if invitation is None or invitation.accepted_at is not None or invitation.revoked_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation is unavailable")
    invitation.revoked_at = datetime.now(timezone.utc)
    _cancel_pending_invitation_emails(db, invitation.id)
    _commit_account_change(
        db,
        request,
        "user_invitation_revoked",
        admin.id,
        {"invitation_id": str(invitation.id), "role": invitation.role.value},
        "Invitation could not be revoked",
    )
    return {"status": "revoked"}


@router.post("/api/v1/auth/invitations/accept", tags=["auth"])
def accept_invitation(
    payload: AcceptInvitationRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    token_hash = hashlib.sha256(payload.token.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    invitation = db.scalar(
        select(UserInvitation)
        .where(UserInvitation.token_hash == token_hash)
        .with_for_update()
    )
    if (
        invitation is None
        or invitation.accepted_at is not None
        or invitation.revoked_at is not None
        or invitation.expires_at <= now
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invitation is invalid or expired",
        )
    if db.scalar(select(User.id).where(User.email == invitation.email)) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account already exists for this invitation",
        )

    user = User(
        id=uuid4(),
        email=invitation.email,
        display_name=payload.display_name,
        password_hash=password_hasher.hash(payload.password),
        role=invitation.role,
        is_active=True,
        email_verified=True,
        failed_logins=0,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Invitation was already accepted or the account already exists",
        ) from error
    invitation.accepted_at = now
    invitation.accepted_user_id = user.id
    _cancel_pending_invitation_emails(db, invitation.id)
    _commit_account_change(
        db,
        request,
        "user_invitation_accepted",
        user.id,
        {"invitation_id": str(invitation.id), "role": user.role.value},
        "Invitation was already accepted or the account already exists",
    )
    return {"status": "accepted"}
