"""Learning from reviewer overrides (docs/LEARNING.md).

Reviewers' verdicts on findings are counted per rule revision. When enough of them, from more
than one reviewer, say a rule gave the wrong status in the same way, a proposal opens and (for an
implementation mismatch) a revision draft starts at once through the existing rule authoring
pipeline, with the disputed claims as examples. An administrator confirms or rejects the draft
there: rules decide, AI explains, humans approve. Nothing here changes a rule, a status, a
severity or requires_human_review.

Edits that made a finding pass are counted too, as field paths only ("often fixed by").

What is stored: rule ids, rule versions, claim ids, statuses, reason categories, reviewers and
counts. Never a claim's values, a patient or member id, or a reviewer's free text.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from uuid import uuid4

from audit.logger import AuditLogger, AuditWriteError
from db.connection import acting_as
from db.sql import Sql
from rule_authoring.service import MAX_EXAMPLES  # the most example claims a draft takes at once
from rule_engine.engine_core import rule_track_record
from rule_engine.track_record import wilson_lower

from .patterns import (
    FIXABLE_STATUSES,
    POLICY_CATEGORIES,
    REASON_CATEGORIES,
    RULE_CATEGORIES,
    changed_paths,
    mask_identities,
    paths_sha256,
    proposal_kind,
    rule_version,
)

logger = logging.getLogger(__name__)

LEARNING_ACTOR = "learning-loop"
VERDICTS = ("confirm_issue", "dismiss_with_reason")
LIVE_STATES = ("open", "drafting", "ready")

# A draft's state, as the proposal shows it.
DRAFT_TO_PROPOSAL = {
    "queued": "drafting",
    "drafting": "drafting",
    "checking": "drafting",
    "awaiting_author": "drafting",
    "awaiting_confirmation": "ready",
    "active": "accepted",
    "rejected": "rejected",
    "cancelled": "rejected",
}

LEARNING_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS learning_feedback (
  feedback_id TEXT PRIMARY KEY, rule_id TEXT NOT NULL, rule_version TEXT NOT NULL, claim_id TEXT NOT NULL,
  action TEXT NOT NULL, status_given TEXT NOT NULL, expected_status TEXT, reason_category TEXT,
  reviewer TEXT NOT NULL, audit_index INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS learning_fix_patterns (
  rule_id TEXT NOT NULL, status_before TEXT NOT NULL, paths_sha256 TEXT NOT NULL, paths TEXT NOT NULL,
  fixed_count INTEGER NOT NULL DEFAULT 0, approved_count INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (rule_id, status_before, paths_sha256));
CREATE TABLE IF NOT EXISTS learning_proposals (
  proposal_id TEXT PRIMARY KEY, rule_id TEXT NOT NULL, rule_version TEXT NOT NULL, kind TEXT NOT NULL,
  reason_category TEXT NOT NULL, status_given TEXT NOT NULL, expected_status TEXT NOT NULL,
  support INTEGER NOT NULL, reviewers INTEGER NOT NULL, lower_bound REAL NOT NULL, state TEXT NOT NULL,
  draft_id TEXT, decided_by TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
"""

PROPOSAL_COLUMNS = ("proposal_id", "rule_id", "rule_version", "kind", "reason_category", "status_given",
                    "expected_status", "support", "reviewers", "lower_bound", "state", "draft_id",
                    "decided_by", "created_at", "updated_at")


class LearningError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return min(1.0, max(0.0, float(os.getenv(name, default))))
    except ValueError:
        return default


