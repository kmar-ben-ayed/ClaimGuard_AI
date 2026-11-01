"""Email invitations: an administrator invites, the invitee sets their own password.

The administrator never sees or sends a password. Creating an invitation writes the
invitation and its email to PostgreSQL in one transaction (a transactional outbox); a
background worker sends the email and retries with backoff. The invitation link holds a
random one-time token: the database keeps only its SHA-256, and the outbox keeps the raw
token encrypted (Fernet, INVITATION_OUTBOX_KEY) only until the email is sent.

Invitations grant reviewer or auditor access only; administrators are made by an
existing administrator changing a role. Every step is written to the audit log.
"""

import hashlib
import logging
import os
import secrets
import smtplib
import ssl
import threading
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote, urlsplit

from api_app.accounts import EMAIL_PATTERN, AccountError, UserStore, check_password_rules, normalize_email
from audit.logger import AuditLogger, AuditWriteError
from db.connection import DatabaseUnavailable, acting_as
from db.sql import Sql

logger = logging.getLogger(__name__)

INVITABLE_ROLES = ("reviewer", "auditor")
INVITATION_LIFETIME = timedelta(hours=24)
MAX_INVITATIONS_PER_HOUR = 20  # per inviting administrator
MAX_SEND_ATTEMPTS = 8
MAX_BACKOFF_SECONDS = 3600
SEND_LEASE = timedelta(minutes=2)
OUTBOX_KEY_ENV = "INVITATION_OUTBOX_KEY"


