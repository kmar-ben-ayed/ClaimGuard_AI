from datetime import datetime, timedelta, timezone
import hashlib
import os
import secrets
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import jwt
from argon2 import PasswordHasher

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))
from api_app.main import create_app
from auth.deps import ALGORITHM, create_access_token
from db.models import UserRole
from api_app.services import IngestionStore
from rule_engine.engine_core import load_jsonl
from tests.auth_support import authenticated_test_client


def load_test_dataset_claims(split, limit):
    claims = load_jsonl(BACKEND_ROOT / "data" / split / "claims.jsonl")
    return claims[:limit] if limit is not None else claims


def make_client():
    temp_dir = tempfile.TemporaryDirectory()
    app = create_app(
        audit_log_path=Path(temp_dir.name) / "audit.jsonl",
        audit_store_mode="files",
        ingestion_store=IngestionStore(Path(temp_dir.name) / "ingestion.sqlite3"),
        dataset_claims_loader=load_test_dataset_claims,
    )
    client, db, user = authenticated_test_client(app)
    client.__enter__()
    return temp_dir, client, db, user


def test_auth_route_role_matrix_and_public_health():
    temp_dir, client, db, user = make_client()
    try:
        client.headers.pop("Authorization")
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/datasets/development?limit=1").status_code == 401
        client.headers["Authorization"] = f"Bearer {create_access_token(user.id)}"

        for role in UserRole:
            user.role = role
            assert client.get("/api/v1/datasets/development?limit=1").status_code == 200
            assert client.get("/api/v1/audit/events").status_code == 200
            response = client.post(
                "/api/v1/reviews/opened",
                headers={"X-Actor": "spoofed-header"},
                json={
                    "claim_id": "AUTH-TEST",
                    "actor": "spoofed-body",
                    "visit_id": f"visit-{role.value}",
                    "opened_at": "2026-10-01T12:00:00Z",
                },
            )
            assert response.status_code == (403 if role is UserRole.auditor else 201)

        latest = client.get("/api/v1/audit/events").json()["events"][0]
        assert latest["actor"] == str(user.id)
        assert latest["actor_name"] == f"{user.display_name} ({user.role.value})"
        current_account = client.get("/api/v1/auth/me")
        assert current_account.status_code == 200
        assert current_account.json() == {
            "id": str(user.id),
            "display_name": user.display_name,
            "email": user.email,
            "role": user.role.value,
            "created_at": user.created_at.isoformat(),
        }
    finally:
        client.__exit__(None, None, None)
        temp_dir.cleanup()


def test_invalid_or_expired_bearer_tokens_are_rejected():
    temp_dir, client, db, user = make_client()
    try:
        client.headers["Authorization"] = "Bearer not-a-jwt"
        assert client.get("/api/v1/audit/events").status_code == 401

        expired = jwt.encode(
            {
                "sub": str(user.id),
                "iat": datetime.now(timezone.utc) - timedelta(minutes=30),
                "exp": datetime.now(timezone.utc) - timedelta(minutes=15),
            },
            os.environ["JWT_SECRET"],
            algorithm=ALGORITHM,
        )
        client.headers["Authorization"] = f"Bearer {expired}"
        assert client.get("/api/v1/audit/events").status_code == 401
    finally:
        client.__exit__(None, None, None)
        temp_dir.cleanup()


def test_login_issues_short_lived_token_and_locks_after_failed_attempts():
    temp_dir, client, db, user = make_client()
    try:
        user.password_hash = PasswordHasher().hash("correct horse battery")
        client.headers.pop("Authorization")

        success = client.post(
            "/api/v1/auth/login",
            data={"username": user.email, "password": "correct horse battery"},
        )
        assert success.status_code == 200
        assert success.json()["token_type"] == "bearer"
        assert success.json()["expires_in"] == 900
        assert user.failed_logins == 0
        assert user.last_login_at is not None

        for _ in range(4):
            failure = client.post(
                "/api/v1/auth/login",
                data={"username": user.email, "password": "wrong password"},
            )
            assert failure.status_code == 401
        locked = client.post(
            "/api/v1/auth/login",
            data={"username": user.email, "password": "wrong password"},
        )
        assert locked.status_code == 429
        assert user.failed_logins == 5
        assert user.locked_until is not None

        still_locked = client.post(
            "/api/v1/auth/login",
            data={"username": user.email, "password": "correct horse battery"},
        )
        assert still_locked.status_code == 429
    finally:
        client.__exit__(None, None, None)
        temp_dir.cleanup()


def test_disabled_user_token_is_rejected():
    temp_dir, client, db, user = make_client()
    try:
        user.is_active = False
        client.headers["Authorization"] = f"Bearer {create_access_token(user.id)}"
        assert client.get("/api/v1/audit/events").status_code == 401
    finally:
        client.__exit__(None, None, None)
        temp_dir.cleanup()


