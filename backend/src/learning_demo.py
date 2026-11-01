"""Demo of learning from reviewer overrides (docs/LEARNING.md).

    python src/learning_demo.py --check
        Headless, on a throwaway database (TEST_DATABASE_URL), with a scripted rule drafter (no
        model call, no API key): two reviewers dismiss the same rule's finding, a proposal opens,
        a revision is drafted at once, Blobby's hints and Analytics show it, the administrator
        confirms it, and Analytics shows agreement before and after. Prints PASS or FAIL per step.

    python src/learning_demo.py --live [--rule R015] [--count 5] [--category implementation_mismatch]
        Against the app's own database (DATABASE_URL; in Docker:
        docker compose exec backend python src/learning_demo.py --live): two demo reviewers,
        "Demo Reviewer A" and "Demo Reviewer B", dismiss the rule's finding on --count stored
        claims, each decision audited like any other. The proposal then shows in System admin › Rules
        (Suggestions from reviewers), in Analytics and in Blobby. The revision is drafted with the
        configured model, unless --no-draft. Nothing goes live: an administrator still confirms.
"""

from __future__ import annotations

import argparse
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
for _path in (BACKEND, BACKEND / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

REVIEWERS = {"learning-demo-reviewer-a-0000001": "Demo Reviewer A", "learning-demo-reviewer-b-0000001": "Demo Reviewer B"}
ADMIN_TOKEN = "learning-demo-admin-00000000001"


def check() -> int:
    if not os.getenv("TEST_DATABASE_URL"):
        print("Set TEST_DATABASE_URL to a PostgreSQL server for throwaway databases.", file=sys.stderr)
        return 2
    os.chdir(BACKEND)
    suite = unittest.defaultTestLoader.loadTestsFromName("tests.test_learning.LoopEndToEnd")
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stderr).run(suite)
    print("PASS" if result.wasSuccessful() else "FAIL")
    return 0 if result.wasSuccessful() else 1


