from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClaimRequest(StrictModel):
    claim: dict[str, Any]


class ClaimsBatchRequest(StrictModel):
    claims: list[dict[str, Any]] = Field(min_length=1, max_length=100)


class TextIngestRequest(StrictModel):
    text: str = Field(min_length=1)


class FhirValidateRequest(StrictModel):
    bundle: dict[str, Any] | list[Any] | None = None
    text: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def require_one_input(self):
        if (self.bundle is None) == (self.text is None):
            raise ValueError("Provide exactly one of 'bundle' or 'text'")
        return self


class FhirIngestRequest(TextIngestRequest):
    sidecar_split: Literal["development", "validation", "stress"] | None = None


class CsvIngestRequest(StrictModel):
    files: dict[str, str]


class IngestJobRequest(StrictModel):
    """POST /api/v1/ingest/jobs: the same content as /ingest/jsonl, /ingest/csv or /ingest/fhir."""
    format: Literal["jsonl", "csv", "fhir"]
    text: str | None = Field(default=None, min_length=1)
    files: dict[str, str] | None = None
    sidecar_split: Literal["development", "validation", "stress"] | None = None

    @model_validator(mode="after")
    def content_matches_format(self):
        if self.format == "csv":
            if self.files is None or self.text is not None:
                raise ValueError("format csv takes files (and no text)")
        elif self.text is None or self.files is not None:
            raise ValueError(f"format {self.format} takes text (and no files)")
        if self.sidecar_split is not None and self.format != "fhir":
            raise ValueError("sidecar_split is for format fhir only")
        return self


class ExplainJobRequest(StrictModel):
    """POST /api/v1/explanations/jobs: explain every FAIL / UNABLE_TO_ASSESS finding of these claims."""
    claim_ids: list[str] = Field(min_length=1, max_length=200)


RULE_ID_PATTERN = r"^R\d{3,}$"


class ExplanationRequest(StrictModel):
    claim: dict[str, Any]
    rule_id: str = Field(pattern=RULE_ID_PATTERN, max_length=32)
    provider: Literal["mock", "openai"] = "openai"


class EvidenceRequest(StrictModel):
    claim: dict[str, Any]
    rule_id: str = Field(pattern=RULE_ID_PATTERN, max_length=32)


class DocumentUploadRequest(StrictModel):
    attachment_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    filename: str = Field(min_length=1, max_length=255)
    # 3 MB of raw PDF is about 4.2 million base64 characters.
    content_base64: str = Field(min_length=1, max_length=4_300_000)


