import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import BigInteger, Boolean, Enum as SAEnum, ForeignKey, Identity, Numeric, Text, text, SmallInteger
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base


class UserRole(str, enum.Enum):
    admin = "admin"
    reviewer = "reviewer"
    auditor = "auditor"


class User(Base):
    __tablename__ = "users"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    email: Mapped[str] = mapped_column(unique=True)          # citext in the DB: case-insensitive lookups
    display_name: Mapped[str]
    password_hash: Mapped[str]
    role: Mapped[UserRole] = mapped_column(
        SAEnum(UserRole, name="user_role", schema="app", create_type=False),   # type already exists in the DB
        default=UserRole.reviewer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    failed_logins: Mapped[int] = mapped_column(default=0)
    locked_until: Mapped[datetime | None]
    last_login_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))   # touched by a DB trigger
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)


class UserInvitation(Base):
    __tablename__ = "user_invitations"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    email: Mapped[str]
    display_name: Mapped[str]
    role: Mapped[UserRole] = mapped_column(
        SAEnum(UserRole, name="user_role", schema="app", create_type=False)
    )
    token_hash: Mapped[str] = mapped_column(unique=True)
    invited_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    expires_at: Mapped[datetime]
    accepted_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]
    accepted_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL"), unique=True
    )


class InvitationEmailOutbox(Base):
    __tablename__ = "invitation_email_outbox"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    invitation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("app.user_invitations.id", ondelete="CASCADE"),
        index=True,
    )
    recipient: Mapped[str]
    display_name: Mapped[str]
    encrypted_token: Mapped[str | None]
    status: Mapped[str] = mapped_column(Text, default="pending")
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    locked_until: Mapped[datetime | None]
    sent_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class Claim(Base):
    __tablename__ = "claims"
    __table_args__ = {"schema": "app"}

    claim_id: Mapped[str] = mapped_column(primary_key=True)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.ingestion_batches.id", ondelete="SET NULL"))
    split: Mapped[str | None]
    schema_version: Mapped[str]
    payload: Mapped[dict]                                    # JSONB
    payload_hash: Mapped[str]
    provider_id: Mapped[str | None]
    policy_id: Mapped[str | None]
    submission_date: Mapped[date | None]
    total_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))   # money is never float
    line_count: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    findings: Mapped[list["Finding"]] = relationship(back_populates="claim")
    patient_id: Mapped[str | None]
    member_id: Mapped[str | None]
    payer_id: Mapped[str | None]
    diagnosis_code: Mapped[str | None]
    currency: Mapped[str | None]
 

class Finding(Base):
    __tablename__ = "findings"
    __table_args__ = {"schema": "app"}

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)   # identity column in the DB
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("app.validation_runs.id"))
    claim_id: Mapped[str] = mapped_column(ForeignKey("app.claims.claim_id"))
    rule_id: Mapped[str]
    rule_version: Mapped[str]
    status: Mapped[str]
    severity: Mapped[str]
    affected_line_ids: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    evidence: Mapped[list] = mapped_column(JSONB, default=list)             # [{path, value}, ...]
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    requires_human_review: Mapped[bool] = mapped_column(Boolean, default=False)

    claim: Mapped["Claim"] = relationship(back_populates="findings")
    rule_source: Mapped[str | None]
    explanation: Mapped[str | None]
    corrective_action: Mapped[str | None]
    confidence_kind: Mapped[str | None]
    method: Mapped[str | None]
    finding_hash: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

class SourceFormat(str, enum.Enum):
    jsonl = "jsonl"
    csv = "csv"
    fhir = "fhir"
    dataset = "dataset"
    api = "api"


class IngestionBatch(Base):
    __tablename__ = "ingestion_batches"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    source_format: Mapped[SourceFormat] = mapped_column(
        SAEnum(SourceFormat, name="source_format", schema="app", create_type=False))
    fingerprint: Mapped[str] = mapped_column(unique=True)          # idempotency key, like the SQLite cache
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL"))
    claim_count: Mapped[int] = mapped_column(default=0)
    rejected_count: Mapped[int] = mapped_column(default=0)
    rejected: Mapped[list] = mapped_column(JSONB, default=list)
    fhir_findings: Mapped[Optional[Any]] = mapped_column(JSONB)
    warnings: Mapped[list] = mapped_column(JSONB, default=list)
    claim_order: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class RulesetVersion(Base):
    __tablename__ = "ruleset_versions"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    label: Mapped[str]
    content_hash: Mapped[str] = mapped_column(index=True)          # must equal the engine's ruleset_hash
    content: Mapped[dict]                                          # JSONB snapshot of rules + reference data
    note: Mapped[str | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)