def live(rule_id: str | None, count: int, category: str, draft: bool) -> int:
    """Three rules, three stories, so every learning screen has something to show:

    1. the rule with the most results of one status: dismissed on `count` claims by both demo
       reviewers as a rule problem (`category`), confirmed on 2 more -> a proposal opens and, for an
       implementation mismatch, a revision is drafted with the configured model;
    2. a second rule: dismissed on 3 claims as a data entry error, confirmed on 3 -> counted as the
       data's problem, no proposal, and Blobby tells reviewers on Claim review;
    3. a third rule: confirmed on 4 claims -> high agreement.
    """
    from fastapi.testclient import TestClient

    from api_app.main import create_app
    from api_app.security import Principal
    from learning.service import LearningSettings

    if not draft:
        os.environ["CLAIMGUARD_LEARNING_AUTO_DRAFT"] = "0"
    tokens = {token: Principal(name, "reviewer") for token, name in REVIEWERS.items()}
    tokens[ADMIN_TOKEN] = Principal("Learning demo", "administrator")
    settings = LearningSettings.from_environment()
    app = create_app(auth_tokens=tokens, learning_settings=settings)
    names = list(REVIEWERS.values())
    with TestClient(app) as client:
        reviewer = [{"Authorization": f"Bearer {token}"} for token in REVIEWERS]
        admin = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        claims = client.get("/api/v1/claims?limit=500", headers=reviewer[0])
        if claims.status_code != 200:
            print(f"No stored claims to review ({claims.status_code}). Upload claims first.", file=sys.stderr)
            return 1
        evaluations = claims.json().get("evaluations", {})
        # (rule, status) -> claims with that result.
        groups: dict[tuple[str, str], list[str]] = {}
        for claim_id, results in evaluations.items():
            for result in results:
                if result.get("status") in ("FAIL", "PASS", "UNABLE_TO_ASSESS"):
                    groups.setdefault((result["rule_id"], result["status"]), []).append(claim_id)
        ranked = sorted(groups.items(), key=lambda item: -len(item[1]))

        def call(index: int, claim_id: str, rule: str, status: str, verdict: str | None = None, why: str | None = None) -> bool:
            body = {"claim_id": claim_id, "rule_id": rule, "created_at": datetime.now(timezone.utc).isoformat(),
                    "original_status": status}
            if verdict is None:
                body.update(action="confirm_issue", reason="Learning demo: finding confirmed.")
            else:
                body.update(action="dismiss_with_reason", reason=f"Learning demo: should be {verdict}.",
                            expected_status=verdict, reason_category=why)
            response = client.post("/api/v1/reviews", headers=reviewer[index % 2], json=body)
            label = "confirmed" if verdict is None else f"dismissed ({why}, should be {verdict})"
            print(f"  {names[index % 2]} {label} {rule} on {claim_id}: {response.status_code}")
            if response.status_code != 201:
                print(response.text, file=sys.stderr)
            return response.status_code == 201

        # 1. A rule problem: enough dismissals from both reviewers to open a proposal.
        main = next((item for item in ranked if (not rule_id or item[0][0] == rule_id)), None)
        need = max(count, settings.min_support)
        if main is None or len(main[1]) < need + 2:
            print(f"Not enough stored results for {rule_id or 'any rule'}: {need + 2} claims of one status are needed.",
                  file=sys.stderr)
            return 1
        (rule_a, status_a), claims_a = main
        expected_a = "PASS" if status_a != "PASS" else "FAIL"
        print(f"1. {rule_a} gave {status_a} on {len(claims_a)} claims: {need} dismissals ({category}), 2 confirmations.")
        for index, claim_id in enumerate(claims_a[:need]):
            if not call(index, claim_id, rule_a, status_a, expected_a, category):
                return 1
        for index, claim_id in enumerate(claims_a[need:need + 2]):
            call(index, claim_id, rule_a, status_a)

        # 2. The data's problem: dismissed, but never a proposal.
        others = [item for item in ranked if item[0][0] != rule_a and len(item[1]) >= 6]
        if others:
            (rule_b, status_b), claims_b = others[0]
            expected_b = "PASS" if status_b != "PASS" else "FAIL"
            print(f"2. {rule_b} gave {status_b}: 3 dismissals (data_entry_error), 3 confirmations.")
            for index, claim_id in enumerate(claims_b[:3]):
                call(index, claim_id, rule_b, status_b, expected_b, "data_entry_error")
            for index, claim_id in enumerate(claims_b[3:6]):
                call(index, claim_id, rule_b, status_b)
        # 3. A rule reviewers agree with.
        thirds = [item for item in ranked if item[0][0] not in {rule_a, others[0][0][0] if others else None} and len(item[1]) >= 4]
        if thirds:
            (rule_c, status_c), claims_c = thirds[0]
            print(f"3. {rule_c} gave {status_c}: 4 confirmations.")
            for index, claim_id in enumerate(claims_c[:4]):
                call(index, claim_id, rule_c, status_c)

        proposals = client.get("/api/v1/learning/proposals", headers=admin).json()["proposals"]
        mine = [p for p in proposals if p["rule_id"] == rule_a and p["state"] in ("open", "drafting", "ready")]
        if not mine:
            print("No proposal opened: check the thresholds (CLAIMGUARD_LEARNING_MIN_*) and that the rule is active.")
            return 1
        proposal = mine[0]
        print(f"Proposal {proposal['proposal_id']}: {proposal['kind']}, {proposal['support']} claims, "
              f"{proposal['reviewers']} reviewers, lower bound {proposal['lower_bound']:.2f}, state {proposal['state']}"
              + (f", draft {proposal['draft_id']} (drafting in the background)" if proposal["draft_id"] else ""))
        if proposal["draft_id"]:
            import time
            for _ in range(60):  # the drafter runs on its own thread: wait for it before closing the app
                time.sleep(5)
                state = client.get(f"/api/v1/rules/drafts/{proposal['draft_id']}", headers=admin).json()["state"]
                if state not in ("queued", "drafting", "checking"):
                    break
            print(f"Draft {proposal['draft_id']}: {state}")
        print("See: System admin › Rules › Suggestions from reviewers; Analytics › Rule learning; Blobby.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="headless run on a throwaway database")
    mode.add_argument("--live", action="store_true", help="seed demo dismissals into the app's database")
    parser.add_argument("--rule", help="rule id to dismiss (default: the rule with the most results of one status)")
    parser.add_argument("--count", type=int, default=5, help="claims to dismiss (at least the minimum support)")
    parser.add_argument("--category", default="implementation_mismatch",
                        choices=["implementation_mismatch", "rule_too_strict", "missing_exception"])
    parser.add_argument("--no-draft", action="store_true", help="open the proposal without drafting the revision")
    args = parser.parse_args()
    if args.check:
        return check()
    return live(args.rule, args.count, args.category, draft=not args.no_draft)


if __name__ == "__main__":
    raise SystemExit(main())
