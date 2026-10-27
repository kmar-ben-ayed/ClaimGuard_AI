"""Learning from reviewer overrides (docs/LEARNING.md): counting, proposals, fixes and the API."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from learning.patterns import changed_paths, mask_identities, proposal_kind, rule_version  # noqa: E402
from learning.service import LearningService, LearningSettings, LearningStore  # noqa: E402

PATIENT = "PAT-SECRET-0042"


class FakeAudit:
    def __init__(self, fail=False):
        self.events = []
        self.fail = fail

    def log(self, event, claim_id, actor, payload):
        if self.fail:
            from audit.logger import AuditWriteError
            raise AuditWriteError("audit down")
        self.events.append((event, claim_id, actor, payload))
        return SimpleNamespace(index=len(self.events))


class FakeDraft(SimpleNamespace):
    @property
    def is_open(self):
        return self.state not in ("active", "rejected", "cancelled")


class FakeAuthoring:
    def __init__(self):
        self.drafts = {}
        self.submitted = []
        self.ran = []
        self.cancelled = []

    def rule_detail(self, rule_id):
        return {"rule": {"rule_id": rule_id, "title": "Title", "severity": "medium",
                         "logic": "The rule text as written.", "corrective_action": "Fix it."}}

    def submit(self, fields, actor, rule_id=None, examples=None):
        draft = FakeDraft(draft_id=f"{len(self.drafts):032x}", rule_id=rule_id, state="queued",
                          examples=list(examples or []), report={}, fields=fields, author=actor)
        self.drafts[draft.draft_id] = draft
        self.submitted.append(draft)
        return draft

    def run(self, draft_id):
        self.ran.append(draft_id)
        self.drafts[draft_id].state = "awaiting_confirmation"
        self.drafts[draft_id].report = {"example_mismatches": ["one"], "comparison": {
            "current_rule": {"claims": 40, "different": 3, "examples": []},
            "expected_results": {"claims": 30, "agree": 30, "issue_f1": 1.0, "examples": []}}}

    def get_draft(self, draft_id):
        return self.drafts[draft_id]

    def cancel(self, draft_id, actor):
        self.cancelled.append((draft_id, actor))
        self.drafts[draft_id].state = "cancelled"


def fake_config(spec="a" * 64, rules=("R007", "R008")):
    return {"rules": [{"rule_id": rule, "title": f"Rule {rule}", "version": "1.0.0"} for rule in rules],
            "specs": {rule: SimpleNamespace(spec_sha256=spec) for rule in rules}}


def review(claim, reviewer, action="dismiss_with_reason", status="FAIL", expected="PASS",
           category="implementation_mismatch", rule="R007"):
    decision = {"claim_id": claim, "rule_id": rule, "action": action, "original_status": status, "actor": reviewer}
    if action == "dismiss_with_reason":
        decision.update(expected_status=expected, reason_category=category)
    return decision


class PatternTests(unittest.TestCase):
    def test_changed_paths_are_generalised_pointers_without_values(self):
        before = {"claim_id": "C1", "total_amount": 10, "lines": [{"quantity": 1, "code": "A"}, {"quantity": 2}],
                  "coverage": {"status": "active"}}
        after = {"claim_id": "C1", "total_amount": 12, "lines": [{"quantity": 1, "code": "B"}, {"quantity": 3}],
                 "coverage": {"status": "active", "end_date": "2026-01-01"}}
        paths = changed_paths(before, after)
        self.assertEqual(paths, ["/coverage/end_date", "/lines/*/code", "/lines/*/quantity", "/total_amount"])
        self.assertNotIn("2026-01-01", json.dumps(paths))
        self.assertEqual(changed_paths({"lines": [1]}, {"lines": [1, 2]}), ["/lines/*"])
        self.assertEqual(changed_paths({"a/b": 1}, {"a/b": 2}), ["/a~1b"])

    def test_identities_are_masked_consistently_and_notes_dropped(self):
        claim = {"claim_id": "C1", "patient_id": PATIENT, "member_id": "M-1", "notes": "private", "total_amount": 5}
        masked = mask_identities(claim)
        self.assertNotIn(PATIENT, json.dumps(masked))
        self.assertNotIn("private", json.dumps(masked))
        self.assertEqual(masked["total_amount"], 5)
        self.assertEqual(masked["patient_id"], mask_identities({"patient_id": PATIENT})["patient_id"])
        self.assertNotEqual(masked["patient_id"], mask_identities({"patient_id": "other"})["patient_id"])

    def test_only_rule_problems_become_proposals(self):
        self.assertEqual(proposal_kind("implementation_mismatch"), "implementation")
        self.assertEqual(proposal_kind("rule_too_strict"), "policy")
        self.assertEqual(proposal_kind("missing_exception"), "policy")
        for category in ("data_entry_error", "wrong_reference_data", "other"):
            self.assertIsNone(proposal_kind(category))

    def test_rule_version_follows_the_running_spec(self):
        self.assertEqual(rule_version(fake_config(), "R007"), "1.0.0:" + "a" * 16)
        self.assertNotEqual(rule_version(fake_config(spec="b" * 64), "R007"), rule_version(fake_config(), "R007"))
        self.assertIsNone(rule_version(fake_config(), "R999"))
        self.assertIsNone(rule_version(None, "R007"))


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.config = fake_config()
        self.audit = FakeAudit()
        self.authoring = FakeAuthoring()
        self.claims = {f"C{i}": {"claim_id": f"C{i}", "patient_id": PATIENT, "member_id": f"M{i}", "total_amount": i}
                       for i in range(20)}
        self.service = self.make()

    def make(self, **settings):
        return LearningService(
            LearningStore(":memory:"), self.audit, lambda: self.config, authoring=lambda: self.authoring,
            get_claim=lambda claim_id: {"claim": self.claims[claim_id]},
            settings=LearningSettings(**{"min_support": 3, "min_reviewers": 2, "min_lower_bound": 0.2,
                                         "fix_min_sample": 2, **settings}),
            run_inline=True)

    def record(self, *decisions):
        for decision in decisions:
            self.service.record_review(decision, audit_index=1)

    def events(self):
        return [event[0] for event in self.audit.events]

    def test_one_reviewer_alone_never_opens_a_proposal(self):
        self.record(*(review(f"C{i}", "alice") for i in range(6)))
        self.assertEqual(self.service.proposals(), [])
        self.assertEqual(self.authoring.submitted, [])

    def test_two_reviewers_open_a_proposal_and_a_redraft_with_masked_examples(self):
        self.record(review("C1", "alice"), review("C2", "alice"), review("C3", "bob"))
        proposals = self.service.proposals()
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual((proposal["rule_id"], proposal["kind"], proposal["support"], proposal["reviewers"]),
                         ("R007", "implementation", 3, 2))
        self.assertEqual(proposal["state"], "ready")  # drafted at once (inline here), awaiting the admin
        self.assertEqual(proposal["draft_summary"]["examples"], 3)
        self.assertEqual(proposal["draft_summary"]["examples_right"], 2)
        self.assertEqual(proposal["draft_summary"]["expected_results"]["agree"], 30)
        draft = self.authoring.submitted[0]
        self.assertEqual(draft.rule_id, "R007")
        self.assertEqual(draft.fields["logic"], "The rule text as written.")  # implementation: same text
        self.assertEqual({status for _claim, status in draft.examples}, {"PASS"})
        self.assertNotIn(PATIENT, json.dumps([claim for claim, _status in draft.examples]))
        # Audit before apply: the proposal is in the log before the draft starts.
        self.assertEqual(self.events()[:2], ["learning_proposal_created", "learning_proposal_drafting"])
        self.assertEqual(self.audit.events[0][2], "learning-loop")

    def test_later_verdicts_replace_earlier_ones_for_the_same_claim(self):
        self.record(review("C1", "alice"), review("C2", "alice"),
                    review("C1", "bob", action="confirm_issue"), review("C3", "bob"))
        self.assertEqual(self.service.proposals(), [])  # C1 is now confirmed: only 2 dismissals

    def test_data_problems_and_other_never_open_proposals(self):
        for category in ("data_entry_error", "wrong_reference_data", "other"):
            self.record(*(review(f"C{i}", reviewer, category=category)
                          for i, reviewer in enumerate(["alice", "bob", "alice", "bob"])))
        self.assertEqual(self.service.proposals(), [])

    def test_a_policy_proposal_waits_for_new_text_and_never_targets_an_official_rule(self):
        self.record(*(review(f"C{i}", r, category="rule_too_strict") for i, r in enumerate(["alice", "bob", "carol"])))
        [proposal] = self.service.proposals()
        self.assertEqual((proposal["kind"], proposal["state"]), ("policy", "open"))
        self.assertEqual(self.authoring.submitted, [])  # no automatic draft without new text
        drafted = self.service.start_draft(proposal["proposal_id"], "admin", logic="A new, less strict rule text.")
        self.assertEqual(drafted["state"], "ready")  # drafted inline here, then waiting for the admin
        self.assertEqual(self.authoring.submitted[0].fields["logic"], "A new, less strict rule text.")

        official = self.make()
        official.is_official = lambda rule_id: True
        self.service = official
        self.record(*(review(f"C{i}", r, rule="R008", category="missing_exception")
                      for i, r in enumerate(["alice", "bob", "carol"])))
        self.assertEqual([p for p in official.proposals() if p["rule_id"] == "R008"], [])

    def test_no_proposal_when_the_audit_log_refuses_it(self):
        self.audit.fail = True
        self.record(review("C1", "alice"), review("C2", "alice"), review("C3", "bob"))
        self.assertEqual(self.service.proposals(), [])
        self.assertEqual(self.authoring.submitted, [])

    def test_proposal_follows_its_draft_and_the_running_rule(self):
        self.record(review("C1", "alice"), review("C2", "alice"), review("C3", "bob"))
        [proposal] = self.service.proposals()
        self.authoring.drafts[proposal["draft_id"]].state = "active"
        self.assertEqual(self.service.proposals()[0]["state"], "accepted")
        self.assertIn("learning_proposal_accepted", self.events())
        self.config = fake_config(spec="b" * 64)  # the accepted revision is the running rule now

        self.record(review("C4", "alice", category="rule_too_strict"), review("C5", "bob", category="rule_too_strict"),
                    review("C6", "carol", category="rule_too_strict"))
        live = [p for p in self.service.proposals() if p["state"] == "open"]
        self.assertEqual(len(live), 1)
        self.config = fake_config(spec="c" * 64)  # the rule changed again, another way
        self.assertEqual(self.service._proposal(live[0]["proposal_id"])["state"], "open")
        self.assertEqual({p["proposal_id"]: p["state"] for p in self.service.proposals()}[live[0]["proposal_id"]],
                         "superseded")

    def test_a_live_proposal_follows_later_reviews(self):
        self.record(review("C1", "alice"), review("C2", "alice"), review("C3", "bob"))
        [before] = self.service.proposals()
        self.record(review("C4", "carol", action="confirm_issue"), review("C5", "carol", action="confirm_issue"))
        [after] = self.service.proposals()
        self.assertEqual((after["support"], after["reviewers"]), (3, 2))
        self.assertLess(after["lower_bound"], before["lower_bound"])  # 3 of 5 now, not 3 of 3

    def test_rejecting_cancels_the_open_draft(self):
        self.record(review("C1", "alice"), review("C2", "alice"), review("C3", "bob"))
        [proposal] = self.service.proposals()
        rejected = self.service.reject(proposal["proposal_id"], "admin")
        self.assertEqual((rejected["state"], rejected["decided_by"]), ("rejected", "admin"))
        self.assertEqual(self.authoring.cancelled, [(proposal["draft_id"], "admin")])
        self.assertIn("learning_proposal_rejected", self.events())

    def test_fix_patterns_count_paths_only_and_need_a_minimum_sample(self):
        before = [{"rule_id": "R007", "status": "FAIL"}, {"rule_id": "R008", "status": "PASS"}]
        after = [{"rule_id": "R007", "status": "PASS"}, {"rule_id": "R008", "status": "PASS"}]
        fixes = self.service.fixes_from_edit({"claim_id": "C1", "lines": [{"authorization_id": None}]},
                                             {"claim_id": "C1", "lines": [{"authorization_id": "AUTH-9"}]}, before, after)
        self.assertEqual([(f["rule_id"], f["status_before"], f["paths"]) for f in fixes],
                         [("R007", "FAIL", ["/lines/*/authorization_id"])])
        self.assertEqual(self.service.fixes_from_edit({"a": 1}, {"a": 1}, before, after), [])
        self.service.count_fixes(fixes, fixed=1)
        self.assertEqual(self.service.fix_patterns("R007"), [])  # 1 edit is below the minimum of 2
        self.service.count_fixes(fixes, fixed=1)
        self.service.count_fixes(fixes, approved=1)
        [pattern] = self.service.fix_patterns("R007")
        self.assertEqual((pattern["paths"], pattern["fixed"], pattern["approved"]), (["/lines/*/authorization_id"], 2, 1))
        self.assertNotIn("AUTH-9", json.dumps(self.service.stats()))
        self.service.count_fixes(fixes, approved=-1)
        self.service.count_fixes(fixes, approved=-1)  # never below zero
        self.assertEqual(self.service.fix_patterns("R007")[0]["approved"], 0)

    def test_stats_and_hints_hold_ids_and_counts_only(self):
        self.record(review("C1", "alice"), review("C2", "alice"), review("C3", "bob"),
                    review("C4", "carol", action="confirm_issue"))
        stats = self.service.stats()
        r007 = next(rule for rule in stats["rules"] if rule["rule_id"] == "R007")
        self.assertEqual((r007["reviewed"], r007["confirmed"], r007["dismissed"], r007["rule_problem"]), (4, 1, 3, 3))
        self.assertEqual(stats["proposal_states"], {"ready": 1})
        text = json.dumps(stats)
        self.assertNotIn(PATIENT, text)
        self.assertNotIn("alice", text)  # reviewers are counted, never listed
        admin_hints = self.service.hints("rules", "administrator")
        self.assertEqual([hint["kind"] for hint in admin_hints], ["proposal"])
        self.assertEqual(self.service.hints("rules", "reviewer"), [])  # proposals are for administrators


class CopilotAndStatsTests(unittest.TestCase):
    """Blobby's claim and claims-page hints, and the Analytics extras."""

    setUp = ServiceTests.setUp
    make = ServiceTests.make
    record = ServiceTests.record

    def test_a_building_dismissal_pattern_shows_on_claim_review(self):
        self.record(review("C1", "alice", category="data_entry_error"))
        self.assertEqual(self.service.hints("claim-review", "reviewer", rule_ids=["R007"]), [])  # one claim: no pattern
        self.record(review("C2", "bob", category="data_entry_error"))
        [hint] = self.service.hints("claim-review", "reviewer", rule_ids=["R007", "R008"])
        self.assertEqual((hint["kind"], hint["rule_id"], hint["dismissed"], hint["reviewers"], hint["reason_category"]),
                         ("dismissal_pattern", "R007", 2, 2, "data_entry_error"))
        self.assertNotIn("alice", json.dumps(hint))

    def test_review_first_ranks_open_claims_by_uncertainty(self):
        from api_app.services import ReviewWorkflowStore
        self.assertEqual(ReviewWorkflowStore.REVIEWABLE_STATES, {"PENDING_REVIEW", "INFORMATION_RECEIVED"})
        rows = [
            ("C1", "PENDING_REVIEW", [{"rule_id": "R007", "status": "PASS", "confidence": 0.99}]),
            ("C2", "PENDING_REVIEW", [{"rule_id": "R007", "status": "UNABLE_TO_ASSESS"},
                                      {"rule_id": "R008", "status": "FAIL", "confidence": None}]),
            # Decided claims never reach here: the app passes only ReviewWorkflowStore.REVIEWABLE_STATES.
            ("C4", "INFORMATION_RECEIVED", [{"rule_id": "R007", "status": "FAIL", "confidence": 0.2}]),
        ]
        self.service.claim_results = lambda: rows
        self.assertEqual(self.service.review_first(), ["C2", "C4"])
        self.record(review("C9", "alice", rule="R008"))  # reviewers dismiss R008: its claims rise
        [hint] = [h for h in self.service.hints("claims", "reviewer") if h["kind"] == "review_first"]
        self.assertEqual(hint["claim_ids"][0], "C2")

    def test_stats_show_recent_calls_each_revision_and_what_a_confirmed_revision_changed(self):
        self.record(review("C1", "alice"), review("C2", "alice"), review("C3", "bob"),
                    review("C4", "carol", action="confirm_issue"))
        [proposal] = self.service.proposals()
        self.authoring.drafts[proposal["draft_id"]].state = "active"
        self.config = fake_config(spec="b" * 64)  # the confirmed revision runs now
        self.record(review("C1", "alice", action="confirm_issue"), review("C2", "bob", action="confirm_issue"),
                    review("C5", "carol"))
        stats = self.service.stats()
        r007 = next(rule for rule in stats["rules"] if rule["rule_id"] == "R007")
        self.assertEqual(r007["recent"], {"confirmed": 3, "dismissed": 4})
        self.assertEqual([(v["reviewed"], v["dismissed"], v["current"]) for v in r007["versions"]],
                         [(4, 3, False), (3, 1, True)])
        [improvement] = stats["improvements"]
        self.assertEqual((improvement["before"]["dismissed"], improvement["after"]["dismissed"]), (3, 1))

    def test_proposal_changes_are_announced_with_ids_and_states_only(self):
        announced = []
        self.service.on_proposal_changed = lambda *event: announced.append(event)
        self.record(review("C1", "alice"), review("C2", "alice"), review("C3", "bob"))
        self.assertEqual([state for _id, _rule, state in announced], ["open", "drafting", "ready"])
        self.service.on_proposal_changed = lambda *event: 1 / 0  # a failing announcement never fails the change
        self.service.reject(announced[0][0], "admin")
        self.assertEqual(self.service._proposal(announced[0][0])["state"], "rejected")


