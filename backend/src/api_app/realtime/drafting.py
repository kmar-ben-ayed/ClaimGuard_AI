"""Live events from rule drafting, on the administrator-only rules.drafts topic (docs/REALTIME.md).

The admin panel's draft view no longer polls: it gets an event as the draft moves and fetches
the draft over REST. Events carry ids, state and step names, and numbers. Never the rule's text,
example claims, question text, answers, corrections or anything the model wrote.

    draft.state            every state change (published in the save's own transaction)
    draft.step             each drafter turn: its action and counts
    draft.check_result     each plain-code check: its name and pass/fail
    draft.question_waiting a new question for the admin (ids only)
    draft.choice_waiting   drafting stopped: the admin chooses what next (ids only)
    learning.proposal      a revision proposed from reviewers' dismissals changed state (docs/LEARNING.md)

A failure to publish is logged and never stops drafting; the panel's fallback poll covers it.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from .events import EventData, EventRefused, EventType, Id, publish, publish_now, register

log = logging.getLogger("claimguard.realtime")

TOPIC = "rules.drafts"
DraftState = Literal["queued", "drafting", "checking", "awaiting_author", "awaiting_confirmation", "active",
                     "rejected", "cancelled"]
Action = Literal["check", "try", "ask_author", "propose", "unsupported", "invalid"]
CheckName = Literal["fields_and_types", "author_examples", "independent_reading", "not_constant", "dataset_dry_run"]
CHOICE = "choice"


class DraftStateChanged(EventData):
    draft_id: Id
    rule_id: Id
    state: DraftState
    previous: DraftState | None = None
    round: int
    open_questions: int


class DraftStep(EventData):
    draft_id: Id
    rule_id: Id
    round: int
    turn: int
    action: Action
    ok: bool
    problems: int


class DraftCheckResult(EventData):
    draft_id: Id
    rule_id: Id
    round: int
    check: CheckName
    passed: bool


class DraftWaiting(EventData):
    draft_id: Id
    question_id: Id


register(EventType("draft.state", DraftStateChanged, (TOPIC,)))
register(EventType("draft.step", DraftStep, (TOPIC,)))
register(EventType("draft.check_result", DraftCheckResult, (TOPIC,)))
register(EventType("draft.question_waiting", DraftWaiting, (TOPIC,)))
register(EventType("draft.choice_waiting", DraftWaiting, (TOPIC,)))


class ProposalChanged(EventData):
    proposal_id: Id
    rule_id: Id
    state: Literal["open", "drafting", "ready", "accepted", "rejected", "superseded"]


register(EventType("learning.proposal", ProposalChanged, (TOPIC,)))


def _open_ids(questions: list[Any]) -> dict[str, str]:
    """question id -> kind, for the questions still waiting for an answer."""
    opened = {}
    for question in questions:
        get = question.get if isinstance(question, dict) else lambda key, q=question: getattr(q, key, None)
        if get("answer") is None:
            opened[get("question_id")] = get("kind")
    return opened


def draft_saved(db, before: dict[str, Any] | None, draft) -> None:
    """DraftStore.on_saved: a state change and each newly waiting question, in the save's transaction."""
    try:
        now_open = _open_ids(draft.questions)
        before_open = _open_ids(before.get("questions", [])) if before else {}
        previous = before.get("state") if before else None
        if previous != draft.state:
            publish(db, "draft.state", TOPIC, {"draft_id": draft.draft_id, "rule_id": draft.rule_id, "state": draft.state,
                                               "previous": previous, "round": draft.rounds, "open_questions": len(now_open)})
        for question_id, kind in now_open.items():
            if question_id not in before_open:
                publish(db, "draft.choice_waiting" if kind == CHOICE else "draft.question_waiting", TOPIC,
                        {"draft_id": draft.draft_id, "question_id": question_id})
    except EventRefused:  # our own schema refused it: a bug to fix, never a reason to lose the save
        log.exception("A rule-draft event did not fit its schema; the draft was saved without it")


class DraftEvents:
    """RuleAuthoringService.events: the drafter's turns and the checks, published as they happen."""

    def __init__(self, sql):
        self.sql = sql

    def _publish(self, type: str, data: dict[str, Any]) -> None:
        try:
            publish_now(self.sql, type, TOPIC, data)
        except Exception:  # PostgreSQL down, or a schema bug: drafting goes on; the panel polls
            log.warning("Could not publish %s; the admin panel falls back to polling", type)

    def step(self, draft, turn: dict[str, Any]) -> None:
        self._publish("draft.step", {"draft_id": draft.draft_id, "rule_id": draft.rule_id, "round": draft.rounds, **turn})

    def proposal(self, proposal_id: str, rule_id: str, state: str) -> None:
        """LearningService.on_proposal_changed: published after the change is saved (own transaction)."""
        self._publish("learning.proposal", {"proposal_id": proposal_id, "rule_id": rule_id, "state": state})

    def checked(self, draft, report) -> None:
        for check in report.checks:
            self._publish("draft.check_result", {"draft_id": draft.draft_id, "rule_id": draft.rule_id,
                                                 "round": draft.rounds, "check": check.name, "passed": bool(check.passed)})