def test_admin_can_invite_reviewer_without_exposing_token(monkeypatch):
    import auth.routes as auth_routes

    temp_dir, client, db, admin = make_client()
    try:
        admin.role = UserRole.admin
        scalar_results = iter((None, None, 0))
        db.scalar = lambda _statement: next(scalar_results)
        db.added = []
        db.add = db.added.append
        queued = []
        monkeypatch.setattr(
            auth_routes,
            "enqueue_invitation_email",
            lambda session, invitation_id, email, display_name, token: queued.append(
                (invitation_id, email, display_name, token)
            ),
        )
        response = client.post(
            "/api/v1/auth/invitations",
            json={
                "email": "  New.Reviewer@Example.Test ",
                "display_name": "  New Reviewer  ",
            },
        )

        assert response.status_code == 201, response.text
        assert response.json()["email"] == "new.reviewer@example.test"
        assert response.json()["display_name"] == "New Reviewer"
        assert response.json()["role"] == "reviewer"
        assert response.json()["status"] == "pending"
        assert len(db.added) == 1
        assert len(queued) == 1
        assert db.added[0].email == queued[0][1]
        assert db.added[0].token_hash == hashlib.sha256(
            queued[0][3].encode("utf-8")
        ).hexdigest()
        assert queued[0][3] not in response.text
        assert db.commits == 1
    finally:
        client.__exit__(None, None, None)
        temp_dir.cleanup()


def test_reviewer_cannot_invite_and_admin_role_is_not_invitable(monkeypatch):
    temp_dir, client, db, admin = make_client()
    try:
        denied = client.post(
            "/api/v1/auth/invitations",
            json={
                "email": "new@example.test",
                "display_name": "New User",
            },
        )
        assert denied.status_code == 403

        admin.role = UserRole.admin
        invalid_role = client.post(
            "/api/v1/auth/invitations",
            json={
                "email": "new@example.test",
                "display_name": "New User",
                "role": "admin",
            },
        )
        assert invalid_role.status_code == 422
    finally:
        client.__exit__(None, None, None)
        temp_dir.cleanup()


def test_unverified_user_cannot_sign_in():
    temp_dir, client, db, user = make_client()
    try:
        user.email_verified = False
        user.password_hash = PasswordHasher().hash("correct horse battery")
        client.headers.pop("Authorization")
        response = client.post(
            "/api/v1/auth/login",
            data={"username": user.email, "password": "correct horse battery"},
        )
        assert response.status_code == 403
        assert response.json()["error"] == "Accept your ClaimGuard invitation before signing in"
    finally:
        client.__exit__(None, None, None)
        temp_dir.cleanup()


def test_accept_invitation_activates_reviewer_with_chosen_password():
    from db.models import UserInvitation

    temp_dir, client, db, admin = make_client()
    try:
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        invitation = UserInvitation(
            id=uuid4(),
            email="invitee@example.test",
            display_name="Invited Reviewer",
            role=UserRole.reviewer,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            invited_by=admin.id,
            created_at=now,
            expires_at=now + timedelta(hours=1),
            accepted_at=None,
            revoked_at=None,
        )
        results = iter((invitation, None))
        db.scalar = lambda _statement: next(results)
        db.added = []
        db.add = db.added.append
        response = client.post(
            "/api/v1/auth/invitations/accept",
            json={
                "token": token,
                "display_name": "My chosen display name",
                "password": "user chosen password",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"status": "accepted"}
        new_user = db.added[0]
        assert new_user.email == "invitee@example.test"
        assert new_user.display_name == "My chosen display name"
        assert new_user.role is UserRole.reviewer
        assert new_user.email_verified is True
        assert PasswordHasher().verify(new_user.password_hash, "user chosen password")
        assert invitation.accepted_at is not None
        assert invitation.accepted_user_id == new_user.id
        latest_event = client.get("/api/v1/audit/events").json()["events"][0]
        assert latest_event["event_type"] == "user_invitation_accepted"
        assert latest_event["actor"] == str(new_user.id)
    finally:
        client.__exit__(None, None, None)
        temp_dir.cleanup()


def test_invitation_email_uses_fragment_token_and_tls(monkeypatch):
    import smtplib

    from auth.invitations import send_invitation_email

    captured = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            captured["connection"] = (host, port, timeout)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def ehlo(self):
            return None

        def starttls(self, context):
            captured["tls"] = context

        def send_message(self, message):
            captured["message"] = message

    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_FROM", "noreply@example.test")
    monkeypatch.setenv("SMTP_USERNAME", "")
    monkeypatch.setenv("SMTP_PASSWORD", "")
    monkeypatch.setenv("SMTP_USE_SSL", "false")
    monkeypatch.setenv("FRONTEND_BASE_URL", "https://claimguard.example.test")
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    send_invitation_email("reviewer@example.test", "Test Reviewer", "one-time-secret")

    assert captured["connection"] == ("smtp.example.test", 587, 10)
    assert captured["tls"] is not None
    body = captured["message"].get_content()
    assert "https://claimguard.example.test/accept-invitation#token=one-time-secret" in body
    assert "To: reviewer@example.test" in captured["message"].as_string()