class InvitationError(AccountError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _cipher():
    from cryptography.fernet import Fernet

    key = os.getenv(OUTBOX_KEY_ENV, "").strip()
    if not key:
        raise InvitationError(503, "invitations_not_configured",
                              "Invitation emails are not configured on this server (INVITATION_OUTBOX_KEY).")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as error:
        raise InvitationError(503, "invitations_not_configured",
                              "INVITATION_OUTBOX_KEY is not a valid key.") from error


def _status(row, now: datetime) -> str:
    if row["accepted_at"]:
        return "accepted"
    if row["revoked_at"]:
        return "revoked"
    if datetime.fromisoformat(row["expires_at"]) <= now:
        return "expired"
    return "pending"


def _public(row, now: datetime, email_status: str | None = None) -> dict[str, Any]:
    return {
        "invitation_id": row["id"],
        "email": row["email"],
        "display_name": row["display_name"],
        "role": row["role"],
        "status": _status(row, now),
        "email_status": email_status,
        "invited_by": row["invited_by_actor"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
    }


_INVITATION_COLUMNS = (
    "id, email, display_name, role, invited_by_actor, created_at, expires_at, accepted_at, revoked_at"
)


class InvitationService:
    def __init__(self, target: str, users: UserStore, audit_logger: AuditLogger):
        self.sql = Sql(target)
        self.users = users
        self.audit_logger = audit_logger

    def _audit(self, event_type: str, invitation_id: str, actor: str, payload: dict[str, Any]) -> None:
        try:
            self.audit_logger.log(event_type, f"invitation:{invitation_id}", actor, payload)
        except AuditWriteError as error:
            raise InvitationError(503, "audit_unavailable", "The audit log could not record this invitation event.") from error

    def _queue_email(self, db, invitation_id: str, email: str, display_name: str, token: str) -> None:
        encrypted = _cipher().encrypt(token.encode("utf-8")).decode("ascii")
        db.execute(
            "UPDATE invitation_email_outbox SET status = 'cancelled', encrypted_token = NULL, locked_until = NULL, "
            "last_error = 'superseded' WHERE invitation_id = ? AND status = 'pending'",
            (invitation_id,),
        )
        db.execute(
            "INSERT INTO invitation_email_outbox (id, invitation_id, recipient, display_name, encrypted_token) "
            "VALUES (?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), invitation_id, email, display_name, encrypted),
        )

    def _check_rate(self, db, actor: str, now: datetime) -> None:
        count = db.one(
            "SELECT COUNT(*) FROM user_invitations WHERE invited_by_actor = ? AND created_at >= ?",
            (actor, (now - timedelta(hours=1)).isoformat()),
        )[0]
        if count >= MAX_INVITATIONS_PER_HOUR:
            raise InvitationError(429, "invitation_limit", "Invitation limit reached; try again in an hour.")

    def create(self, email: str, display_name: str, role: str, actor: str) -> dict[str, Any]:
        email = normalize_email(email)
        display_name = display_name.strip()
        if not EMAIL_PATTERN.match(email):
            raise InvitationError(422, "invalid_email", "Enter a valid email address.")
        if role not in INVITABLE_ROLES:
            raise InvitationError(422, "invalid_role", "Invitations grant reviewer or auditor access only.")
        if not display_name or len(display_name) > 120:
            raise InvitationError(422, "invalid_display_name", "Enter a display name of 1 to 120 characters.")
        _cipher()  # refuse before writing anything when emails cannot be queued
        now = _now()
        token = secrets.token_urlsafe(32)
        invitation_id = str(uuid.uuid4())
        with self.sql.transaction() as db:
            db.advisory_lock("invitation:" + email)
            if db.one("SELECT 1 FROM users WHERE email = ?", (email,)) is not None:
                raise InvitationError(409, "email_taken", "An account with this email already exists.")
            pending = db.one(
                "SELECT id, expires_at FROM user_invitations WHERE email = ? AND accepted_at IS NULL AND revoked_at IS NULL",
                (email,),
            )
            if pending is not None and datetime.fromisoformat(pending["expires_at"]) > now:
                raise InvitationError(409, "invitation_pending", "An invitation is already pending for this email.")
            self._check_rate(db, actor, now)
            if pending is not None:  # expired: close it so the new one can be the open one
                db.execute("UPDATE user_invitations SET revoked_at = ? WHERE id = ?", (now.isoformat(), pending["id"]))
            inviter = db.one("SELECT user_id FROM users WHERE email = ?", (normalize_email(actor),))
            db.execute(
                "INSERT INTO user_invitations (id, email, display_name, role, token_hash, invited_by, invited_by_actor, "
                "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (invitation_id, email, display_name, role, _token_hash(token),
                 inviter["user_id"] if inviter else None, actor, now.isoformat(), (now + INVITATION_LIFETIME).isoformat()),
            )
            self._queue_email(db, invitation_id, email, display_name, token)
            row = db.one(f"SELECT {_INVITATION_COLUMNS} FROM user_invitations WHERE id = ?", (invitation_id,))
        self._audit("user_invited", invitation_id, actor, {"email": email, "role": role})
        return _public(row, now, "pending")

    def list(self) -> list[dict[str, Any]]:
        now = _now()
        rows = self.sql.query(
            f"SELECT {_INVITATION_COLUMNS}, (SELECT o.status FROM invitation_email_outbox o "
            "WHERE o.invitation_id = i.id ORDER BY o.created_at DESC LIMIT 1) AS email_status "
            "FROM user_invitations i ORDER BY created_at DESC"
        )
        return [_public(row, now, row["email_status"]) for row in rows]

    def _open(self, db, invitation_id: str):
        row = db.one(f"SELECT {_INVITATION_COLUMNS} FROM user_invitations WHERE id = ?", (invitation_id,))
        if row is None or row["accepted_at"] or row["revoked_at"]:
            raise InvitationError(404, "invitation_not_found", "This invitation is not open.")
        return row

    def resend(self, invitation_id: str, actor: str) -> dict[str, Any]:
        """A new link (the old one stops working) valid for another full period."""
        _cipher()
        now = _now()
        token = secrets.token_urlsafe(32)
        with self.sql.transaction() as db:
            db.advisory_lock("invitation-id:" + invitation_id)
            row = self._open(db, invitation_id)
            if db.one("SELECT 1 FROM users WHERE email = ?", (row["email"],)) is not None:
                raise InvitationError(409, "email_taken", "An account with this email already exists.")
            self._check_rate(db, actor, now)
            db.execute(
                "UPDATE user_invitations SET token_hash = ?, created_at = ?, expires_at = ?, invited_by_actor = ? WHERE id = ?",
                (_token_hash(token), now.isoformat(), (now + INVITATION_LIFETIME).isoformat(), actor, invitation_id),
            )
            self._queue_email(db, invitation_id, row["email"], row["display_name"], token)
            row = db.one(f"SELECT {_INVITATION_COLUMNS} FROM user_invitations WHERE id = ?", (invitation_id,))
        self._audit("user_invitation_resent", invitation_id, actor, {"email": row["email"], "role": row["role"]})
        return _public(row, now, "pending")

    def revoke(self, invitation_id: str, actor: str) -> dict[str, Any]:
        now = _now()
        with self.sql.transaction() as db:
            db.advisory_lock("invitation-id:" + invitation_id)
            row = self._open(db, invitation_id)
            db.execute("UPDATE user_invitations SET revoked_at = ? WHERE id = ?", (now.isoformat(), invitation_id))
            db.execute(
                "UPDATE invitation_email_outbox SET status = 'cancelled', encrypted_token = NULL, locked_until = NULL, "
                "last_error = 'revoked' WHERE invitation_id = ? AND status = 'pending'",
                (invitation_id,),
            )
            row = db.one(f"SELECT {_INVITATION_COLUMNS} FROM user_invitations WHERE id = ?", (invitation_id,))
        self._audit("user_invitation_revoked", invitation_id, actor, {"email": row["email"], "role": row["role"]})
        return _public(row, now)

    def accept(self, token: str, display_name: str, password: str) -> dict[str, Any]:
        with acting_as("system", "invitation-accept"):  # before sign-in (row-level security)
            return self._accept(token, display_name, password)

    def _accept(self, token: str, display_name: str, password: str) -> dict[str, Any]:
        """Create the account the invitation describes. Every invalid token gets the same answer."""
        check_password_rules(password)
        now = _now()
        invalid = InvitationError(400, "invitation_invalid", "This invitation link is invalid or has expired.")
        with self.sql.transaction() as db:
            row = db.one(
                f"SELECT {_INVITATION_COLUMNS} FROM user_invitations WHERE token_hash = ?", (_token_hash(token),)
            )
            if row is None or _status(row, now) != "pending":
                raise invalid
            db.advisory_lock("invitation-id:" + row["id"])
            user = self.users.create_user(row["email"], display_name.strip() or row["display_name"], row["role"],
                                          password, db=db)
            db.execute(
                "UPDATE user_invitations SET accepted_at = ?, accepted_user_id = ? WHERE id = ? AND accepted_at IS NULL",
                (now.isoformat(), user["user_id"], row["id"]),
            )
            if db.rowcount != 1:
                raise invalid
            db.execute(
                "UPDATE invitation_email_outbox SET status = 'cancelled', encrypted_token = NULL, locked_until = NULL, "
                "last_error = 'accepted' WHERE invitation_id = ? AND status = 'pending'",
                (row["id"],),
            )
        self._audit("user_invitation_accepted", row["id"], user["email"], {"user_id": user["user_id"], "role": user["role"]})
        return user


# ----------------------------------------------------------------- sending


def invitation_url(token: str) -> str:
    frontend_url = os.getenv("FRONTEND_BASE_URL", "").strip().rstrip("/")
    parsed = urlsplit(frontend_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise RuntimeError("FRONTEND_BASE_URL must be an absolute http(s) URL")
    if parsed.scheme != "https" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("FRONTEND_BASE_URL must use HTTPS except for local development")
    # In the fragment, so the token never reaches a server log or a Referer header.
    return f"{frontend_url}/accept-invitation#token={quote(token, safe='')}"


def send_invitation_email(recipient: str, display_name: str, token: str) -> None:
    host = os.getenv("SMTP_HOST", "").strip()
    sender = os.getenv("SMTP_FROM", "").strip()
    if not host or not sender:
        raise RuntimeError("SMTP_HOST and SMTP_FROM must be configured")
    message = EmailMessage()
    message["Subject"] = "Your ClaimGuard invitation"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        f"Hello {display_name},\n\n"
        "You have been invited to ClaimGuard. Use this one-time link within 24 hours "
        f"to set your password:\n\n{invitation_url(token)}\n\n"
        "If you were not expecting this invitation, you can ignore this email."
    )
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    port = int(os.getenv("SMTP_PORT", "587"))
    context = ssl.create_default_context()
    if os.getenv("SMTP_USE_SSL", "false").strip().lower() == "true":
        client = smtplib.SMTP_SSL(host, port, timeout=10, context=context)
    else:
        client = smtplib.SMTP(host, port, timeout=10)
    with client:
        if not isinstance(client, smtplib.SMTP_SSL):
            client.starttls(context=context)  # never send the link in clear text
        if username:
            client.login(username, password)
        client.send_message(message)


def send_invitation_emails(audit_log_path) -> bool:
    """The outbox worker runs in the real app (not in apps built for tests), unless disabled."""
    return audit_log_path is None and os.getenv("CLAIMGUARD_INVITATION_EMAILS", "true").strip().lower() != "false"


class InvitationOutboxWorker:
    """Sends queued invitation emails. Several API processes can run it: each claims rows
    with FOR UPDATE SKIP LOCKED and a short lease, so an email goes out once."""

    def __init__(self, target: str, interval: float = 5.0, sender=send_invitation_email):
        self.sql = Sql(target)
        self.interval = interval
        self.sender = sender
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def dispatch(self, batch_size: int = 10) -> int:
        now = _now()
        with self.sql.transaction() as db:
            jobs = db.execute(
                "SELECT o.id, o.invitation_id, o.recipient, o.display_name, o.encrypted_token, o.attempts "
                "FROM invitation_email_outbox o WHERE o.status = 'pending' AND o.available_at <= ? "
                "AND (o.locked_until IS NULL OR o.locked_until <= ?) ORDER BY o.available_at, o.created_at "
                "LIMIT ? FOR UPDATE SKIP LOCKED",
                (now.isoformat(), now.isoformat(), batch_size),
            )
            for job in jobs:
                db.execute(
                    "UPDATE invitation_email_outbox SET attempts = attempts + 1, locked_until = ? WHERE id = ?",
                    ((now + SEND_LEASE).isoformat(), job["id"]),
                )
        sent = 0
        for job in jobs:
            try:
                token = _cipher().decrypt(job["encrypted_token"].encode("ascii")).decode("utf-8")
            except Exception:
                self._finish(job, "failed", "token_unreadable")
                continue
            invitation = self.sql.query_one(
                "SELECT token_hash, expires_at, accepted_at, revoked_at FROM user_invitations WHERE id = ?",
                (job["invitation_id"],),
            )
            if (invitation is None or invitation["accepted_at"] or invitation["revoked_at"]
                    or datetime.fromisoformat(invitation["expires_at"]) <= _now()
                    or invitation["token_hash"] != _token_hash(token)):
                self._finish(job, "cancelled", "invitation_no_longer_valid")
                continue
            try:
                self.sender(job["recipient"], job["display_name"], token)
            except Exception:
                logger.warning("Invitation email could not be sent (outbox job %s)", job["id"])
                self._retry_later(job)
                continue
            self._finish(job, "sent", None)
            sent += 1
        return sent

    def _finish(self, job, status: str, error: str | None) -> None:
        with self.sql.transaction() as db:
            db.execute(
                "UPDATE invitation_email_outbox SET status = ?, encrypted_token = NULL, locked_until = NULL, "
                "last_error = ?, sent_at = ? WHERE id = ? AND status = 'pending'",
                (status, error, _now().isoformat() if status == "sent" else None, job["id"]),
            )

    def _retry_later(self, job) -> None:
        attempts = job["attempts"] + 1
        if attempts >= MAX_SEND_ATTEMPTS:
            self._finish(job, "failed", "delivery_failed")
            return
        backoff = min(30 * (2 ** (attempts - 1)), MAX_BACKOFF_SECONDS)
        with self.sql.transaction() as db:
            db.execute(
                "UPDATE invitation_email_outbox SET locked_until = NULL, last_error = 'delivery_failed', "
                "available_at = ? WHERE id = ? AND status = 'pending'",
                ((_now() + timedelta(seconds=backoff)).isoformat(), job["id"]),
            )

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.wait(self.interval):
                try:
                    with acting_as("system", "invitation-outbox"):
                        self.dispatch()
                except DatabaseUnavailable:
                    pass  # emails wait in the outbox until PostgreSQL is back
                except Exception:
                    logger.exception("Invitation outbox iteration failed")

        self._thread = threading.Thread(target=loop, name="invitation-outbox", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