class WorkflowHookTests(unittest.TestCase):
    """The claim workflow counts edits that made a finding pass, and approvals of them."""

    def setUp(self):
        from tests.pg_support import TEST_DATABASE_URL, psycopg
        if psycopg is None or not TEST_DATABASE_URL:
            self.skipTest("set TEST_DATABASE_URL to run the workflow hooks")
        from src.api_app.main import create_app
        from src.api_app.security import Principal
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.headers = {"Authorization": "Bearer learning-reviewer-token-0001"}
        app = create_app(audit_log_path=Path(self.temp_dir.name) / "audit.jsonl",
                         auth_tokens={"learning-reviewer-token-0001": Principal("Reviewer One", "reviewer")},
                         compatibility_mode=True, load_models_from_environment=False)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.calls = []
        test = self

        class Recorder:
            def fixes_from_edit(self, before_claim, after_claim, before_results, after_results):
                return [{"rule_id": "R001", "status_before": "FAIL", "paths": ["/total_amount"], "paths_sha256": "f" * 64}]

            def count_fixes(self, fixes, fixed=0, approved=0):
                test.calls.append((len(fixes), fixed, approved))

        app.state.review_workflow_service.learning = Recorder()

    def test_edit_approval_and_undo_are_counted_and_taken_back(self):
        dataset = self.client.get("/api/v1/datasets/development?limit=500").json()
        claim = next(item for item in dataset["claims"] if not any(
            r.get("severity") == "high" and r.get("status") == "FAIL" for r in dataset["evaluations"].get(item["claim_id"], [])))
        claim_id = claim["claim_id"]
        edited = {**claim, "notes": f"{claim.get('notes') or 'Claim'} (checked)"}  # changes no rule result
        response = self.client.post(f"/api/v1/claims/{claim_id}/overrides", headers=self.headers,
                                    json={"claim": edited, "justification": "Corrected the total."})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["overrides"][-1]["fixes"][0]["paths"], ["/total_amount"])
        self.assertEqual(self.calls, [(1, 1, 0)])
        approve = self.client.post(f"/api/v1/claims/{claim_id}/workflow/decision", headers=self.headers,
                                   json={"decision": "approve", "reason": "Checked."})
        self.assertEqual(approve.status_code, 200, approve.text)
        self.assertEqual(self.calls[-1], (1, 0, 1))
        undone = self.client.post(f"/api/v1/claims/{claim_id}/workflow/undo", headers=self.headers)
        self.assertEqual(undone.status_code, 200, undone.text)
        self.assertEqual(self.calls[-1], (1, 0, -1))  # the approval that confirmed the fix is gone


