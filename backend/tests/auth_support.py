import os
from datetime import datetime, timezone
from uuid import UUID

from fastapi.testclient import TestClient

from auth.deps import create_access_token
from db.models import User, UserRole
from db.session import get_db


TEST_USER_ID = UUID("1bbfa8d7-a839-4673-a645-290256ad5401")
os.environ.setdefault("JWT_SECRET", "test-only-secret-that-is-at-least-32-bytes")


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def all(self):
        if isinstance(self.value, User):
            return [(self.value.id, self.value.display_name, self.value.role)]
        return []


class FakeSession:
    def __init__(self, user: User):
        self.user = user
        self.commits = 0
        self.rollbacks = 0

    def get(self, model, user_id):
        if model is User and user_id == self.user.id:
            return self.user
        return None

    def execute(self, statement):
        return FakeResult(self.user)

    def commit(self):
        self.commits += 1

    def flush(self):
        return None

    def rollback(self):
        self.rollbacks += 1


def authenticated_test_client(app, role: UserRole = UserRole.reviewer):
    user = User(
        id=TEST_USER_ID,
        email="reviewer@example.test",
        display_name="Test Reviewer",
        password_hash="",
        role=role,
        is_active=True,
        email_verified=True,
        failed_logins=0,
        created_at=datetime.now(timezone.utc),
    )
    db = FakeSession(user)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(
        app,
        headers={"Authorization": f"Bearer {create_access_token(user.id)}"},
    )
    return client, db, user
