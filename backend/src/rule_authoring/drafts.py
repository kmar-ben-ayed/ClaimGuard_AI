"""Persistent records of rule drafts (SQLite), from submission to activation.

A draft holds everything needed to resume or audit it: the rule text, the
author's answers and confirmed examples, the latest proposal and check report,
and a short event history.

    queued -> drafting -> checking -> awaiting_confirmation -> active
                  |           |
                  +-----------+--> awaiting_author (a question) -> queued -> ...

Any open draft can end as rejected or cancelled.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from db.sql import Sql

from .edge_cases import LabelledCase

QUEUED = "queued"
DRAFTING = "drafting"
CHECKING = "checking"
AWAITING_AUTHOR = "awaiting_author"
AWAITING_CONFIRMATION = "awaiting_confirmation"
ACTIVE = "active"
REJECTED = "rejected"
CANCELLED = "cancelled"

RUNNING_STATES = {QUEUED, DRAFTING, CHECKING}
OPEN_STATES = RUNNING_STATES | {AWAITING_AUTHOR, AWAITING_CONFIRMATION}

CLARIFICATION = "clarification"
CASE = "case"
# The drafter is stuck: the author is asked for example claims with the outcome they expect.
EXAMPLE = "example"
# What missing or unknown data gives in one situation (missing_data.py): one outcome for every
# test claim of the situation, or "it depends".
SITUATION = "situation"
# Drafting stopped (time limit, the drafter gave up or failed): the admin chooses what next,
# a draft that passed every check, more drafting time, example claims, or cancelling.
CHOICE = "choice"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Question:
    question_id: str
    # CLARIFICATION (free text), CASE (pick the outcome of a claim), EXAMPLE (give example claims)
    # or SITUATION (pick the outcome of every claim in a missing-data situation)
    kind: str
    text: str
    case: dict[str, Any] | None = None
    answer: str | None = None
    answered_by: str | None = None
    # For a clarification or a situation: the answers the author can pick.
    options: list[str] = field(default_factory=list)
    # For a situation: {"text": ..., "cases": [{"description", "claim", "drafted_rule_says"}]}.
    situation: dict[str, Any] | None = None
    # For a choice: what each option does, in the order of "options":
    # {"action": "use" | "more" | "examples" | "cancel", "draft": index in Draft.good_drafts}.
    choice: list[dict[str, Any]] | None = None


@dataclass
class Draft:
    draft_id: str
    rule_id: str
    kind: str  # "new" or "revision"
    rule: dict[str, Any]  # title, severity, logic, corrective_action
    author: str
    state: str = QUEUED
    created_at: str = field(default_factory=now)
    updated_at: str = field(default_factory=now)
    rounds: int = 0
    # Rounds since the author last gave new information (an answer or a correction). The
    # round limit applies to these: each correction is a new task, not another failed try.
    rounds_since_input: int = 0
    questions: list[Question] = field(default_factory=list)
    author_answers: list[dict[str, str]] = field(default_factory=list)
    examples: list[LabelledCase] = field(default_factory=list)
    feedback: list[str] = field(default_factory=list)
    proposal: dict[str, Any] | None = None  # spec, intent, assumptions
    # The last draft the checks saw ({"draft": sheet or spec, "passed_checks": bool}): the next
    # round starts from it and changes only what the corrections or the problems require.
    last_draft: dict[str, Any] | None = None
    # Drafts that disagree, kept while the author answers the questions that tell them apart.
    candidates: list[dict[str, Any]] = field(default_factory=list)
    report: dict[str, Any] | None = None
    outcome_reason: str = ""
    provenance: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, str]] = field(default_factory=list)
    # Handed to a technical manager because the rule could not be generated: who, when.
    escalations: list[dict[str, str]] = field(default_factory=list)
    # Every draft that passed every check, kept so a good draft is never lost when a later one
    # goes wrong ({"proposal", "at", "round"}); the admin can choose one when drafting stops.
    good_drafts: list[dict[str, Any]] = field(default_factory=list)
    # When the admin last gave the drafter something new (submitted, answered, corrected, chose
    # to keep drafting): the drafting time limit counts from here.
    input_at: str = field(default_factory=now)
    # Outcomes the admin dropped by choosing a draft that disagrees with them ({"description",
    # "claim_key", "expected_status"}): kept for the record, never asked again.
    waived: list[dict[str, Any]] = field(default_factory=list)
    # The proposal is a good draft the admin chose: it goes to their review as it is, without
    # new questions (they chose it over drafting more). A new draft or new input clears it.
    chosen: bool = False

    @property
    def is_open(self) -> bool:
        return self.state in OPEN_STATES

    def open_questions(self) -> list[Question]:
        return [question for question in self.questions if question.answer is None]

    def log(self, event: str, detail: str = "") -> None:
        self.events.append({"at": now(), "event": event, "detail": detail[:500]})

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["examples"] = [example.to_json() for example in self.examples]
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Draft":
        data = dict(data)
        data["questions"] = [Question(**question) for question in data.get("questions", [])]
        data["examples"] = [LabelledCase.from_json(example) for example in data.get("examples", [])]
        return cls(**data)


DRAFTS_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS rule_drafts (
    draft_id TEXT PRIMARY KEY, rule_id TEXT NOT NULL, state TEXT NOT NULL,
    created_at TEXT NOT NULL, record TEXT NOT NULL);
"""