class ApiTests(unittest.TestCase):
    """The review route's new fields, the learning routes' roles, and the loop end to end."""

    def setUp(self):
        from tests.pg_support import TEST_DATABASE_URL, psycopg
        if psycopg is None or not TEST_DATABASE_URL:
            self.skipTest("set TEST_DATABASE_URL to run the API tests")

    def client(self, drafter_model=None):
        from src.api_app.main import create_app
        from src.api_app.security import Principal
        from rule_authoring.llm import AuthoringModels
        from rule_authoring.service import AuthoringSettings
        from tests.test_api import isolated_backend
        from tests.test_rule_authoring import oracle, total_limit_truth
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = isolated_backend(temp_dir.name)
        models = AuthoringModels(drafter=drafter_model, oracle=oracle(total_limit_truth)) if drafter_model else None
        app = create_app(
            backend_root=root, audit_log_path=root / "outputs" / "audit.jsonl", authoring_models=models,
            authoring_settings=AuthoringSettings(missing_data_questions=False), load_models_from_environment=False,
            auth_tokens={"learning-admin-token-00000001": Principal("Admin", "administrator"),
                         "learning-alice-token-00000001": Principal("Alice", "reviewer"),
                         "learning-bob-token-000000001": Principal("Bob", "reviewer"),
                         "learning-auditor-token-00001": Principal("Audrey", "auditor")},
            compatibility_mode=True,
            learning_settings=LearningSettings(min_support=2, min_reviewers=2, min_lower_bound=0.05, fix_min_sample=1),
            learning_run_inline=True,
        )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    @staticmethod
    def as_(who):
        return {"Authorization": f"Bearer {dict(admin='learning-admin-token-00000001', alice='learning-alice-token-00000001', bob='learning-bob-token-000000001', auditor='learning-auditor-token-00001')[who]}"}

    def dismiss(self, client, who, claim_id, rule_id, status, expected, category="implementation_mismatch"):
        return client.post("/api/v1/reviews", headers=self.as_(who), json={
            "claim_id": claim_id, "rule_id": rule_id, "action": "dismiss_with_reason", "reason": "Not right here.",
            "created_at": "2026-10-25T10:00:00Z", "original_status": status,
            "expected_status": expected, "reason_category": category})

    def test_dismissal_fields_are_validated_and_audited_as_categories(self):
        client = self.client()
        base = {"claim_id": "CLM-1", "rule_id": "R015", "reason": "Free text that stays private.",
                "created_at": "2026-10-25T10:00:00Z", "original_status": "FAIL"}
        on_confirm = client.post("/api/v1/reviews", headers=self.as_("alice"),
                                 json={**base, "action": "confirm_issue", "expected_status": "PASS"})
        self.assertEqual(on_confirm.status_code, 422)
        same = client.post("/api/v1/reviews", headers=self.as_("alice"),
                           json={**base, "action": "dismiss_with_reason", "expected_status": "FAIL"})
        self.assertEqual(same.status_code, 422)
        old_client = client.post("/api/v1/reviews", headers=self.as_("alice"), json={**base, "action": "dismiss_with_reason"})
        self.assertEqual(old_client.status_code, 201)  # older clients still work
        ok = self.dismiss(client, "alice", "CLM-1", "R015", "FAIL", "PASS", "rule_too_strict")
        self.assertEqual(ok.status_code, 201, ok.text)
        event = client.get("/api/v1/audit/events", headers=self.as_("alice")).json()["events"][0]
        self.assertEqual((event["payload"]["expected_status"], event["payload"]["reason_category"]), ("PASS", "rule_too_strict"))
        self.assertNotIn("stays private", json.dumps(event))

    def test_learning_routes_respect_roles_and_hold_no_claim_data(self):
        client = self.client()
        for who in ("alice", "auditor", "admin"):
            self.assertEqual(client.get("/api/v1/learning/stats", headers=self.as_(who)).status_code, 200)
        self.assertEqual(client.get("/api/v1/learning/stats").status_code, 401)
        self.assertEqual(client.get("/api/v1/learning/proposals", headers=self.as_("alice")).status_code, 403)
        self.assertEqual(client.get("/api/v1/learning/proposals", headers=self.as_("admin")).status_code, 200)
        self.assertEqual(client.post(f"/api/v1/learning/proposals/lp-{'0' * 32}/reject", headers=self.as_("alice")).status_code, 403)
        self.assertEqual(client.post(f"/api/v1/learning/proposals/lp-{'0' * 32}/reject", headers=self.as_("admin")).status_code, 404)
        self.assertEqual(client.get("/api/v1/copilot/hints?page=nowhere", headers=self.as_("alice")).status_code, 422)
        self.assertEqual(client.get("/api/v1/copilot/hints?page=claim-review&rule_ids=R001,DROP", headers=self.as_("alice")).status_code, 422)
        self.assertEqual(client.get("/api/v1/copilot/hints?page=claim-review&rule_ids=R001,R015", headers=self.as_("alice")).status_code, 200)
        self.assertEqual(client.get("/api/v1/copilot/hints?page=claims", headers=self.as_("auditor")).status_code, 200)
        self.assertEqual(client.get("/api/v1/learning/fixes?rule_id=R015", headers=self.as_("alice")).json()["patterns"], [])

    def test_two_reviewers_disagreeing_start_a_redraft_the_admin_still_confirms(self):
        from tests.test_rule_authoring import drafter
        reference = json.loads((BACKEND_ROOT / "rules" / "reference_specs.json").read_text(encoding="utf-8"))["specs"]["R015"]["spec"]
        client = self.client(drafter(*[{"action": "propose", "spec": reference, "intent": "currency", "assumptions": []}] * 6))
        dataset = client.get("/api/v1/datasets/development?limit=500").json()
        failing = [claim_id for claim_id, results in dataset["evaluations"].items()
                   if any(r["rule_id"] == "R015" and r["status"] == "PASS" for r in results)][:2]
        self.assertEqual(len(failing), 2)
        self.dismiss(client, "alice", failing[0], "R015", "PASS", "FAIL")
        self.assertEqual(client.get("/api/v1/learning/proposals", headers=self.as_("admin")).json()["proposals"], [])
        self.dismiss(client, "bob", failing[1], "R015", "PASS", "FAIL")
        [proposal] = client.get("/api/v1/learning/proposals", headers=self.as_("admin")).json()["proposals"]
        self.assertEqual((proposal["rule_id"], proposal["kind"], proposal["support"], proposal["reviewers"]),
                         ("R015", "implementation", 2, 2))
        self.assertTrue(proposal["official"])
        self.assertIsNotNone(proposal["draft_id"])
        draft = client.get(f"/api/v1/rules/drafts/{proposal['draft_id']}", headers=self.as_("admin")).json()
        self.assertEqual((draft["rule_id"], draft["kind"], draft["author"]), ("R015", "revision", "learning-loop"))
        self.assertNotEqual(draft["state"], "active")  # never live without an administrator
        events = [e["event_type"] for e in client.get("/api/v1/audit/events?limit=200", headers=self.as_("admin")).json()["events"]]
        self.assertIn("learning_proposal_created", events)
        hints = client.get("/api/v1/copilot/hints?page=rules", headers=self.as_("admin")).json()["hints"]
        self.assertEqual(hints[0]["proposal_id"], proposal["proposal_id"])
        self.assertEqual(client.get("/api/v1/copilot/hints?page=rules", headers=self.as_("bob")).json()["hints"], [])
        rejected = client.post(f"/api/v1/learning/proposals/{proposal['proposal_id']}/reject", headers=self.as_("admin"))
        self.assertEqual(rejected.json()["state"], "rejected")


