import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient


BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from src.api_app.main import create_app
from src.api_app.security import Principal  # noqa: E402
from src.rule_engine.engine_core import active_rules, config, load_jsonl
from tests import pg_support

ADMIN_TOKEN = "test-admin-token-0123456789"
REVIEW_TOKEN = "test-review-token-0123456789"
REVIEW_TOKEN_2 = "test-review-token-9876543210"


def isolated_backend(temp_dir: str) -> Path:
    """A copy of the rule files, so tests that change rules never touch the repository."""
    root = Path(temp_dir) / "backend"
    shutil.copytree(BACKEND_ROOT / "rules", root / "rules")
    shutil.copytree(BACKEND_ROOT / "schemas", root / "schemas")
    shutil.copytree(BACKEND_ROOT / "data" / "development", root / "data" / "development")
    return root


class ApiRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.claim = load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")[0]
        cls.bundle = load_jsonl(BACKEND_ROOT / "data" / "development" / "fhir_bundles.jsonl")[0]
        cls.rule_count = len(active_rules(config(BACKEND_ROOT)))

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.audit_path = Path(self.temp_dir.name) / "audit.jsonl"
        self.client = TestClient(create_app(audit_log_path=self.audit_path, auth_tokens={REVIEW_TOKEN: Principal("Reviewer One", "reviewer"), REVIEW_TOKEN_2: Principal("Reviewer Two", "reviewer")}, compatibility_mode=True))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def test_health_docs_and_legacy_frontend_routes(self):
        self.assertEqual(self.client.get("/api/v1/health").status_code, 200)
        # The interactive docs are for development only (security plan P4.4).
        self.assertEqual(self.client.get("/docs").status_code, 404)
        self.assertEqual(self.client.get("/openapi.json").status_code, 404)
        current = self.client.get("/api/datasets/development?limit=1")
        self.assertEqual(current.status_code, 200)
        self.assertEqual(len(current.json()["claims"]), 1)

    def test_claim_evaluation_records_minimized_audit_events(self):
        response = self.client.post("/api/v1/claims/evaluate", json={"claim": self.claim})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), self.rule_count)

        events = self.client.get("/api/v1/audit/events", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()
        self.assertEqual(events["total_count"], self.rule_count)
        self.assertNotIn("invoice_number", json.dumps(events))
        self.assertNotIn("patient_id", json.dumps(events))

    def test_config_changes_require_a_signed_in_administrator(self):
        root = isolated_backend(self.temp_dir.name)
        policies = json.loads((root / "rules" / "policies.json").read_text(encoding="utf-8"))

        with TestClient(
            create_app(backend_root=root, audit_log_path=root / "audit.jsonl", auth_tokens={
                ADMIN_TOKEN: Principal("test-admin", "administrator"), REVIEW_TOKEN: Principal("Reviewer One", "reviewer"),
            }, compatibility_mode=True)
        ) as client:
            # Even with the sign-in check relaxed for tests, an admin change needs an administrator's token.
            self.assertEqual(client.post("/api/v1/config/policies.json", json=policies).status_code, 401)
            wrong = {"Authorization": "Bearer not-the-token-at-all"}
            self.assertEqual(client.post("/api/v1/config/policies.json", json=policies, headers=wrong).status_code, 401)
            reviewer = {"Authorization": f"Bearer {REVIEW_TOKEN}"}
            self.assertEqual(client.post("/api/v1/config/policies.json", json=policies, headers=reviewer).status_code, 403)
            # The removed header token is not accepted any more.
            legacy = {"X-Admin-Token": ADMIN_TOKEN}
            self.assertEqual(client.post("/api/v1/config/policies.json", json=policies, headers=legacy).status_code, 401)
            good = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
            self.assertEqual(client.post("/api/v1/config/policies.json", json=policies, headers=good).status_code, 200)

    def test_rules_catalogue_is_read_only_through_config_routes(self):
        root = isolated_backend(self.temp_dir.name)
        with TestClient(
            create_app(backend_root=root, audit_log_path=root / "audit.jsonl", auth_tokens={ADMIN_TOKEN: Principal("test-admin", "administrator")}, compatibility_mode=True)
        ) as client:
            rules = client.get("/api/v1/config/rules.json").json()
            response = client.post(
                "/api/v1/config/rules.json", json=rules, headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
            )
            self.assertEqual(response.status_code, 409)

    def test_inactive_rules_are_not_evaluated(self):
        results = self.client.post("/api/v1/claims/evaluate", json={"claim": self.claim}).json()["results"]
        rule_ids = [result["rule_id"] for result in results]
        self.assertEqual(len(rule_ids), self.rule_count)
        self.assertNotIn("R017", rule_ids)

    def test_invalid_claim_returns_structured_422(self):
        response = self.client.post("/api/v1/claims/evaluate", json={"claim": {"claim_id": "bad"}})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "invalid_claim")

    def test_claim_schema_rejects_unrecognized_fields(self):
        claim = {**self.claim, "unrecognized": "value"}
        response = self.client.post("/api/v1/claims/evaluate", json={"claim": claim})
        self.assertEqual(response.status_code, 422)

    def test_batch_evaluation_returns_one_result_per_claim(self):
        response = self.client.post(
            "/api/v1/claims/evaluate/batch",
            json={"claims": [self.claim]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["evaluations"]), 1)
        self.assertEqual(
            len(response.json()["evaluations"][0]["results"]),
            self.rule_count,
        )

    def test_jsonl_ingestion_accepts_good_record_and_reports_bad_line(self):
        text = "\n".join([json.dumps(self.claim), "{broken"])
        response = self.client.post("/api/v1/ingest/jsonl", json={"text": text})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["claims"]), 1)
        self.assertEqual(response.json()["rejected"][0]["reason"], "PARSE_ERROR")

    def test_ingested_claims_are_readable_and_duplicate_upload_is_idempotent(self):
        text = json.dumps(self.claim)
        first = self.client.post("/api/v1/ingest/jsonl", json={"text": text})
        self.assertEqual(first.status_code, 200)
        batch = self.client.get("/api/v1/claims")
        self.assertEqual(batch.status_code, 200)
        self.assertEqual(batch.json()["batch_id"], first.json()["batch_id"])
        claim = self.client.get(f"/api/v1/claims/{self.claim['claim_id']}")
        self.assertEqual(claim.status_code, 200)
        self.assertEqual(claim.json()["claim"]["claim_id"], self.claim["claim_id"])

        second = self.client.post("/api/v1/ingest/jsonl", json={"text": text})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["batch_id"], first.json()["batch_id"])
        self.assertEqual(
            self.client.get("/api/v1/audit/events", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()["total_count"],
            self.rule_count,
        )

    def test_distinct_uploads_accumulate_in_ingested_claims(self):
        second_claim = json.loads(json.dumps(self.claim))
        second_claim["claim_id"] = "CG-SECOND-UPLOAD"
        second_claim["invoice_number"] = "INV-SECOND-UPLOAD"

        first = self.client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.claim)})
        second = self.client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(second_claim)})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        accumulated = self.client.get("/api/v1/claims").json()
        self.assertEqual(
            {claim["claim_id"] for claim in accumulated["claims"]},
            {self.claim["claim_id"], second_claim["claim_id"]},
        )
        self.assertEqual(
            self.client.get(f"/api/v1/claims/{second_claim['claim_id']}").json()["claim"]["claim_id"],
            second_claim["claim_id"],
        )

    def test_ingested_claims_come_in_pages_of_at_most_500(self):
        self.assertEqual(self.client.get("/api/v1/claims").status_code, 404)

        self.client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.claim)})
        page = self.client.get("/api/v1/claims?limit=500")
        self.assertEqual(page.status_code, 200)
        self.assertIsNone(page.json()["next_cursor"])
        self.assertEqual(page.json()["total_count"], 1)
        self.assertEqual(self.client.get("/api/v1/claims?limit=501").status_code, 422)

    def test_ingested_claims_survive_app_restart(self):
        text = json.dumps(self.claim)
        first = self.client.post("/api/v1/ingest/jsonl", json={"text": text})
        self.assertEqual(first.status_code, 200)
        self.client.__exit__(None, None, None)

        restarted_client = TestClient(create_app(audit_log_path=self.audit_path, compatibility_mode=True))
        with restarted_client:
            response = restarted_client.get("/api/v1/claims")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["claims"][0]["claim_id"], self.claim["claim_id"])

    def test_ingestion_runs_report_real_batches(self):
        response = self.client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.claim)})
        self.assertEqual(response.status_code, 200)
        runs = self.client.get("/api/v1/runs")
        self.assertEqual(runs.status_code, 200)
        self.assertEqual(runs.json()["runs"][0]["run_id"], response.json()["batch_id"])
        self.assertEqual(runs.json()["runs"][0]["source"], "JSONL")
    def test_csv_ingestion_rejects_claims_file_without_related_pack(self):
        response = self.client.post(
            "/api/v1/ingest/csv",
            json={"files": {"claims.csv": "claim_id\nAPI-TEST-001\n"}},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "invalid_csv_pack")
        self.assertEqual(
            response.json()["error"],
            "Missing CSV files: attachments.csv, authorizations.csv, coverage.csv, lines.csv",
        )

    def test_csv_pack_ingestion(self):
        csv_dir = BACKEND_ROOT / "data" / "development" / "csv"
        files = {
            f"{name}.csv": (csv_dir / f"{name}.csv").read_text(encoding="utf-8")
            for name in ("claims", "lines", "coverage", "authorizations", "attachments")
        }
        response = self.client.post("/api/v1/ingest/csv", json={"files": files})
        self.assertEqual(response.status_code, 200)
        self.assertGreater(len(response.json()["claims"]), 0)

    def test_fhir_ingestion_and_export(self):
        response = self.client.post("/api/v1/ingest/fhir", json={"text": json.dumps(self.bundle)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["claims"]), 1)

        exported = self.client.post("/api/v1/fhir/export", json={"claim": self.claim})
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.json()["resourceType"], "Bundle")

        validated = self.client.post("/api/v1/fhir/validate", json={"bundle": exported.json()})
        self.assertEqual(validated.status_code, 200)
        self.assertEqual(validated.json()["results"][0]["findings"], [])

    def test_fhir_validate_rejects_missing_or_ambiguous_input(self):
        self.assertEqual(self.client.post("/api/v1/fhir/validate", json={}).status_code, 422)
        self.assertEqual(self.client.post(
            "/api/v1/fhir/validate",
            json={"bundle": self.bundle, "text": json.dumps(self.bundle)},
        ).status_code, 422)

    def test_explanation_is_recomputed_and_audited(self):
        response = self.client.post(
            "/api/v1/explanations",
            json={"claim": self.claim, "rule_id": "R001", "provider": "mock"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["cited_rule_ids"], ["R001"])
        self.assertEqual(response.json()["provider"], "mock")
        self.assertEqual(self.client.get("/api/v1/audit/events", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()["total_count"], 1)

    def test_explanation_rejects_rule_outside_engine_catalogue(self):
        unknown = self.client.post(
            "/api/v1/explanations",
            json={"claim": self.claim, "rule_id": "R999", "provider": "mock"},
        )
        self.assertEqual(unknown.status_code, 404)
        malformed = self.client.post(
            "/api/v1/explanations",
            json={"claim": self.claim, "rule_id": "R1; DROP", "provider": "mock"},
        )
        self.assertEqual(malformed.status_code, 422)

    def test_explanation_of_inactive_rule_is_404_not_500(self):
        response = self.client.post(
            "/api/v1/explanations",
            json={"claim": self.claim, "rule_id": "R017", "provider": "mock"},
        )
        self.assertEqual(response.status_code, 404)

    def test_review_reason_is_hashed_not_returned(self):
        review = {
            "claim_id": "CG-TEST",
            "rule_id": "R001",
            "action": "confirm_issue",
            "reason": "source record checked",
            "created_at": "2026-09-29T12:00:00Z",
            "original_status": "FAIL",
        }
        response = self.client.post("/api/v1/reviews", json=review, headers={"Authorization": f"Bearer {REVIEW_TOKEN}"})
        self.assertEqual(response.status_code, 201)
        events = self.client.get("/api/v1/audit/events", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()
        self.assertNotIn("source record checked", json.dumps(events))
        self.assertTrue(events["events"][0]["payload"]["reason_recorded"])
        verification = self.client.get("/api/v1/audit/verify", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()
        self.assertEqual(verification["status"], "unavailable")
        self.assertTrue(verification["chain_valid"])

    def test_claim_decision_is_audited_and_reason_hashed(self):
        decision = {
            "decision": "approve",
            "reason": "all findings resolved",
            "created_at": "2026-09-29T12:00:00Z",
        }
        response = self.client.post("/api/v1/claims/CG-TEST/decision", json=decision, headers={"Authorization": f"Bearer {REVIEW_TOKEN}"})
        self.assertEqual(response.status_code, 201)
        reopened = self.client.post(
            "/api/v1/claims/CG-TEST/decision",
            json={**decision, "decision": "reopen", "reason": "approved by mistake"},
            headers={"X-Actor": "reviewer-2", "Authorization": f"Bearer {REVIEW_TOKEN_2}"},
        )
        self.assertEqual(reopened.status_code, 201)

        events = self.client.get("/api/v1/audit/events", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()["events"]
        self.assertEqual([e["payload"]["decision"] for e in events], ["reopen", "approve"])
        self.assertEqual(events[0]["actor"], "Reviewer Two")
        self.assertEqual(events[0]["claim_id"], "CG-TEST")
        self.assertTrue(events[0]["payload"]["reason_recorded"])
        self.assertNotIn("approved by mistake", json.dumps(events))
        self.assertEqual(self.client.get("/api/v1/audit/verify", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()["status"], "unavailable")

    def test_claim_decision_rejects_unknown_decision_and_blank_actor(self):
        decision = {
            "decision": "approve",
            "reason": "checked",
            "created_at": "2026-09-29T12:00:00Z",
        }
        bad = self.client.post("/api/v1/claims/CG-TEST/decision", json={**decision, "decision": "pay"})
        self.assertEqual(bad.status_code, 422)
        denied = self.client.post("/api/v1/claims/CG-TEST/decision", json=decision)
        self.assertEqual(denied.status_code, 401)
        authorized = self.client.post("/api/v1/claims/CG-TEST/decision", json=decision, headers={"X-Actor": "  ", "Authorization": f"Bearer {REVIEW_TOKEN}"})
        self.assertEqual(authorized.status_code, 201)
        event = self.client.get("/api/v1/audit/events", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()["events"][0]
        self.assertEqual(event["actor"], "Reviewer One")

    def test_quality_scores_the_engine_against_ground_truth(self):
        response = self.client.get("/api/v1/quality/development")
        self.assertEqual(response.status_code, 200)
        quality = response.json()
        overall = quality["overall"]
        self.assertGreater(overall["count"], 0)
        self.assertEqual(overall["tp"] + overall["fp"] + overall["fn"] + overall["tn"], overall["count"])
        self.assertTrue(set(quality["by_rule"]) <= {f"R{i:03}" for i in range(1, 16)})
        # Scoring is read-only: nothing is written to the audit trail.
        self.assertEqual(self.client.get("/api/v1/audit/events", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()["total_count"], 0)
        self.assertEqual(self.client.get("/api/v1/quality/nope").status_code, 404)

    def test_runs_report_order_rejections_and_invalid_statuses(self):
        good = self.client.post("/api/v1/ingest/jsonl", json={"text": json.dumps(self.claim)})
        self.assertEqual(good.status_code, 200)
        bad = self.client.post("/api/v1/ingest/jsonl", json={"text": "{not json"})
        self.assertIn(bad.status_code, (200, 422))
        runs = self.client.get("/api/v1/runs").json()["runs"]
        self.assertGreaterEqual(len(runs), 1)
        # Newest first, numbered in the order they happened.
        self.assertEqual([run["sequence"] for run in runs], list(range(len(runs), 0, -1)))
        for run in runs:
            self.assertEqual(sum(run["rejected_reasons"].values()), run["rejected_records"])
            self.assertEqual(run["invalid_results"], {})

    def test_audit_history_survives_app_restart(self):
        response = self.client.post("/api/v1/claims/evaluate", json={"claim": self.claim})
        self.assertEqual(response.status_code, 200)

        restarted_client = TestClient(create_app(audit_log_path=self.audit_path, auth_tokens={REVIEW_TOKEN: Principal("Reviewer One", "reviewer")}, compatibility_mode=True))
        with restarted_client:
            events = restarted_client.get("/api/v1/audit/events", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"})
            self.assertEqual(events.status_code, 200)
            self.assertEqual(
                events.json()["total_count"],
                self.rule_count,
            )
            self.assertEqual(restarted_client.get("/api/v1/audit/verify", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).json()["status"], "unavailable")

    def test_audit_endpoint_detects_tampered_history(self):
        self.client.post(
            "/api/v1/claims/evaluate",
            json={"claim": self.claim},
        )
        record = pg_support.audit_events(self.audit_path)[0]
        record["payload"]["status"] = "TAMPERED"
        pg_support.tamper_audit_event(self.audit_path, 0, record["payload"])

        verification = self.client.get("/api/v1/audit/verify", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"})
        self.assertEqual(verification.status_code, 200)
        self.assertFalse(verification.json()["valid"])
        self.assertEqual(verification.json()["first_broken_index"], 0)
        self.assertEqual(self.client.get("/api/v1/audit/events", headers={"Authorization": f"Bearer {REVIEW_TOKEN}"}).status_code, 200)

    def test_rejects_oversized_request(self):
        response = self.client.post("/api/v1/ingest/jsonl", content=b"x" * (5 * 1024 * 1024 + 1))
        self.assertEqual(response.status_code, 413)


if __name__ == "__main__":
    unittest.main()