class DraftStore:
    """Rule drafts in PostgreSQL (or a SQLite file, for offline tools)."""

    def __init__(self, target: Path | str, on_saved: Callable[[Any, dict[str, Any] | None, Draft], None] | None = None):
        self.sql = Sql(target)
        self.sql.create_sqlite_tables(DRAFTS_SQLITE_SCHEMA)
        # Called inside the save's transaction with (db, the draft as it was stored, the draft
        # now), so a state change and its live event commit together (api_app/realtime/drafting.py).
        self.on_saved = on_saved

    def save(self, draft: Draft) -> Draft:
        draft.updated_at = now()
        record = json.dumps(draft.to_json(), ensure_ascii=False)
        with self.sql.transaction() as db:
            before = None
            if self.on_saved is not None and self.sql.postgres:
                row = db.one("SELECT record FROM rule_drafts WHERE draft_id = ? FOR UPDATE", (draft.draft_id,))
                before = json.loads(row[0]) if row is not None else None
                self.on_saved(db, before, draft)
            db.execute(
                "INSERT INTO rule_drafts (draft_id, rule_id, state, created_at, record) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (draft_id) DO UPDATE SET state = excluded.state, record = excluded.record",
                (draft.draft_id, draft.rule_id, draft.state, draft.created_at, record),
            )
        return draft

    def get(self, draft_id: str) -> Draft | None:
        rows = self._query("SELECT record FROM rule_drafts WHERE draft_id = ?", (draft_id,))
        return Draft.from_json(json.loads(rows[0][0])) if rows else None

    def list(self, limit: int = 50) -> list[Draft]:
        rows = self._query("SELECT record FROM rule_drafts ORDER BY created_at DESC LIMIT ?", (limit,))
        return [Draft.from_json(json.loads(row[0])) for row in rows]

    def open_draft_for(self, rule_id: str) -> Draft | None:
        placeholders = ",".join("?" for _ in OPEN_STATES)
        rows = self._query(
            f"SELECT record FROM rule_drafts WHERE rule_id = ? AND state IN ({placeholders})",
            (rule_id, *sorted(OPEN_STATES)),
        )
        return Draft.from_json(json.loads(rows[0][0])) if rows else None

    def count_created_since(self, timestamp: str) -> int:
        return self._query("SELECT COUNT(*) FROM rule_drafts WHERE created_at >= ?", (timestamp,))[0][0]

    def rule_ids(self) -> list[str]:
        return [row[0] for row in self._query("SELECT DISTINCT rule_id FROM rule_drafts", ())]

    def reject_interrupted(self) -> list[Draft]:
        """On startup: drafts that were mid-run when the server stopped cannot be trusted."""
        placeholders = ",".join("?" for _ in RUNNING_STATES)
        rows = self._query(
            f"SELECT record FROM rule_drafts WHERE state IN ({placeholders})", tuple(sorted(RUNNING_STATES))
        )
        interrupted = []
        for row in rows:
            draft = Draft.from_json(json.loads(row[0]))
            draft.state = REJECTED
            draft.outcome_reason = "interrupted by a server restart; submit the rule again"
            draft.log("rejected", draft.outcome_reason)
            interrupted.append(self.save(draft))
        return interrupted

    def _query(self, sql: str, parameters: tuple) -> list[tuple]:
        return self.sql.query(sql, parameters)
