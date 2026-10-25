"""Shared helpers for the security regression tests (see README.md in this folder)."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api_app.main import create_app
from api_app.security import Principal

BACKEND_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_ROOT.parent
DEVELOPMENT = BACKEND_ROOT / "data" / "development"

TOKENS = {
    "admin": ("admin-token-for-security-tests-01", Principal("Admin One", "administrator")),
    "rev1": ("reviewer-one-token-security-tests", Principal("Reviewer One", "reviewer")),
    "rev2": ("reviewer-two-token-security-tests", Principal("Reviewer Two", "reviewer")),
    "auditor": ("auditor-token-for-security-tests", Principal("Auditor One", "auditor")),
}


def open_finding(reference: str, summary: str):
    """Marks a test that describes the secure behaviour a planned fix will bring.

    It fails today (an expected failure), and only through a failed assertion: any other error
    still fails the run. Once the fix lands the test passes, pytest reports it as an unexpected
    pass (strict), and the marker must be removed in the same change, so it becomes a plain
    regression test."""
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"{reference}: {summary}")


def closing_database(case: unittest.TestCase, folder: str) -> str:
    """A throwaway database for this test whose connection pool is closed when the test ends
    (otherwise every test's pool stays open and the server runs out of connections)."""
    from db.connection import database

    from tests import pg_support

    url = pg_support.database_for(folder)
    case.addCleanup(lambda: database(url).close())
    return url


def repo_path(relative: str) -> Path:
    """A file outside backend/. The Docker test image is built from backend/ alone, so tests that
    read the compose file or the frontend skip there and run in a full checkout (and in CI)."""
    path = REPO_ROOT / relative
    if not path.exists():
        raise unittest.SkipTest(f"{relative} is not in this checkout (the backend-only test image)")
    return path


def headers(who: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[who][0]}"}


def development_claims() -> list[dict]:
    return [json.loads(line) for line in (DEVELOPMENT / "claims.jsonl").read_text(encoding="utf-8").splitlines()]


def clean_claims() -> list[dict]:
    """Development claims every rule passes (or does not apply to), so a reviewer can approve them."""
    expected: dict[str, list[str]] = {}
    for line in (DEVELOPMENT / "expected_results.jsonl").read_text(encoding="utf-8").splitlines():
        result = json.loads(line)
        expected.setdefault(result["claim_id"], []).append(result["status"])
    return [
        claim for claim in development_claims()
        if all(status in ("PASS", "NOT_APPLICABLE") for status in expected.get(claim["claim_id"], ["MISSING"]))
    ]


def with_amounts_multiplied(claim: dict, factor: int) -> dict:
    changed = copy.deepcopy(claim)
    for line in changed["lines"]:
        line["unit_price"] = line["unit_price"] * factor
        line["net_amount"] = line["unit_price"] * line["quantity"]
    changed["total_amount"] = sum(line["net_amount"] for line in changed["lines"])
    return changed


def numbered_copies(claim: dict, count: int) -> list[dict]:
    copies = []
    for number in range(count):
        item = copy.deepcopy(claim)
        item["claim_id"] = f"CG-{number:012X}"
        item["invoice_number"] = f"INV-SEC-{number}"
        copies.append(item)
    return copies


class ApiTestCase(unittest.TestCase):
    """One app on its own throwaway database, with a token per role (break-glass tokens)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.audit_log_path = Path(self.temp_dir.name) / "audit.jsonl"
        self.app = create_app(
            audit_log_path=self.audit_log_path,
            auth_tokens={token: principal for token, principal in TOKENS.values()},
            compatibility_mode=False,
            load_models_from_environment=False,
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def ingest(self, claims: list[dict], who: str = "rev1"):
        text = "\n".join(json.dumps(claim) for claim in claims)
        return self.client.post("/api/v1/ingest/jsonl", json={"text": text}, headers=headers(who))

    def decide(self, claim_id: str, who: str, decision: str = "approve"):
        return self.client.post(
            f"/api/v1/claims/{claim_id}/workflow/decision", headers=headers(who),
            json={"decision": decision, "reason": "Security test decision.", "notes": ""},
        )

    def workflow_state(self, claim_id: str) -> str:
        return self.client.get(f"/api/v1/claims/{claim_id}/workflow", headers=headers("admin")).json()["workflow_state"]

    def stored_claim(self, claim_id: str) -> dict:
        return self.client.get(f"/api/v1/claims/{claim_id}", headers=headers("admin")).json()["claim"]