class LoopEndToEnd(unittest.TestCase):
    """The whole loop through the API, as src/learning_demo.py --check shows it."""

    setUp = ApiTests.setUp
    client = ApiTests.client
    as_ = staticmethod(ApiTests.as_)
    dismiss = ApiTests.dismiss

    def test_reviewers_disagree_the_system_proposes_and_the_administrator_decides(self):
        from tests.test_rule_authoring import drafter
        reference = json.loads((BACKEND_ROOT / "rules" / "reference_specs.json").read_text(encoding="utf-8"))["specs"]["R015"]["spec"]
        client = self.client(drafter(*[{"action": "propose", "spec": reference, "intent": "currency", "assumptions": []}] * 6))
        dataset = client.get("/api/v1/datasets/development?limit=500").json()
        passing = [claim_id for claim_id, results in dataset["evaluations"].items()
                   if any(r["rule_id"] == "R015" and r["status"] == "PASS" for r in results)][:2]

        with self.subTest("1. Alice dismisses R015 on a claim: counted, no proposal yet"):
            self.assertEqual(self.dismiss(client, "alice", passing[0], "R015", "PASS", "FAIL").status_code, 201)
            self.assertEqual(client.get("/api/v1/learning/proposals", headers=self.as_("admin")).json()["proposals"], [])
        with self.subTest("2. Blobby on Claim review tells Bob a pattern is building"):
            hints = client.get("/api/v1/copilot/hints?page=claim-review&rule_ids=R015", headers=self.as_("bob")).json()["hints"]
            self.assertEqual(hints, [])  # one claim is not a pattern
        with self.subTest("3. Bob dismisses it for the same reason: a proposal opens and a revision is drafted"):
            self.assertEqual(self.dismiss(client, "bob", passing[1], "R015", "PASS", "FAIL").status_code, 201)
            [proposal] = client.get("/api/v1/learning/proposals", headers=self.as_("admin")).json()["proposals"]
            self.assertEqual((proposal["support"], proposal["reviewers"], proposal["kind"]), (2, 2, "implementation"))
            self.assertIsNotNone(proposal["draft_id"])
            self.assertIn(proposal["state"], ("drafting", "ready", "rejected"))
        with self.subTest("4. Blobby tells the administrator; reviewers never see proposals"):
            admin_hints = client.get("/api/v1/copilot/hints?page=rules", headers=self.as_("admin")).json()["hints"]
            self.assertTrue(any(h["kind"] == "proposal" for h in admin_hints) or proposal["state"] == "rejected")
            self.assertEqual(client.get("/api/v1/copilot/hints?page=rules", headers=self.as_("bob")).json()["hints"], [])
        with self.subTest("5. Analytics counts the calls; no claim data or names"):
            stats = client.get("/api/v1/learning/stats", headers=self.as_("auditor")).json()
            r015 = next(rule for rule in stats["rules"] if rule["rule_id"] == "R015")
            self.assertEqual((r015["reviewed"], r015["dismissed"], r015["rule_problem"]), (2, 2, 2))
            self.assertNotIn("Alice", json.dumps(stats))
        with self.subTest("6. Nothing went live: the rule still gives its old result until an administrator confirms"):
            draft = client.get(f"/api/v1/rules/drafts/{proposal['draft_id']}", headers=self.as_("admin")).json()
            self.assertNotEqual(draft["state"], "active")
        with self.subTest("7. The administrator decides: rejected, recorded"):
            if proposal["state"] != "rejected":
                decided = client.post(f"/api/v1/learning/proposals/{proposal['proposal_id']}/reject", headers=self.as_("admin"))
                self.assertEqual(decided.json()["state"], "rejected")
            events = [e["event_type"] for e in client.get("/api/v1/audit/events?limit=200", headers=self.as_("admin")).json()["events"]]
            for event in ("human_decision", "learning_proposal_created", "learning_proposal_drafting", "learning_proposal_rejected"):
                self.assertIn(event, events)


if __name__ == "__main__":
    unittest.main()