class ValidationRun(Base):
    __tablename__ = "validation_runs"
    __table_args__ = {"schema": "app"}

    # The caller generates the id: it is the same value as the evaluation_id written in audit payloads.
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    ruleset_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.ruleset_versions.id"))
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.ingestion_batches.id", ondelete="SET NULL"))
    trigger_kind: Mapped[str]                                      # ingest | api | dataset | evaluation | recheck
    claim_count: Mapped[int] = mapped_column(default=0)
    started_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    finished_at: Mapped[datetime | None]
    latency_ms: Mapped[int | None]
    engine_version: Mapped[str | None]
    llm_provider: Mapped[str | None]
    llm_model: Mapped[str | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL"))







    # Paste into backend/src/db/models.py, below the existing classes (single-file option).
# Add SmallInteger to the existing sqlalchemy import line at the top of models.py:
#     from sqlalchemy import Boolean, Enum as SAEnum, ForeignKey, Numeric, SmallInteger, Text, text
# After this, models.py maps all 13 tables of the "app" schema:
#   users, refresh_tokens, ruleset_versions, ingestion_batches, claims, validation_runs, findings,
#   explanations, review_cases, review_decisions, ground_truth, eval_runs, eval_per_rule.
#
# Note: this schema has NO many-to-many join tables. Every relation is one-to-many (a foreign key on
# the "many" side). `findings` plays the role of the link between claims, rules and runs, with its own data.
# relationship() calls are optional Python conveniences; the ForeignKey columns are the real mapping.


class ReviewStatus(str, enum.Enum):
    open = "open"
    in_review = "in_review"
    needs_info = "needs_info"
    decided = "decided"


class ReviewAction(str, enum.Enum):
    confirm_issue = "confirm_issue"
    dismiss_with_reason = "dismiss_with_reason"
    request_information = "request_information"
    mark_corrected_for_recheck = "mark_corrected_for_recheck"


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="CASCADE"))
    family_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))     # rotation family
    token_hash: Mapped[str] = mapped_column(unique=True)                 # a hash, never the token itself
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    user_agent: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class Explanation(Base):
    __tablename__ = "explanations"
    __table_args__ = {"schema": "app"}

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    finding_id: Mapped[int] = mapped_column(ForeignKey("app.findings.id", ondelete="CASCADE"))
    provider: Mapped[str]
    model: Mapped[str | None]
    prompt_version: Mapped[str | None]
    explanation: Mapped[str]
    recommendation: Mapped[str | None]
    cited_evidence: Mapped[list] = mapped_column(JSONB, default=list)
    fallback_used: Mapped[bool] = mapped_column(Boolean)
    assessment: Mapped[dict | None]
    input_hash: Mapped[str | None]
    audit_idx: Mapped[int | None]                                        # audit.events.idx (no FK on purpose)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class ReviewCase(Base):
    __tablename__ = "review_cases"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.validation_runs.id", ondelete="CASCADE"))
    claim_id: Mapped[str] = mapped_column(ForeignKey("app.claims.claim_id", ondelete="CASCADE"))
    status: Mapped[ReviewStatus] = mapped_column(
        SAEnum(ReviewStatus, name="review_status", schema="app", create_type=False),
        server_default=text("'open'"))
    priority: Mapped[int] = mapped_column(SmallInteger, default=3)       # 1 = most urgent
    escalation_reasons: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL"))
    opened_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    closed_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))   # touched by a DB trigger


class ReviewDecision(Base):
    __tablename__ = "review_decisions"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.review_cases.id", ondelete="CASCADE"))
    finding_id: Mapped[int] = mapped_column(ForeignKey("app.findings.id", ondelete="RESTRICT"))
    claim_id: Mapped[str]
    rule_id: Mapped[str]
    action: Mapped[ReviewAction] = mapped_column(
        SAEnum(ReviewAction, name="review_action", schema="app", create_type=False))
    reason: Mapped[str]                                                  # readable feedback
    reason_hash: Mapped[str]                                             # sha256(reason), also in the audit payload
    original_status: Mapped[str]
    reviewer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("app.users.id"))
    corrected_fields: Mapped[dict | None]
    audit_idx: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    # immutable: a DB trigger rejects UPDATE/DELETE, a correction is a NEW row


class GroundTruth(Base):
    __tablename__ = "ground_truth"
    __table_args__ = {"schema": "app"}

    split: Mapped[str] = mapped_column(primary_key=True)                 # composite primary key
    claim_id: Mapped[str] = mapped_column(primary_key=True)
    rule_id: Mapped[str] = mapped_column(primary_key=True)
    expected_status: Mapped[str]
    expected_affected_line_ids: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)


class EvalRun(Base):
    __tablename__ = "eval_runs"
    __table_args__ = {"schema": "app"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          server_default=text("gen_random_uuid()"))
    split: Mapped[str]
    ruleset_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.ruleset_versions.id"))
    validation_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.validation_runs.id", ondelete="SET NULL"))
    claim_count: Mapped[int]
    macro_f1: Mapped[Decimal | None] = mapped_column(Numeric(6, 5))
    false_positive_rate: Mapped[Decimal | None] = mapped_column(Numeric(6, 5))
    valid_claim_preservation: Mapped[Decimal | None] = mapped_column(Numeric(6, 5))
    latency_p50_ms: Mapped[int | None]
    latency_p95_ms: Mapped[int | None]
    metrics: Mapped[dict] = mapped_column(default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))


class EvalPerRule(Base):
    __tablename__ = "eval_per_rule"
    __table_args__ = {"schema": "app"}

    eval_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app.eval_runs.id", ondelete="CASCADE"), primary_key=True)
    rule_id: Mapped[str] = mapped_column(primary_key=True)
    tp: Mapped[int]
    fp: Mapped[int]
    fn: Mapped[int]
    tn: Mapped[int]
    precision_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 5))
    recall_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 5))
    f1_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 5))