class ReviewDecisionRequest(StrictModel):
    claim_id: str = Field(min_length=1, max_length=128)
    rule_id: str = Field(pattern=RULE_ID_PATTERN, max_length=32)
    action: Literal[
        "confirm_issue",
        "dismiss_with_reason",
        "request_information",
        "mark_corrected_for_recheck",
    ]
    reason: str = Field(min_length=1, max_length=2000)
    created_at: datetime
    original_status: Literal[
        "PASS", "FAIL", "UNABLE_TO_ASSESS", "NOT_APPLICABLE", "NOT_IMPLEMENTED"
    ]
    # A dismissal can say what the rule should have given and why (docs/LEARNING.md). Optional,
    # so older clients still work; only dismissals that give both are counted as disagreement.
    expected_status: Literal["PASS", "FAIL", "UNABLE_TO_ASSESS", "NOT_APPLICABLE"] | None = None
    reason_category: Literal[
        "implementation_mismatch",
        "rule_too_strict",
        "missing_exception",
        "data_entry_error",
        "wrong_reference_data",
        "other",
    ] | None = None

    @field_validator("reason")
    @classmethod
    def reject_whitespace_only(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @model_validator(mode="after")
    def disagreement_only_on_dismissal(self):
        if self.action != "dismiss_with_reason" and (self.expected_status or self.reason_category):
            raise ValueError("expected_status and reason_category belong to a dismissal")
        if self.expected_status is not None and self.expected_status == self.original_status:
            raise ValueError("expected_status must differ from the status the rule gave")
        return self


class ClaimDecisionRequest(StrictModel):
    """A reviewer's decision on a whole claim. "reopen" withdraws the previous one."""

    decision: Literal["approve", "reject", "reopen"]
    reason: str = Field(min_length=1, max_length=2000)
    created_at: datetime

    @field_validator("reason")
    @classmethod
    def reject_whitespace_only(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class WorkflowDecisionRequest(StrictModel):
    decision: Literal["approve", "reject"]
    reason: str = Field(min_length=1, max_length=2000)
    notes: str = Field(default="", max_length=2000)

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("notes")
    @classmethod
    def trim_notes(cls, value: str) -> str:
        return value.strip()


class InformationRequestCreate(StrictModel):
    physician_name: str = Field(min_length=1, max_length=200)
    recipient_reference: str = Field(min_length=1, max_length=254)
    message: str = Field(min_length=1, max_length=4000)
    reason: str = Field(min_length=1, max_length=2000)
    findings: list[str] = Field(default_factory=list, max_length=50)
    due_date: str | None = Field(default=None, max_length=32)

    @field_validator("physician_name", "recipient_reference", "message", "reason")
    @classmethod
    def nonblank_request_values(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class PhysicianResponseCreate(StrictModel):
    response: str = Field(min_length=1, max_length=4000)
    sender_reference: str | None = Field(default=None, max_length=254)

    @field_validator("response")
    @classmethod
    def nonblank_response_values(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("sender_reference")
    @classmethod
    def trim_sender_reference(cls, value: str | None) -> str | None:
        value = value.strip() if value is not None else None
        return value or None


class ClaimOverrideRequest(StrictModel):
    claim: dict[str, Any]
    justification: str = Field(min_length=1, max_length=2000)

    @field_validator("justification")
    @classmethod
    def nonblank_justification(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class ExampleClaim(StrictModel):
    """A claim (in the claim format) and the outcome the author expects the rule to give it."""

    claim: dict[str, Any]
    expected_status: Literal["PASS", "FAIL", "UNABLE_TO_ASSESS", "NOT_APPLICABLE"]


class RuleDraftRequest(StrictModel):
    """A rule in English. Leave rule_id empty for a new rule; give it to revise an existing one."""

    rule_id: str | None = Field(default=None, pattern=RULE_ID_PATTERN, max_length=32)
    title: str = Field(min_length=3, max_length=120)
    severity: Literal["low", "medium", "high"]
    logic: str = Field(min_length=10, max_length=2000)
    corrective_action: str = Field(min_length=3, max_length=500)
    # Optional: claims with the outcome the rule must give them, shown to the drafter from the start.
    examples: list[ExampleClaim] = Field(default_factory=list, max_length=10)

    @field_validator("title", "logic", "corrective_action")
    @classmethod
    def strip_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class DraftAnswerRequest(StrictModel):
    question_id: str = Field(min_length=1, max_length=32)
    answer: str = Field(min_length=1, max_length=1000)


class CaseVerdict(StrictModel):
    case_id: str = Field(min_length=1, max_length=64)
    expected_status: Literal["PASS", "FAIL", "UNABLE_TO_ASSESS", "NOT_APPLICABLE"]


class DraftCorrectionsRequest(StrictModel):
    """The author's verdicts on a draft's generated test claims."""

    corrections: list[CaseVerdict] = Field(min_length=1, max_length=100)


class DraftExamplesRequest(StrictModel):
    """Example claims answering a stuck drafter's request."""

    examples: list[ExampleClaim] = Field(min_length=1, max_length=10)


class LoginRequest(StrictModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)
    # Keep the session cookie after the browser closes (until the session's 8 hours end).
    remember: bool = False
    # The second step, for accounts that use one: an authenticator code or a recovery code.
    code: str | None = Field(default=None, max_length=32)


class TwoStepCodeRequest(StrictModel):
    code: str = Field(min_length=6, max_length=32)


class UserCreateRequest(StrictModel):
    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=128)
    role: Literal["auditor", "reviewer", "administrator"]
    password: str = Field(min_length=1, max_length=256)

    @field_validator("display_name")
    @classmethod
    def nonblank_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class UserUpdateRequest(StrictModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    role: Literal["auditor", "reviewer", "administrator"] | None = None
    active: bool | None = None


class PasswordResetRequest(StrictModel):
    password: str = Field(min_length=1, max_length=256)


class InvitationCreateRequest(StrictModel):
    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=120)
    role: Literal["auditor", "reviewer"]  # invitations never grant administrator access


class InvitationAcceptRequest(StrictModel):
    token: str = Field(min_length=32, max_length=256)
    display_name: str = Field(default="", max_length=120)
    password: str = Field(min_length=1, max_length=256)


class LearningDraftRequest(StrictModel):
    """Start a proposal's revision draft; a policy proposal needs the rule's new text."""

    logic: str | None = Field(default=None, min_length=10, max_length=2000)

    @field_validator("logic")
    @classmethod
    def nonblank_logic(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if len(value) < 10:
            raise ValueError("must be at least 10 characters")
        return value
