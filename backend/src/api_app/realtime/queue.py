"""Live events from the review queue and each claim's workflow (docs/REALTIME.md, "Queue and workflow").

    claim.ingested    a claim was stored by an upload (new, or replaced): its workflow state and
                      review priority
    claim.evaluated   a reviewer's edit or rerun gave the claim new rule results
    workflow.changed  a workflow transition: the new state, the one before, the review priority
    queue.bulk_changed one upload stored more claims than QUEUE_EVENTS_PER_UPLOAD: refetch the queue

Each is published on `queue` and on the claim's own `claim:<id>`, in the transaction that stores
the change (the outbox), so an event never announces something that did not commit. They carry
the claim id, states and counts only; the queue fetches anything else over REST.

The review priority is the queue's own ordering: failed results first, then unable-to-assess
(failed * 100 + unable). States are the workflow's own, lowercased.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from keys import unseal_json

from .events import ID_PATTERN, EventData, EventRefused, EventType, publish, register

log = logging.getLogger("claimguard.realtime")

WorkflowState = Literal["pending_review", "waiting_for_information", "information_received", "ready_to_submit",
                        "rejected"]
WORKFLOW_STATES = set(WorkflowState.__args__)
# Past this many claims in one upload, one queue.bulk_changed replaces the per-claim events.
QUEUE_EVENTS_PER_UPLOAD = 100
# Workflow events after which the claim's rule results are new.
EVALUATING_EVENTS = {"claim_override", "claim_revalidated"}


class ClaimQueued(EventData):
    state: WorkflowState
    review_priority: int
    failed: int
    unable: int


class ClaimIngested(ClaimQueued):
    replaced: bool = False


class WorkflowChanged(EventData):
    state: WorkflowState
    previous: WorkflowState | None = None
    review_priority: int | None = None
    failed: int | None = None
    unable: int | None = None


class QueueBulkChanged(EventData):
    count: int


register(EventType("claim.ingested", ClaimIngested, ("queue", "claim")))
register(EventType("claim.evaluated", ClaimQueued, ("queue", "claim")))
register(EventType("workflow.changed", WorkflowChanged, ("queue", "claim")))
register(EventType("queue.bulk_changed", QueueBulkChanged, ("queue",)))


def priority(results: list[dict[str, Any]] | None) -> dict[str, int]:
    """failed, unable and review_priority (the queue's ordering) of one claim's rule results."""
    failed = sum(1 for result in results or [] if result.get("status") == "FAIL")
    unable = sum(1 for result in results or [] if result.get("status") == "UNABLE_TO_ASSESS")
    return {"failed": failed, "unable": unable, "review_priority": failed * 100 + unable}


def state_word(state: str | None) -> str | None:
    """The workflow's state as the events spell it (lowercase), or None for anything else."""
    word = str(state or "").lower()
    return word if word in WORKFLOW_STATES else None


def _both(db, type: str, claim_id: str, data: dict[str, Any]) -> None:
    """The same event on the queue and on the claim's own topic."""
    publish(db, type, "queue", data, claim_id=claim_id)
    publish(db, type, f"claim:{claim_id}", data, claim_id=claim_id)


def _stored_results(db, claim_id: str) -> list[dict[str, Any]] | None:
    row = db.one("SELECT evaluation FROM claims WHERE claim_id = ?", (claim_id,))
    return unseal_json(row[0], f"claims/{claim_id}/evaluation") if row else None


def claims_ingested(db, stored: dict[str, Any]) -> None:
    """IngestionStore.on_saved: claim.ingested for each stored claim, in the upload's transaction."""
    try:
        claims = [claim["claim_id"] for claim in stored.get("claims", []) if re.fullmatch(ID_PATTERN, str(claim.get("claim_id")))]
        if len(claims) > QUEUE_EVENTS_PER_UPLOAD:
            publish(db, "queue.bulk_changed", "queue", {"count": len(claims)})
            return
        replaced = set(stored.get("replaced_claims", []))
        states = {}
        if claims:
            rows = db.execute(f"SELECT claim_id, state FROM claim_workflow WHERE claim_id IN ({', '.join('?' for _ in claims)})",
                              claims)
            states = {claim_id: state for claim_id, state in rows}
        for claim_id in claims:
            # A claim replaced by an upload is back in review (guard_upload); a new one starts there.
            state = state_word(states.get(claim_id)) or "pending_review"
            _both(db, "claim.ingested", claim_id, {"state": state, "replaced": claim_id in replaced,
                                                   **priority(stored.get("evaluations", {}).get(claim_id))})
    except EventRefused:  # our own schema refused it: a bug to fix, never a reason to lose the upload
        log.exception("A claim.ingested event did not fit its schema; the upload was stored without it")


def workflow_saved(db, claim_id: str, previous: str | None, state: str, record: dict[str, Any]) -> None:
    """ReviewWorkflowStore.on_saved: workflow.changed (and claim.evaluated after an edit or a rerun),
    in the transaction that saves the workflow."""
    if not re.fullmatch(ID_PATTERN, claim_id) or state_word(state) is None:
        return
    try:
        results = record.get("latest_evaluation")
        if results is None:
            results = _stored_results(db, claim_id)  # None for a claim that was never uploaded
        counts = priority(results) if results is not None else {}
        _both(db, "workflow.changed", claim_id, {"state": state_word(state), "previous": state_word(previous), **counts})
        last = (record.get("history") or [{}])[-1]
        evaluated = last.get("event_type") in EVALUATING_EVENTS or (
            last.get("event_type") == "workflow_action_undone" and last.get("undone_event") == "claim_override")
        if evaluated and counts:
            _both(db, "claim.evaluated", claim_id, {"state": state_word(state), **counts})
    except EventRefused:
        log.exception("A workflow event did not fit its schema; the workflow was saved without it")
