import asyncio
import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Engine, or_, select
from sqlalchemy.orm import Session

from db.models import InvitationEmailOutbox, UserInvitation

from .invitations import InvitationDeliveryError, send_invitation_email


logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 8
MAX_BACKOFF_SECONDS = 3600
LEASE_DURATION = timedelta(minutes=2)


class InvitationOutboxConfigurationError(RuntimeError):
    pass


def _cipher() -> Fernet:
    key = os.getenv("INVITATION_OUTBOX_KEY", "").strip()
    if not key:
        raise InvitationOutboxConfigurationError(
            "INVITATION_OUTBOX_KEY must be configured"
        )
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as error:
        raise InvitationOutboxConfigurationError(
            "INVITATION_OUTBOX_KEY must be a valid Fernet key"
        ) from error


def enqueue_invitation_email(
    db: Session,
    invitation_id: UUID,
    recipient: str,
    display_name: str,
    token: str,
) -> None:
    encrypted_token = _cipher().encrypt(token.encode("utf-8")).decode("ascii")
    db.add(
        InvitationEmailOutbox(
            invitation_id=invitation_id,
            recipient=recipient,
            display_name=display_name,
            encrypted_token=encrypted_token,
        )
    )


def _release_failed_job(
    session: Session,
    job: InvitationEmailOutbox,
    error_code: str,
    now: datetime,
) -> None:
    job.locked_until = None
    job.last_error = error_code
    if job.attempts >= MAX_ATTEMPTS:
        job.status = "failed"
        job.encrypted_token = None
        return
    backoff = min(30 * (2 ** (job.attempts - 1)), MAX_BACKOFF_SECONDS)
    job.available_at = now + timedelta(seconds=backoff)


def dispatch_pending_invitation_emails(engine: Engine, batch_size: int = 10) -> int:
    now = datetime.now(timezone.utc)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        jobs = session.scalars(
            select(InvitationEmailOutbox)
            .where(
                InvitationEmailOutbox.status == "pending",
                InvitationEmailOutbox.available_at <= now,
                or_(
                    InvitationEmailOutbox.locked_until.is_(None),
                    InvitationEmailOutbox.locked_until <= now,
                ),
            )
            .order_by(
                InvitationEmailOutbox.available_at,
                InvitationEmailOutbox.created_at,
            )
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        ).all()
        claimed = []
        for job in jobs:
            job.attempts += 1
            job.locked_until = now + LEASE_DURATION
            claimed.append(
                (
                    job.id,
                    job.invitation_id,
                    job.recipient,
                    job.display_name,
                    job.encrypted_token,
                )
            )

    delivered = 0
    for job_id, invitation_id, recipient, display_name, encrypted_token in claimed:
        if encrypted_token is None:
            _record_job_failure(engine, job_id, "token_missing")
            logger.error("Invitation outbox job %s has no encrypted token", job_id)
            continue
        try:
            token = _cipher().decrypt(encrypted_token.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError, ValueError):
            _record_job_failure(engine, job_id, "token_decryption_failed")
            logger.error("Could not decrypt invitation outbox job %s", job_id)
            continue
        except InvitationOutboxConfigurationError:
            _record_job_failure(engine, job_id, "outbox_key_unavailable")
            logger.error("Invitation outbox key is unavailable for job %s", job_id)
            continue

        with Session(engine) as session:
            invitation = session.get(UserInvitation, invitation_id)
            valid_invitation = (
                invitation is not None
                and invitation.accepted_at is None
                and invitation.revoked_at is None
                and invitation.expires_at > datetime.now(timezone.utc)
                and invitation.token_hash
                == hashlib.sha256(token.encode("utf-8")).hexdigest()
            )
        if not valid_invitation:
            _cancel_job(engine, job_id)
            continue

        try:
            send_invitation_email(recipient, display_name, token)
        except InvitationDeliveryError:
            _record_job_failure(engine, job_id, "delivery_failed")
            logger.warning("Invitation email delivery failed for outbox job %s", job_id)
            continue

        with Session(engine, expire_on_commit=False) as session, session.begin():
            job = session.get(InvitationEmailOutbox, job_id)
            if job is not None and job.status == "pending":
                job.status = "sent"
                job.sent_at = datetime.now(timezone.utc)
                job.locked_until = None
                job.encrypted_token = None
                job.last_error = None
                delivered += 1
    return delivered


def _record_job_failure(engine: Engine, job_id: UUID, error_code: str) -> None:
    now = datetime.now(timezone.utc)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        job = session.get(InvitationEmailOutbox, job_id)
        if job is not None and job.status == "pending":
            _release_failed_job(session, job, error_code, now)


def _cancel_job(engine: Engine, job_id: UUID) -> None:
    with Session(engine, expire_on_commit=False) as session, session.begin():
        job = session.get(InvitationEmailOutbox, job_id)
        if job is not None and job.status == "pending":
            job.status = "cancelled"
            job.encrypted_token = None
            job.locked_until = None
            job.last_error = "invitation_no_longer_valid"


async def run_invitation_outbox_worker(
    engine: Engine,
    poll_interval_seconds: float = 5,
) -> None:
    while True:
        await asyncio.sleep(poll_interval_seconds)
        try:
            await asyncio.to_thread(dispatch_pending_invitation_emails, engine)
        except Exception:
            logger.exception("Invitation email outbox worker iteration failed")