def _env_weight(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class LearningSettings:
    """When disagreement is strong enough to act on. The share is the 95% Wilson lower bound of
    the reviewed results of one status that reviewers dismissed in the same way, so a handful
    of reviews can never look certain."""

    min_support: int = 5        # claims dismissed the same way
    min_reviewers: int = 2      # different reviewers among them
    min_lower_bound: float = 0.3
    fix_min_sample: int = 3     # edits before an "often fixed by" hint shows
    auto_draft: bool = True     # start an implementation redraft as soon as a proposal opens
    pattern_min_claims: int = 2  # dismissals of one rule for one reason before Blobby mentions them
    recent_days: int = 30       # Analytics' "last N days"
    review_first: int = 4       # claims Blobby suggests reviewing first
    # "Review first" weights: a rule that could not decide, a result whose confidence was never
    # measured; a measured one adds 1 - confidence. A claim is suggested above min_uncertainty.
    unable_weight: float = 1.0
    unmeasured_weight: float = 0.5
    min_uncertainty: float = 0.5

    @classmethod
    def from_environment(cls) -> "LearningSettings":
        return cls(
            min_support=_env_int("CLAIMGUARD_LEARNING_MIN_SUPPORT", cls.min_support),
            min_reviewers=_env_int("CLAIMGUARD_LEARNING_MIN_REVIEWERS", cls.min_reviewers),
            min_lower_bound=_env_float("CLAIMGUARD_LEARNING_MIN_LOWER_BOUND", cls.min_lower_bound),
            fix_min_sample=_env_int("CLAIMGUARD_LEARNING_FIX_MIN_SAMPLE", cls.fix_min_sample),
            auto_draft=os.getenv("CLAIMGUARD_LEARNING_AUTO_DRAFT", "1").strip().lower() not in {"0", "false", "no"},
            pattern_min_claims=_env_int("CLAIMGUARD_LEARNING_PATTERN_MIN_CLAIMS", cls.pattern_min_claims),
            recent_days=_env_int("CLAIMGUARD_LEARNING_RECENT_DAYS", cls.recent_days),
            review_first=_env_int("CLAIMGUARD_LEARNING_REVIEW_FIRST", cls.review_first),
            unable_weight=_env_weight("CLAIMGUARD_LEARNING_UNABLE_WEIGHT", cls.unable_weight),
            unmeasured_weight=_env_weight("CLAIMGUARD_LEARNING_UNMEASURED_WEIGHT", cls.unmeasured_weight),
            min_uncertainty=_env_weight("CLAIMGUARD_LEARNING_MIN_UNCERTAINTY", cls.min_uncertainty),
        )


class LearningStore:
    def __init__(self, target):
        self.sql = Sql(target)
        self.sql.create_sqlite_tables(LEARNING_SQLITE_SCHEMA)


def _row_dict(row, columns) -> dict[str, Any]:
    return {name: row[index] for index, name in enumerate(columns)}


def _paths(value: Any) -> list[str]:
    return json.loads(value) if isinstance(value, str) else list(value or [])


class LearningService:
    def __init__(self, store: LearningStore, audit_logger: AuditLogger, rules_config: Callable[[], dict | None],
                 authoring: Callable[[], Any] | None = None, get_claim: Callable[[str], dict] | None = None,
                 settings: LearningSettings | None = None, run_inline: bool = False,
                 claim_results: Callable[[], list[tuple[str, str, list[dict[str, Any]]]]] | None = None):
        self.store = store
        self.sql = store.sql
        self.audit_logger = audit_logger
        self.rules_config = rules_config
        self.authoring = authoring
        self.get_claim = get_claim
        self.settings = settings or LearningSettings.from_environment()
        self.run_inline = run_inline  # tests: draft on the calling thread
        # (claim id, workflow state, current rule results) for every claim a reviewer can act on
        # now (the workflow decides which): what "review these first" ranks. Ids and results only.
        self.claim_results = claim_results
        # Told (proposal_id, rule_id, state) after a proposal changes, for live updates; never fails it.
        self.on_proposal_changed: Callable[[str, str, str], None] | None = None
        self._propose_lock = threading.Lock()

    # ------------------------------------------------------------------ reviews

    def record_review(self, decision: dict[str, Any], audit_index: int) -> None:
        """Count one reviewer verdict (already in the audit log). Never fails the review: the
        audit log is the record, these counts are derived from it."""
        try:
            self._record_review(decision, audit_index)
        except Exception:  # noqa: BLE001 - learning must never undo a recorded decision
            logger.exception("could not count the review of %s for learning", decision.get("rule_id"))

    def _record_review(self, decision: dict[str, Any], audit_index: int) -> None:
        rule_id = decision["rule_id"]
        version = rule_version(self.rules_config(), rule_id)
        if version is None:
            return  # an inactive or unknown rule: nothing to learn about
        category = decision.get("reason_category")
        expected = decision.get("expected_status")
        with self.sql.transaction() as db:
            db.execute(
                "INSERT INTO learning_feedback (feedback_id, rule_id, rule_version, claim_id, action, status_given, "
                "expected_status, reason_category, reviewer, audit_index) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (f"fb-{uuid4().hex}", rule_id, version, decision["claim_id"], decision["action"],
                 decision["original_status"], expected, category, decision["actor"], audit_index),
            )
        if decision["action"] == "dismiss_with_reason" and category in RULE_CATEGORIES and expected:
            self._consider(rule_id, version, category, decision["original_status"], expected)

    def _latest_verdicts(self, rule_id: str, version: str, status_given: str | None = None) -> dict[str, dict[str, Any]]:
        """Each claim's newest verdict (confirm or dismiss) on this rule revision."""
        sql = ("SELECT claim_id, action, status_given, expected_status, reason_category, reviewer "
               "FROM learning_feedback WHERE rule_id = ? AND rule_version = ? AND action IN (?, ?)")
        params: list[Any] = [rule_id, version, *VERDICTS]
        if status_given is not None:
            sql += " AND status_given = ?"
            params.append(status_given)
        rows = self.sql.query(sql + " ORDER BY created_at, audit_index", params)
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            latest[row[0]] = {"claim_id": row[0], "action": row[1], "status_given": row[2],
                              "expected_status": row[3], "reason_category": row[4], "reviewer": row[5]}
        return latest

    def clusters(self, rule_id: str, version: str, status_given: str) -> dict[tuple[str, str], dict[str, Any]]:
        """Dismissals of one status grouped by (reason category, expected status)."""
        verdicts = self._latest_verdicts(rule_id, version, status_given)
        reviewed = len(verdicts)
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for verdict in verdicts.values():
            if verdict["action"] != "dismiss_with_reason" or not verdict["reason_category"] or not verdict["expected_status"]:
                continue
            key = (verdict["reason_category"], verdict["expected_status"])
            entry = grouped.setdefault(key, {"claims": [], "reviewers": set()})
            entry["claims"].append(verdict["claim_id"])
            entry["reviewers"].add(verdict["reviewer"])
        return {
            key: {"support": len(entry["claims"]), "reviewers": len(entry["reviewers"]), "reviewed": reviewed,
                  "lower_bound": wilson_lower(len(entry["claims"]), reviewed) or 0.0, "claims": entry["claims"]}
            for key, entry in grouped.items()
        }

    def _qualifies(self, cluster: dict[str, Any]) -> bool:
        return (cluster["support"] >= self.settings.min_support
                and cluster["reviewers"] >= self.settings.min_reviewers
                and cluster["lower_bound"] >= self.settings.min_lower_bound)

    def is_official(self, rule_id: str) -> bool:
        """A rule still measured on the challenge rulebook's outcomes: its text cannot change."""
        cfg = self.rules_config()
        if not cfg:
            return False
        try:
            record = rule_track_record(cfg, rule_id)
        except Exception:  # noqa: BLE001 - no measure means not official
            return False
        return record is not None and record.method == "official"

    def _consider(self, rule_id: str, version: str, category: str, status_given: str, expected: str) -> None:
        cluster = self.clusters(rule_id, version, status_given).get((category, expected))
        if cluster is None or not self._qualifies(cluster):
            return
        kind = proposal_kind(category)
        if kind == "policy" and self.is_official(rule_id):
            return  # the rulebook's text is fixed; the counts still show on Analytics
        with self._propose_lock, acting_as("system", LEARNING_ACTOR):
            live = self.sql.query_one(
                "SELECT proposal_id FROM learning_proposals WHERE rule_id = ? AND rule_version = ? AND kind = ? "
                "AND reason_category = ? AND status_given = ? AND expected_status = ? AND state IN (?, ?, ?)",
                (rule_id, version, kind, category, status_given, expected, *LIVE_STATES))
            if live is not None:
                self.sql.query("UPDATE learning_proposals SET support = ?, reviewers = ?, lower_bound = ?, "
                               "updated_at = CURRENT_TIMESTAMP WHERE proposal_id = ?",
                               (cluster["support"], cluster["reviewers"], cluster["lower_bound"], live[0]))
                return
            proposal_id = f"lp-{uuid4().hex}"
            # Audit before apply: no proposal exists that the log does not show.
            self.audit_logger.log("learning_proposal_created", f"rule:{rule_id}", LEARNING_ACTOR, {
                "proposal_id": proposal_id, "rule_version": version, "kind": kind, "reason_category": category,
                "status_given": status_given, "expected_status": expected, "support": cluster["support"],
                "reviewers": cluster["reviewers"], "lower_bound": cluster["lower_bound"],
            })
            self.sql.query(
                "INSERT INTO learning_proposals (proposal_id, rule_id, rule_version, kind, reason_category, "
                "status_given, expected_status, support, reviewers, lower_bound, state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')",
                (proposal_id, rule_id, version, kind, category, status_given, expected,
                 cluster["support"], cluster["reviewers"], cluster["lower_bound"]))
        self._announce(proposal_id, rule_id, "open")
        if kind == "implementation" and self.settings.auto_draft:
            try:
                self.start_draft(proposal_id, actor=LEARNING_ACTOR)
            except LearningError as error:  # e.g. another draft of the rule is open: the admin retries
                logger.info("proposal %s left open: %s", proposal_id, error.message)

    # ---------------------------------------------------------------- proposals

    def _proposal(self, proposal_id: str) -> dict[str, Any]:
        row = self.sql.query_one(f"SELECT {', '.join(PROPOSAL_COLUMNS)} FROM learning_proposals WHERE proposal_id = ?",
                                 (proposal_id,))
        if row is None:
            raise LearningError(404, "proposal_not_found", "Unknown proposal")
        return _row_dict(row, PROPOSAL_COLUMNS)

    def _examples(self, proposal: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
        """The disputed claims, identities masked, with the status reviewers say is right."""
        if self.get_claim is None:
            return []
        cluster = self.clusters(proposal["rule_id"], proposal["rule_version"], proposal["status_given"]).get(
            (proposal["reason_category"], proposal["expected_status"]))
        examples = []
        for claim_id in (cluster or {}).get("claims", [])[:MAX_EXAMPLES]:
            try:
                pack = self.get_claim(claim_id)
            except Exception:  # noqa: BLE001 - a deleted claim simply is not an example
                continue
            claim = pack.get("modified_claim") or pack.get("claim")
            if isinstance(claim, dict):
                examples.append((mask_identities(claim), proposal["expected_status"]))
        return examples

    def start_draft(self, proposal_id: str, actor: str, logic: str | None = None) -> dict[str, Any]:
        """Open a revision draft for a proposal: the running rule's text (or the administrator's
        new text, for a policy proposal) with the disputed claims as examples. The draft is then
        checked and confirmed like any other; nothing becomes active here."""
        if self.authoring is None or (authoring := self.authoring()) is None:
            raise LearningError(503, "authoring_unavailable", "Rule drafting is not available")
        proposal = self._proposal(proposal_id)
        if proposal["state"] != "open":
            raise LearningError(409, "proposal_not_open", f"This proposal is already {proposal['state']}")
        if proposal["kind"] == "policy" and not logic:
            raise LearningError(422, "rule_text_required", "A policy proposal needs the rule's new text")
        rule = authoring.rule_detail(proposal["rule_id"])["rule"]
        fields = {key: rule.get(key) for key in ("title", "severity", "logic", "corrective_action")}
        if logic:
            fields["logic"] = logic
        examples = self._examples(proposal)
        with acting_as("system", LEARNING_ACTOR):
            try:
                draft = authoring.submit(fields, actor, rule_id=proposal["rule_id"], examples=examples)
            except Exception as error:  # AuthoringError: a draft already open, too many drafts...
                raise LearningError(getattr(error, "status_code", 409), getattr(error, "code", "draft_refused"),
                                    getattr(error, "message", str(error))) from error
            self.audit_logger.log("learning_proposal_drafting", f"rule:{proposal['rule_id']}", actor,
                                  {"proposal_id": proposal_id, "draft_id": draft.draft_id, "examples": len(examples)})
            self.sql.query("UPDATE learning_proposals SET state = 'drafting', draft_id = ?, "
                           "updated_at = CURRENT_TIMESTAMP WHERE proposal_id = ?", (draft.draft_id, proposal_id))
        self._announce(proposal_id, proposal["rule_id"], "drafting")
        self._run(authoring, draft.draft_id)
        return self._proposal(proposal_id)

    def _announce(self, proposal_id: str, rule_id: str, state: str) -> None:
        if self.on_proposal_changed is None:
            return
        try:
            self.on_proposal_changed(proposal_id, rule_id, state)
        except Exception:  # noqa: BLE001 - a live update never undoes a recorded change
            logger.exception("could not announce proposal %s", proposal_id)

    def _run(self, authoring, draft_id: str) -> None:
        def work():
            with acting_as("system", LEARNING_ACTOR):
                authoring.run(draft_id)
                # The draft has stopped (ready, waiting for the author, or rejected): follow it.
                row = self.sql.query_one("SELECT proposal_id FROM learning_proposals WHERE draft_id = ?", (draft_id,))
                if row is not None:
                    self.sync(self._proposal(row[0]))
        if self.run_inline:
            work()
        else:
            threading.Thread(target=work, name=f"learning-draft-{draft_id[:8]}", daemon=True).start()

    def reject(self, proposal_id: str, actor: str) -> dict[str, Any]:
        proposal = self.sync(self._proposal(proposal_id))
        if proposal["state"] not in LIVE_STATES:
            raise LearningError(409, "proposal_closed", f"This proposal is already {proposal['state']}")
        authoring = self.authoring() if self.authoring else None
        if proposal["draft_id"] and authoring is not None:
            draft = authoring.get_draft(proposal["draft_id"])
            if draft.is_open:
                authoring.cancel(draft.draft_id, actor)
        self.audit_logger.log("learning_proposal_rejected", f"rule:{proposal['rule_id']}", actor,
                              {"proposal_id": proposal_id})
        self.sql.query("UPDATE learning_proposals SET state = 'rejected', decided_by = ?, "
                       "updated_at = CURRENT_TIMESTAMP WHERE proposal_id = ?", (actor, proposal_id))
        self._announce(proposal_id, proposal["rule_id"], "rejected")
        return self._proposal(proposal_id)

    def sync(self, proposal: dict[str, Any]) -> dict[str, Any]:
        """Bring a live proposal up to date with its draft and with the running rule."""
        if proposal["state"] not in LIVE_STATES:
            return proposal
        state = proposal["state"]
        authoring = self.authoring() if self.authoring else None
        if proposal["draft_id"] and authoring is not None:
            try:
                draft = authoring.get_draft(proposal["draft_id"])
                state = DRAFT_TO_PROPOSAL.get(draft.state, state)
            except Exception:  # noqa: BLE001 - a missing draft leaves the proposal as it was
                pass
        if state in LIVE_STATES and rule_version(self.rules_config(), proposal["rule_id"]) != proposal["rule_version"]:
            state = "superseded"  # the rule changed some other way: these reviews were about the old one
        if state in LIVE_STATES:
            proposal = self._refresh_counts(proposal)
        if state == proposal["state"]:
            return proposal
        event = {"accepted": "learning_proposal_accepted", "rejected": "learning_proposal_rejected",
                 "superseded": "learning_proposal_superseded"}.get(state)
        with acting_as("system", LEARNING_ACTOR):
            if event:
                self.audit_logger.log(event, f"rule:{proposal['rule_id']}", LEARNING_ACTOR,
                                      {"proposal_id": proposal["proposal_id"], "draft_id": proposal["draft_id"]})
            self.sql.query("UPDATE learning_proposals SET state = ?, updated_at = CURRENT_TIMESTAMP "
                           "WHERE proposal_id = ?", (state, proposal["proposal_id"]))
        self._announce(proposal["proposal_id"], proposal["rule_id"], state)
        return {**proposal, "state": state}

    def _refresh_counts(self, proposal: dict[str, Any]) -> dict[str, Any]:
        """A live proposal's support, reviewers and lower bound as the reviews stand now: later
        confirmations and dismissals of the same rule revision change them."""
        cluster = self.clusters(proposal["rule_id"], proposal["rule_version"], proposal["status_given"]).get(
            (proposal["reason_category"], proposal["expected_status"]))
        counts = ((cluster["support"], cluster["reviewers"], round(cluster["lower_bound"], 4)) if cluster
                  else (0, 0, 0.0))
        if counts == (proposal["support"], proposal["reviewers"], round(float(proposal["lower_bound"]), 4)):
            return proposal
        with acting_as("system", LEARNING_ACTOR):
            self.sql.query("UPDATE learning_proposals SET support = ?, reviewers = ?, lower_bound = ?, "
                           "updated_at = CURRENT_TIMESTAMP WHERE proposal_id = ?", (*counts, proposal["proposal_id"]))
        return {**proposal, "support": counts[0], "reviewers": counts[1], "lower_bound": counts[2]}

    def proposals(self, include_closed: bool = True) -> list[dict[str, Any]]:
        rows = self.sql.query(f"SELECT {', '.join(PROPOSAL_COLUMNS)} FROM learning_proposals ORDER BY created_at DESC")
        out = []
        authoring = self.authoring() if self.authoring else None
        for row in rows:
            proposal = self.sync(_row_dict(row, PROPOSAL_COLUMNS))
            if not include_closed and proposal["state"] not in LIVE_STATES:
                continue
            proposal["official"] = self.is_official(proposal["rule_id"])
            proposal["draft_summary"] = self._draft_summary(authoring, proposal["draft_id"])
            out.append(proposal)
        return out

    @staticmethod
    def _draft_summary(authoring, draft_id: str | None) -> dict[str, Any] | None:
        """What the admin weighs before confirming: the reviewer cases the draft now gets right,
        and how it differs from the running rule and the known outcomes."""
        if authoring is None or not draft_id:
            return None
        try:
            draft = authoring.get_draft(draft_id)
        except Exception:  # noqa: BLE001
            return None
        report = draft.report or {}
        comparison = report.get("comparison") or {}
        examples = len(draft.examples)
        return {
            "draft_state": draft.state,
            "examples": examples,
            "examples_right": max(0, examples - len(report.get("example_mismatches") or [])) if report else None,
            "current_rule": {key: comparison.get("current_rule", {}).get(key) for key in ("claims", "different")}
            if comparison.get("current_rule") else None,
            "expected_results": {key: comparison.get("expected_results", {}).get(key)
                                 for key in ("claims", "agree", "issue_f1")} if comparison.get("expected_results") else None,
        }

    # ------------------------------------------------------------ fix patterns

    def fixes_from_edit(self, before_claim: dict[str, Any], after_claim: dict[str, Any],
                        before_results: list[dict[str, Any]], after_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The findings an edit made pass, each with the field paths the edit changed."""
        paths = [path for path in changed_paths(before_claim, after_claim) if path != "/claim_id"]
        if not paths:
            return []
        before = {r.get("rule_id"): r.get("status") for r in before_results or [] if isinstance(r, dict)}
        after = {r.get("rule_id"): r.get("status") for r in after_results or [] if isinstance(r, dict)}
        return [{"rule_id": rule_id, "status_before": status, "paths": paths, "paths_sha256": paths_sha256(paths)}
                for rule_id, status in sorted(before.items(), key=lambda item: str(item[0]))
                if status in FIXABLE_STATUSES and after.get(rule_id) == "PASS"]

    def count_fixes(self, fixes: list[dict[str, Any]], *, fixed: int = 0, approved: int = 0) -> None:
        """Add (or, for an undo, take back) fixes. Never fails the workflow action."""
        if not fixes:
            return
        try:
            with self.sql.transaction() as db:
                for fix in fixes:
                    db.execute(
                        "INSERT INTO learning_fix_patterns (rule_id, status_before, paths_sha256, paths, fixed_count, "
                        "approved_count) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (rule_id, status_before, paths_sha256) "
                        "DO UPDATE SET fixed_count = MAX(0, learning_fix_patterns.fixed_count + excluded.fixed_count), "
                        "approved_count = MAX(0, learning_fix_patterns.approved_count + excluded.approved_count), "
                        "updated_at = CURRENT_TIMESTAMP".replace("MAX(", "GREATEST(" if self.sql.postgres else "MAX("),
                        (fix["rule_id"], fix["status_before"], fix["paths_sha256"], json.dumps(sorted(fix["paths"])),
                         fixed, approved),
                    )
        except Exception:  # noqa: BLE001
            logger.exception("could not count fix patterns")

    def fix_patterns(self, rule_id: str) -> list[dict[str, Any]]:
        """The edits that most often made this rule's findings pass, once seen often enough."""
        rows = self.sql.query(
            "SELECT status_before, paths, fixed_count, approved_count FROM learning_fix_patterns "
            "WHERE rule_id = ? AND fixed_count >= ? ORDER BY approved_count DESC, fixed_count DESC",
            (rule_id, self.settings.fix_min_sample))
        total = sum(row[2] for row in rows)
        return [{"status_before": row[0], "paths": _paths(row[1]), "fixed": row[2], "approved": row[3],
                 "share_lower_bound": wilson_lower(row[3], row[2])}
                for row in rows[:5] if total]

    # ------------------------------------------------------------------- stats

    def _agreement(self, rule_id: str, version: str) -> dict[str, Any]:
        verdicts = list(self._latest_verdicts(rule_id, version).values())
        confirmed = sum(v["action"] == "confirm_issue" for v in verdicts)
        return {"reviewed": len(verdicts), "confirmed": confirmed, "dismissed": len(verdicts) - confirmed,
                "agreement_lower_bound": wilson_lower(confirmed, len(verdicts))}

    def _versions(self, rule_id: str, current: str) -> list[dict[str, Any]]:
        """Reviewer agreement on each revision of a rule that was reviewed, oldest first."""
        rows = self.sql.query("SELECT rule_version, MIN(created_at) FROM learning_feedback WHERE rule_id = ? "
                              "GROUP BY rule_version ORDER BY MIN(created_at)", (rule_id,))
        return [{"rule_version": row[0], "first_reviewed": row[1], "current": row[0] == current,
                 **self._agreement(rule_id, row[0])} for row in rows]

    def _recent(self) -> dict[str, dict[str, int]]:
        """Confirm and dismiss calls of the last settings.recent_days days, per rule (every revision)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.settings.recent_days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self.sql.query("SELECT rule_id, action, COUNT(*) FROM learning_feedback WHERE created_at >= ? "
                              "AND action IN (?, ?) GROUP BY rule_id, action", (cutoff, *VERDICTS))
        recent: dict[str, dict[str, int]] = {}
        for rule_id, action, n in rows:
            entry = recent.setdefault(rule_id, {"confirmed": 0, "dismissed": 0})
            entry["confirmed" if action == "confirm_issue" else "dismissed"] += int(n)
        return recent

    def stats(self) -> dict[str, Any]:
        """Counts for Analytics: per rule, the reviewer agreement on its running revision and on
        earlier ones, the last 30 days, why findings were dismissed, the proposals and what the
        accepted ones changed. Ids and numbers only."""
        cfg = self.rules_config() or {}
        recent = self._recent()
        rules = []
        for rule in cfg.get("rules", []):
            rule_id = rule.get("rule_id")
            version = rule_version(cfg, rule_id)
            if version is None:
                continue
            verdicts = list(self._latest_verdicts(rule_id, version).values())
            confirmed = sum(v["action"] == "confirm_issue" for v in verdicts)
            dismissed = len(verdicts) - confirmed
            categories: dict[str, int] = {}
            for verdict in verdicts:
                if verdict["action"] == "dismiss_with_reason":
                    key = verdict["reason_category"] or "unspecified"
                    categories[key] = categories.get(key, 0) + 1
            rules.append({
                "rule_id": rule_id, "title": rule.get("title"), "rule_version": version,
                "official": self.is_official(rule_id), "reviewed": len(verdicts), "confirmed": confirmed,
                "dismissed": dismissed, "agreement_lower_bound": wilson_lower(confirmed, len(verdicts)),
                "dismiss_categories": categories,
                "rule_problem": sum(n for key, n in categories.items() if key in RULE_CATEGORIES),
                "data_problem": sum(n for key, n in categories.items() if key in ("data_entry_error", "wrong_reference_data")),
                "recent": recent.get(rule_id, {"confirmed": 0, "dismissed": 0}),
                "versions": self._versions(rule_id, version),
            })
        rules.sort(key=lambda item: (-(item["dismissed"]), item["rule_id"]))
        proposals = self.proposals()
        states: dict[str, int] = {}
        for proposal in proposals:
            states[proposal["state"]] = states.get(proposal["state"], 0) + 1
        fixes = self.sql.query(
            "SELECT rule_id, paths, fixed_count, approved_count FROM learning_fix_patterns WHERE fixed_count >= ? "
            "ORDER BY approved_count DESC, fixed_count DESC", (self.settings.fix_min_sample,))
        # What each confirmed revision changed: agreement on the revision reviewers disputed, and
        # on the one that replaced it (the rule running now).
        improvements = []
        for proposal in proposals:
            if proposal["state"] != "accepted":
                continue
            current = rule_version(cfg, proposal["rule_id"])
            if current is None or current == proposal["rule_version"]:
                continue
            improvements.append({"proposal_id": proposal["proposal_id"], "rule_id": proposal["rule_id"],
                                 "before": self._agreement(proposal["rule_id"], proposal["rule_version"]),
                                 "after": self._agreement(proposal["rule_id"], current)})
        return {
            "recent_days": self.settings.recent_days,
            # Which reason categories can propose a rule change, and of which kind: the page reads
            # this instead of keeping its own list.
            "categories": {category: proposal_kind(category) for category in REASON_CATEGORIES},
            "improvements": improvements,
            "settings": {"min_support": self.settings.min_support, "min_reviewers": self.settings.min_reviewers,
                         "min_lower_bound": self.settings.min_lower_bound, "fix_min_sample": self.settings.fix_min_sample,
                         "pattern_min_claims": self.settings.pattern_min_claims},
            "rules": rules,
            "proposal_states": states,
            "proposals": [{key: p[key] for key in ("proposal_id", "rule_id", "kind", "reason_category", "state",
                                                    "support", "reviewers", "lower_bound", "created_at")}
                          for p in proposals[:20]],
            "top_fixes": [{"rule_id": row[0], "paths": _paths(row[1]), "fixed": row[2], "approved": row[3]}
                          for row in fixes[:10]],
        }

    # ---------------------------------------------------------------- copilot

    def dismissal_pattern(self, rule_id: str) -> dict[str, Any] | None:
        """The most common reason reviewers dismissed this rule's running revision, once two
        reviewers or more gave it: a pattern building before it is a proposal."""
        version = rule_version(self.rules_config(), rule_id)
        if version is None:
            return None
        groups: dict[str, dict[str, Any]] = {}
        for verdict in self._latest_verdicts(rule_id, version).values():
            if verdict["action"] == "dismiss_with_reason" and verdict["reason_category"]:
                entry = groups.setdefault(verdict["reason_category"], {"claims": 0, "reviewers": set()})
                entry["claims"] += 1
                entry["reviewers"].add(verdict["reviewer"])
        best = max(groups.items(), key=lambda item: (len(item[1]["reviewers"]), item[1]["claims"]), default=None)
        if best is None or best[1]["claims"] < self.settings.pattern_min_claims:
            return None
        return {"rule_id": rule_id, "reason_category": best[0], "dismissed": best[1]["claims"],
                "reviewers": len(best[1]["reviewers"])}

    def review_first(self, limit: int | None = None) -> list[str]:
        """Claims still waiting for a reviewer whose results are least certain: a rule that could
        not decide, a result with a low (or unmeasured) confidence, a rule reviewers often dismiss.
        Reviewing these first teaches the most (uncertainty sampling); nothing is changed."""
        if self.claim_results is None:
            return []
        limit = self.settings.review_first if limit is None else limit
        cfg = self.rules_config() or {}
        dismiss_rate: dict[str, float] = {}
        for rule in cfg.get("rules", []):
            version = rule_version(cfg, rule.get("rule_id"))
            if version is None:
                continue
            agreement = self._agreement(rule["rule_id"], version)
            if agreement["reviewed"]:
                dismiss_rate[rule["rule_id"]] = agreement["dismissed"] / agreement["reviewed"]
        scored = []
        for claim_id, _state, results in self.claim_results():
            score = 0.0
            for result in results or []:
                status = result.get("status")
                if status == "UNABLE_TO_ASSESS":
                    score += self.settings.unable_weight
                elif status in ("FAIL", "PASS"):
                    confidence = result.get("confidence")
                    score += (self.settings.unmeasured_weight if not isinstance(confidence, (int, float))
                              else max(0.0, 1.0 - float(confidence)))
                score += dismiss_rate.get(result.get("rule_id"), 0.0)
            if score > self.settings.min_uncertainty:
                scored.append((round(score, 4), claim_id))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [claim_id for _score, claim_id in scored[:limit]]

    def hints(self, page: str, role: str, rule_id: str | None = None,
              rule_ids: list[str] | None = None) -> list[dict[str, Any]]:
        """What Blobby may say on a page: typed hints with ids, counts and paths only."""
        hints: list[dict[str, Any]] = []
        for one in [rule_id, *(rule_ids or [])]:
            if not one or any(h.get("rule_id") == one for h in hints):
                continue
            for pattern in self.fix_patterns(one)[:1]:
                hints.append({"kind": "fix_pattern", "rule_id": one, "paths": pattern["paths"],
                              "fixed": pattern["fixed"], "approved": pattern["approved"]})
            pattern = self.dismissal_pattern(one)
            if pattern is not None:
                hints.append({"kind": "dismissal_pattern", **pattern})
        hints = hints[:4]
        if page == "claims":
            claim_ids = self.review_first()
            if claim_ids:
                hints.append({"kind": "review_first", "claim_ids": claim_ids})
        if role == "administrator" and page in {"admin", "rules", "analytics", "dashboard"}:
            for proposal in self.proposals(include_closed=False)[:3]:
                hints.append({"kind": "proposal", "proposal_id": proposal["proposal_id"],
                              "rule_id": proposal["rule_id"], "state": proposal["state"],
                              "support": proposal["support"], "reviewers": proposal["reviewers"],
                              "reason_category": proposal["reason_category"]})
        if page == "analytics":
            worst = next((r for r in self.stats()["rules"] if r["reviewed"] >= self.settings.min_support
                          and r["dismissed"] > 0), None)
            if worst is not None:
                hints.append({"kind": "lowest_agreement", "rule_id": worst["rule_id"],
                              "reviewed": worst["reviewed"], "dismissed": worst["dismissed"]})
        return hints


__all__ = ["LearningError", "LearningService", "LearningSettings", "LearningStore", "POLICY_CATEGORIES",
           "AuditWriteError"]
