"""Live events from background jobs (docs/REALTIME.md, "Jobs").

    job.state          a job's state and counts (on the owner's `jobs` topic)
    job.progress       one record decided: its claim id and status counts, or a reject code
    explanation.stage  an explanation is ready for a claim's finding, and where it came from
                       (on `claim:<id>`): "fallback" first, then "llm" once a model explanation
                       passed the guards. Never the text: the page fetches it over REST.
"""

from __future__ import annotations

from typing import Literal

from .events import EventData, EventType, Id, register

JobKind = Literal["ingest", "explain"]
JobState = Literal["queued", "running", "succeeded", "failed"]
# Why a job failed, as a code; GET /api/v1/jobs/{job_id} explains it in words.
Failure = Literal["interrupted", "claim_under_review", "invalid_upload", "too_many_claims", "audit_unavailable",
                  "database_unavailable", "internal_error"]
# The upload's reject codes (api_app/services.py), lowercased.
RejectReason = Literal["invalid_record", "envelope_invalid", "duplicate_claim_id", "parse_error", "fhir_invalid",
                       "fhir_malformed", "claim_not_found", "other"]
REJECT_REASONS = set(RejectReason.__args__)


class JobStateChanged(EventData):
    job_id: Id
    kind: JobKind
    state: JobState
    total: int
    processed: int
    accepted: int
    rejected: int
    explained_llm: int
    explained_fallback: int
    failure: Failure | None = None


class JobProgress(EventData):
    job_id: Id
    index: int
    claim_id: Id | None = None
    outcome: Literal["accepted", "rejected", "explained"]
    failed: int = 0
    unable: int = 0
    passed: int = 0
    reason: RejectReason | None = None


class ExplanationStage(EventData):
    claim_id: Id
    rule_id: Id
    source: Literal["fallback", "llm"]
    job_id: Id | None = None


register(EventType("job.state", JobStateChanged, ("jobs",)))
register(EventType("job.progress", JobProgress, ("jobs",)))
register(EventType("explanation.stage", ExplanationStage, ("claim",)))


def reject_code(reason: object) -> str:
    code = str(reason or "").lower()
    return code if code in REJECT_REASONS else "other"
