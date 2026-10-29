"""Blobby's welcome tour (docs/ONBOARDING.md): which tour version the signed-in account finished.

    GET  /api/v1/me/onboarding   the tour version this account last finished or skipped (or none)
    POST /api/v1/me/onboarding   record that it finished or skipped a tour version

Only for a signed-in account, and only its own row: the account comes from the session, never
from the request, and row-level security refuses anyone else's. The tour itself and its steps
live in the web app; the server keeps one number per account, so the tour shows once on any
device and again when its version goes up. Finishing or skipping is written to the audit log
first (audit before apply).
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import Field

from api_app.schemas import StrictModel
from api_app.security import bearer_token, require_role
from api_app.services import ApiProblem
from audit.logger import AuditWriteError
from db.sql import Sql

router = APIRouter(prefix="/api/v1", tags=["onboarding"])

ONBOARDING_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_onboarding (
  user_id TEXT PRIMARY KEY, tour_version INTEGER NOT NULL, outcome TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
"""


class OnboardingRequest(StrictModel):
    tour_version: int = Field(ge=1, le=1000)
    outcome: Literal["completed", "skipped"]


class OnboardingStore:
    def __init__(self, target):
        self.sql = Sql(target)
        self.sql.create_sqlite_tables(ONBOARDING_SQLITE_SCHEMA)

    def get(self, user_id: str) -> dict[str, Any] | None:
        row = self.sql.query_one("SELECT tour_version, outcome, updated_at FROM user_onboarding WHERE user_id = ?",
                                 (user_id,))
        return None if row is None else {"tour_version": row[0], "outcome": row[1], "updated_at": row[2]}

    def record(self, user_id: str, tour_version: int, outcome: str) -> dict[str, Any]:
        with self.sql.transaction() as db:
            db.execute(
                "INSERT INTO user_onboarding (user_id, tour_version, outcome) VALUES (?, ?, ?) "
                "ON CONFLICT (user_id) DO UPDATE SET tour_version = excluded.tour_version, "
                "outcome = excluded.outcome, updated_at = CURRENT_TIMESTAMP",
                (user_id, tour_version, outcome),
            )
        return self.get(user_id) or {"tour_version": tour_version, "outcome": outcome}


def _account(request: Request) -> dict[str, Any]:
    """The signed-in account; a server access token has none, and no tour to remember."""
    require_role(request, "auditor", "reviewer", "administrator")
    token = bearer_token(request)
    store = getattr(request.app.state, "user_store", None)
    user = store.user_for_session(token) if token and store is not None else None
    if user is None:
        raise ApiProblem(403, "account_required", "The welcome tour is remembered for signed-in accounts only.")
    return user


def _store(request: Request) -> OnboardingStore:
    store = getattr(request.app.state, "onboarding", None)
    if store is None:
        raise ApiProblem(503, "onboarding_unavailable", "The welcome tour status is not available.")
    return store


@router.get("/me/onboarding")
def onboarding_status(request: Request):
    user = _account(request)
    return {"role": user["role"], "last": _store(request).get(user["user_id"])}


@router.post("/me/onboarding")
def record_onboarding(payload: OnboardingRequest, request: Request):
    user = _account(request)
    try:
        request.app.state.audit_service.logger.log(
            "onboarding_tour_finished", "account", user["email"],
            {"tour_version": payload.tour_version, "outcome": payload.outcome})
    except AuditWriteError as error:
        raise ApiProblem(503, "audit_unavailable", "Could not safely record the tour") from error
    return {"role": user["role"], "last": _store(request).record(user["user_id"], payload.tour_version, payload.outcome)}
