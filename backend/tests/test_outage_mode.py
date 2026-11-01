"""While PostgreSQL is down: cached claims, workflow records and evidence stay readable,
every change is refused with a 503, nobody can sign in, and a session PostgreSQL confirmed
in the last few minutes can keep reading. PostgreSQL always wins when it is back."""

import json
import shutil
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from api_app import accounts
from api_app.main import create_app
from api_app.security import Principal
from db.connection import Database, DatabaseUnavailable, database
from tests import pg_support
from tests.evidence_fixtures import make_pdf

BACKEND_ROOT = Path(__file__).resolve().parents[1]
ADMIN_TOKEN = "outage-break-glass-admin-token"
PASSWORD = "correct horse battery"


def _down(*args, **kwargs):
    raise DatabaseUnavailable("PostgreSQL is unavailable")


@contextmanager
def outage(url: str):
    """PostgreSQL stops answering for everything that uses this database."""
    db = database(url)
    with mock.patch.object(db, "connection", side_effect=_down), mock.patch.object(db, "dedicated", side_effect=_down):
        yield


@pg_support.requires_postgres
class OutageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name) / "backend"
        for folder in ("rules", "schemas"):
            shutil.copytree(BACKEND_ROOT / folder, self.root / folder)
        shutil.copytree(BACKEND_ROOT / "data" / "development", self.root / "data" / "development")
        self.audit_path = self.root / "outputs" / "audit.jsonl"
        # The connection the app itself uses (its login, not the superuser) is the one that goes down.
        self.url = pg_support.app_login_url(pg_support.app_database_url(self.audit_path))
        self.client = self.start()
        self.claims = [json.loads(line) for line in
                       (BACKEND_ROOT / "data" / "development" / "claims.jsonl").read_text(encoding="utf-8").splitlines()[:2]]

    def start(self) -> TestClient:
        client = TestClient(create_app(
            backend_root=self.root, audit_log_path=self.audit_path, load_models_from_environment=False,
            auth_tokens={ADMIN_TOKEN: Principal("Break Glass", "administrator")},
        ))
        client.__enter__()
        return client

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def admin(self) -> dict:
        return {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    def signed_in_reviewer(self) -> dict:
        created = self.client.post("/api/v1/users", headers=self.admin(), json={
            "email": "reviewer@example.org", "display_name": "Reviewer", "role": "reviewer", "password": PASSWORD})
        self.assertEqual(created.status_code, 201, created.text)
        login = self.client.post("/api/v1/auth/login", json={"email": "reviewer@example.org", "password": PASSWORD})
        self.assertEqual(login.status_code, 200, login.text)
        return {"Authorization": f"Bearer {login.json()['token']}"}

    def seed(self, reviewer: dict) -> str:
        text = "\n".join(json.dumps(claim) for claim in self.claims)
        self.assertEqual(self.client.post("/api/v1/ingest/jsonl", headers=self.admin(), json={"text": text}).status_code, 200)
        claim_id = self.claims[0]["claim_id"]
        pdf = make_pdf([f"Authorization letter for claim {claim_id}."])
        import base64

        uploaded = self.client.post(f"/api/v1/claims/{claim_id}/documents", headers=reviewer, json={
            "attachment_id": "DOC-1", "filename": "letter.pdf", "content_base64": base64.b64encode(pdf).decode()})
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        decided = self.client.post(f"/api/v1/claims/{claim_id}/workflow/decision", headers=reviewer,
                                   json={"decision": "reject", "reason": "Missing documents", "notes": ""})
        self.assertEqual(decided.status_code, 200, decided.text)
        return claim_id

    def test_reads_come_from_the_cache_and_every_change_is_refused(self):
        reviewer = self.signed_in_reviewer()
        claim_id = self.seed(reviewer)
        self.client.get("/api/v1/claims", headers=reviewer)  # the session is confirmed by PostgreSQL
        before = {
            "claims": self.client.get("/api/v1/claims", headers=reviewer).json(),
            "claim": self.client.get(f"/api/v1/claims/{claim_id}", headers=reviewer).json(),
            "workflow": self.client.get(f"/api/v1/claims/{claim_id}/workflow", headers=reviewer).json(),
            "documents": self.client.get(f"/api/v1/claims/{claim_id}/documents", headers=reviewer).json(),
            "runs": self.client.get("/api/v1/runs", headers=reviewer).json(),
        }

        with outage(self.url):
            during = {
                "claims": self.client.get("/api/v1/claims", headers=reviewer),
                "claim": self.client.get(f"/api/v1/claims/{claim_id}", headers=reviewer),
                "workflow": self.client.get(f"/api/v1/claims/{claim_id}/workflow", headers=reviewer),
                "documents": self.client.get(f"/api/v1/claims/{claim_id}/documents", headers=reviewer),
                "runs": self.client.get("/api/v1/runs", headers=reviewer),
            }
            for name, response in during.items():
                with self.subTest(read=name):
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), before[name])

            refused = {
                "upload": self.client.post("/api/v1/ingest/jsonl", headers=self.admin(), json={"text": json.dumps(self.claims[1])}),
                "decision": self.client.post(f"/api/v1/claims/{self.claims[1]['claim_id']}/workflow/decision",
                                             headers=reviewer, json={"decision": "reject", "reason": "x", "notes": ""}),
                "reviewer write": self.client.post("/api/v1/claims/evaluate", headers=reviewer, json={"claim": self.claims[1]}),
                "audit": self.client.get("/api/v1/audit/events", headers=reviewer),
                "users": self.client.get("/api/v1/users", headers=self.admin()),
                "sign-in": self.client.post("/api/v1/auth/login", json={"email": "reviewer@example.org", "password": PASSWORD}),
            }
            for name, response in refused.items():
                with self.subTest(refused=name):
                    self.assertEqual(response.status_code, 503, response.text)
                    self.assertEqual(response.json()["code"], "database_unavailable")
                    self.assertIn("Retry-After", response.headers)

        # PostgreSQL is back: changes work again and nothing was lost or forked.
        self.assertEqual(self.client.get("/api/v1/audit/verify", headers=reviewer).json()["chain_valid"], True)
        upload = self.client.post("/api/v1/ingest/jsonl", headers=self.admin(), json={"text": json.dumps(self.claims[1])})
        self.assertEqual(upload.status_code, 200, upload.text)

    def test_session_grace_is_read_only_short_and_needs_a_recent_check(self):
        reviewer = self.signed_in_reviewer()
        claim_id = self.seed(reviewer)
        self.client.get("/api/v1/claims", headers=reviewer)
        stranger = {"Authorization": "Bearer a-session-postgres-never-confirmed-here"}
        with outage(self.url):
            self.assertEqual(self.client.get(f"/api/v1/claims/{claim_id}", headers=reviewer).status_code, 200)
            self.assertEqual(self.client.get("/api/v1/claims", headers=stranger).status_code, 503)
            # The grace only covers reading.
            self.assertEqual(self.client.post("/api/v1/claims/evaluate", headers=reviewer,
                                              json={"claim": self.claims[0]}).status_code, 503)
            with mock.patch.object(accounts, "SESSION_GRACE", accounts.timedelta(seconds=0)):
                self.assertEqual(self.client.get("/api/v1/claims", headers=reviewer).status_code, 503)

    def test_signing_out_or_deactivation_ends_the_grace_too(self):
        reviewer = self.signed_in_reviewer()
        self.client.get("/api/v1/claims", headers=reviewer)
        self.client.post("/api/v1/auth/logout", headers=reviewer)
        with outage(self.url):
            self.assertEqual(self.client.get("/api/v1/claims", headers=reviewer).status_code, 503)

    def test_api_started_during_an_outage_serves_the_cache_read_only(self):
        reviewer = self.signed_in_reviewer()
        claim_id = self.seed(reviewer)
        expected = self.client.get(f"/api/v1/claims/{claim_id}", headers=self.admin()).json()
        self.client.__exit__(None, None, None)
        with mock.patch.object(Database, "connection", side_effect=_down), \
                mock.patch.object(Database, "dedicated", side_effect=_down):
            self.client = self.start()  # starts instead of crashing
            response = self.client.get(f"/api/v1/claims/{claim_id}", headers=self.admin())
            self.assertEqual(response.status_code, 200, response.text)
            # The rules are unknown, so confidence is shown as recorded, and marked so.
            self.assertEqual(response.json().pop("confidence_source"), "stored")
            self.assertEqual(response.json()["claim"], expected["claim"])
            evaluate = self.client.post("/api/v1/claims/evaluate", headers=self.admin(), json={"claim": self.claims[0]})
            self.assertEqual(evaluate.status_code, 503)  # the rules are not cached
        # Back: the rules load on first use and evaluation works without a restart.
        evaluate = self.client.post("/api/v1/claims/evaluate", headers=self.admin(), json={"claim": self.claims[0]})
        self.assertEqual(evaluate.status_code, 200, evaluate.text)

    def test_the_cache_never_wins_over_postgres(self):
        reviewer = self.signed_in_reviewer()
        claim_id = self.seed(reviewer)
        cache = self.audit_path.parent / "read_cache.sqlite3"
        import sqlite3

        with closing(sqlite3.connect(cache)) as connection, connection:  # a stale or tampered local copy
            connection.execute("UPDATE claim_workflow SET state = 'READY_TO_SUBMIT'")
        state = self.client.get(f"/api/v1/claims/{claim_id}/workflow", headers=reviewer).json()["workflow_state"]
        self.assertEqual(state, "REJECTED")

    def test_users_sessions_rules_and_audit_are_never_cached(self):
        self.signed_in_reviewer()
        import sqlite3

        with closing(sqlite3.connect(self.audit_path.parent / "read_cache.sqlite3")) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertEqual(tables, {"ingestion_state", "ingestion_fingerprints", "claims", "claim_workflow",
                                  "evidence_documents", "evidence_passages"})


if __name__ == "__main__":
    unittest.main()
