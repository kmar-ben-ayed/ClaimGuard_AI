from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from AI_agent.confidence import assess
from db.claim_data import claim_row
from db.models import (
    Claim,
    Explanation,
    Finding,
    IngestionBatch,
    ReviewAction,
    ReviewCase,
    ReviewDecision,
    ReviewStatus,
    RulesetVersion,
    SourceFormat,
    ValidationRun,
)
from rule_engine.ruleset_hash import ruleset_hash


class IngestionStoreError(RuntimeError):
    status_code = 503
    code = "ingestion_store_unavailable"


class IngestionConflictError(IngestionStoreError):
    status_code = 409
    code = "claim_id_conflict"


def _run_summary(fingerprint: str, response: dict[str, Any]) -> dict[str, Any]:
    accepted = len(response.get("claims", []))
    rejected = len(response.get("rejected", []))
    status_counts = {
        "PASS": 0,
        "FAIL": 0,
        "UNABLE_TO_ASSESS": 0,
        "NOT_APPLICABLE": 0,
        "NOT_IMPLEMENTED": 0,
    }
    rule_counts: dict[str, dict[str, int]] = {}
    for results in response.get("evaluations", {}).values():
        for result in results:
            status = result.get("status", "NOT_IMPLEMENTED")
            status_counts[status] = status_counts.get(status, 0) + 1
            rule_id = result.get("rule_id", "UNKNOWN")
            counts = rule_counts.setdefault(
                rule_id,
                {
                    "PASS": 0,
                    "FAIL": 0,
                    "UNABLE_TO_ASSESS": 0,
                    "NOT_APPLICABLE": 0,
                    "NOT_IMPLEMENTED": 0,
                },
            )
            counts[status] = counts.get(status, 0) + 1
    return {
        "run_id": response["batch_id"],
        "source": fingerprint.split(":", 1)[0].upper(),
        "accepted_claims": accepted,
        "rejected_records": rejected,
        "total_records": accepted + rejected,
        "status": "completed",
        "status_counts": status_counts,
        "rule_counts": rule_counts,
    }


class PgIngestionStore:
    """PostgreSQL row store implementing the legacy ingestion-store interface."""

    def __init__(self, engine):
        self.engine = engine

    def get_active_ruleset_snapshot(self) -> dict[str, Any]:
        try:
            with Session(self.engine) as session:
                snapshot = session.scalar(
                    select(RulesetVersion.content)
                    .where(RulesetVersion.is_active.is_(True))
                    .limit(1)
                )
            if not isinstance(snapshot, dict):
                raise IngestionStoreError("No active PostgreSQL ruleset is seeded")
            return deepcopy(snapshot)
        except IngestionStoreError:
            raise
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not load the active ruleset snapshot") from error

    def get_active_engine_rules(self) -> dict[str, Any]:
        snapshot = self.get_active_ruleset_snapshot()
        try:
            return {
                name: deepcopy(snapshot[name])
                for name in ("rules", "policies", "services")
            }
        except KeyError as error:
            raise IngestionStoreError(
                f"Active ruleset snapshot is missing {error.args[0]!r}"
            ) from error

    def activate_ruleset(
        self,
        snapshot: dict[str, Any],
        *,
        created_by: UUID | str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        if not all(
            key in snapshot
            for key in (
                "rules",
                "policies",
                "services",
                "providers",
                "diagnoses",
                "implementation_specs",
            )
        ):
            raise IngestionStoreError("A ruleset snapshot must contain all six rule files")
        content = deepcopy(snapshot)
        content_hash = ruleset_hash(
            {key: content[key] for key in ("rules", "policies", "services")}
        )
        try:
            with Session(self.engine) as session, session.begin():
                session.execute(
                    text(
                        "SELECT pg_advisory_xact_lock("
                        "hashtext('claimguard.ruleset.active'))"
                    )
                )
                session.execute(
                    RulesetVersion.__table__.update()
                    .where(RulesetVersion.is_active.is_(True))
                    .values(is_active=False)
                )
                version_id = session.scalar(
                    select(RulesetVersion.id)
                    .where(
                        RulesetVersion.content_hash == content_hash,
                        RulesetVersion.content == content,
                    )
                    .limit(1)
                )
                if version_id is None:
                    version = RulesetVersion(
                        id=uuid4(),
                        label=f"v-{content_hash[:12]}",
                        content_hash=content_hash,
                        content=content,
                        note=note,
                        created_by=UUID(str(created_by)) if created_by is not None else None,
                        is_active=True,
                    )
                    session.add(version)
                    session.flush()
                    version_id = version.id
                else:
                    session.execute(
                        RulesetVersion.__table__.update()
                        .where(RulesetVersion.id == version_id)
                        .values(is_active=True)
                    )
                return {"id": str(version_id), "content_hash": content_hash}
        except IngestionStoreError:
            raise
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not activate the ruleset snapshot") from error

    def get_cached(self, fingerprint: str) -> dict[str, Any] | None:
        try:
            with Session(self.engine) as session:
                batch_id = session.scalar(
                    select(IngestionBatch.id).where(IngestionBatch.fingerprint == fingerprint)
                )
            return self.build_response(batch_id) if batch_id is not None else None
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not read the ingestion cache") from error

    def save(self, fingerprint: str, response: dict[str, Any]) -> dict[str, Any]:
        public_response = deepcopy(response)
        evaluation_ids = public_response.pop("_evaluation_ids", {})
        expected_ruleset_hash = public_response.pop("_ruleset_hash", None)
        claims = public_response.get("claims", [])
        evaluations = public_response.get("evaluations", {})
        batch_id = uuid4()
        source_name = fingerprint.split(":", 1)[0].lower()
        try:
            source_format = SourceFormat(source_name)
        except ValueError as error:
            raise IngestionStoreError(f"Unsupported ingestion source: {source_name}") from error

        warnings = {
            "items": deepcopy(public_response.get("warnings", [])),
            "warnings_present": "warnings" in public_response,
            "authorization_warning_present": "authorization_warning" in public_response,
            "authorization_warning": deepcopy(public_response.get("authorization_warning")),
        }
        warning_items = public_response.get("warnings", [])
        if not isinstance(warning_items, list):
            raise IngestionStoreError("Ingestion warnings must be a list")

        claim_ids = [claim["claim_id"] for claim in claims]
        try:
            with Session(self.engine) as session, session.begin():
                active_ruleset = session.execute(
                    select(RulesetVersion.id, RulesetVersion.content_hash)
                    .where(RulesetVersion.is_active.is_(True))
                    .limit(1)
                ).first()
                if active_ruleset is None:
                    raise IngestionStoreError("No active PostgreSQL ruleset is seeded")
                ruleset_id, active_hash = active_ruleset
                if expected_ruleset_hash and expected_ruleset_hash != active_hash:
                    raise IngestionStoreError(
                        "The running ruleset differs from the active PostgreSQL snapshot"
                    )

                inserted_id = session.execute(
                    insert(IngestionBatch.__table__)
                    .values(
                        id=batch_id,
                        source_format=source_format,
                        fingerprint=fingerprint,
                        claim_count=len(claims),
                        rejected_count=len(public_response.get("rejected", [])),
                        rejected=deepcopy(public_response.get("rejected", [])),
                        fhir_findings=deepcopy(public_response.get("fhir_findings")),
                        warnings=warnings,
                        claim_order=claim_ids,
                    )
                    .on_conflict_do_nothing(index_elements=[IngestionBatch.fingerprint])
                    .returning(IngestionBatch.id)
                ).scalar_one_or_none()
                if inserted_id is None:
                    batch_id = session.scalar(
                        select(IngestionBatch.id).where(IngestionBatch.fingerprint == fingerprint)
                    )
                    if batch_id is None:
                        raise IngestionStoreError("Conflicting ingestion batch could not be reloaded")
                else:
                    rows = [
                        claim_row(claim, split=None, batch_id=batch_id)
                        for claim in claims
                    ]
                    existing = {}
                    if claim_ids:
                        existing_rows = session.execute(
                            select(Claim.claim_id, Claim.payload_hash).where(
                                Claim.claim_id.in_(claim_ids)
                            )
                        ).all()
                        existing = {row.claim_id: row.payload_hash for row in existing_rows}
                    for row in rows:
                        stored_hash = existing.get(row["claim_id"])
                        if stored_hash is not None and stored_hash != row["payload_hash"]:
                            raise IngestionConflictError(
                                f"Claim ID {row['claim_id']!r} already exists with a different payload"
                            )
                    if rows:
                        session.execute(
                            insert(Claim.__table__)
                            .values(rows)
                            .on_conflict_do_nothing(index_elements=[Claim.claim_id])
                        )
                        persisted_hashes = dict(
                            session.execute(
                                select(Claim.claim_id, Claim.payload_hash).where(
                                    Claim.claim_id.in_(claim_ids)
                                )
                            ).all()
                        )
                        for row in rows:
                            if persisted_hashes.get(row["claim_id"]) != row["payload_hash"]:
                                raise IngestionConflictError(
                                    f"Claim ID {row['claim_id']!r} conflicted with a different concurrent payload"
                                )

                    now_runs = []
                    run_ids: dict[str, UUID] = {}
                    for claim_id in claim_ids:
                        run_id = UUID(str(evaluation_ids[claim_id])) if claim_id in evaluation_ids else uuid4()
                        run_ids[claim_id] = run_id
                        now_runs.append(
                            ValidationRun(
                                id=run_id,
                                ruleset_version_id=ruleset_id,
                                batch_id=batch_id,
                                trigger_kind="ingest",
                                claim_count=1,
                                finished_at=datetime.now(timezone.utc),
                            )
                        )
                    session.add_all(now_runs)
                    session.flush()

                    finding_rows = []
                    review_rows = []
                    for claim_id in claim_ids:
                        results = evaluations.get(claim_id, [])
                        run_id = run_ids[claim_id]
                        review_findings = []
                        escalation_reasons = set()
                        priorities = []
                        for result in results:
                            result_hash = hashlib.sha256(
                                json.dumps(
                                    result,
                                    sort_keys=True,
                                    separators=(",", ":"),
                                    ensure_ascii=False,
                                ).encode("utf-8")
                            ).hexdigest()
                            finding_rows.append(
                                {
                                    "run_id": run_id,
                                    "claim_id": claim_id,
                                    "rule_id": result["rule_id"],
                                    "rule_version": result["rule_version"],
                                    "status": result["status"],
                                    "severity": result["severity"],
                                    "affected_line_ids": result.get("affected_line_ids", []),
                                    "evidence": result.get("evidence", []),
                                    "rule_source": result.get("rule_source"),
                                    "explanation": result.get("explanation"),
                                    "corrective_action": result.get("corrective_action"),
                                    "confidence": result.get("confidence"),
                                    "confidence_kind": result.get("confidence_kind"),
                                    "method": result.get("method"),
                                    "requires_human_review": result.get("requires_human_review", False),
                                    "finding_hash": result_hash,
                                }
                            )
                            if result.get("requires_human_review") or (
                                result.get("status") == "FAIL"
                                and result.get("severity") == "high"
                            ):
                                review_findings.append(result)
                                assessment = assess(result, {}, "skipped")
                                priorities.append(assessment["review_priority"])
                                escalation_reasons.update(assessment["escalation_reasons"])
                        if review_findings:
                            review_score = min(5, max(priorities, default=1))
                            priority = max(1, 6 - review_score)
                            review_rows.append(
                                ReviewCase(
                                    id=uuid4(),
                                    run_id=run_id,
                                    claim_id=claim_id,
                                    status=ReviewStatus.open,
                                    priority=priority,
                                    escalation_reasons=sorted(escalation_reasons),
                                )
                            )

                    if finding_rows:
                        for start in range(0, len(finding_rows), 1000):
                            session.execute(
                                insert(Finding.__table__).values(
                                    finding_rows[start : start + 1000]
                                )
                            )
                    if review_rows:
                        session.add_all(review_rows)
            return self.build_response(batch_id)
        except (IngestionStoreError, IngestionConflictError):
            raise
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not persist the ingestion batch") from error

    def _build_response(self, session: Session, batch_id: UUID) -> dict[str, Any]:
        batch = session.get(IngestionBatch, batch_id)
        if batch is None:
            raise IngestionStoreError("Ingestion batch was not found")

        claim_rows = session.execute(
            select(Claim.claim_id, Claim.payload)
            .join(ValidationRun, ValidationRun.batch_id == batch.id)
            .distinct()
        ).all()
        claims_by_id = {claim_id: payload for claim_id, payload in claim_rows}
        ordered_ids = [claim_id for claim_id in batch.claim_order if claim_id in claims_by_id]
        evaluations: dict[str, list[dict[str, Any]]] = {claim_id: [] for claim_id in ordered_ids}

        finding_rows = session.execute(
            select(ValidationRun.id, Claim.claim_id, Finding)
            .join(Finding, Finding.run_id == ValidationRun.id)
            .join(Claim, Claim.claim_id == Finding.claim_id)
            .where(ValidationRun.batch_id == batch.id)
            .order_by(Finding.id)
        ).all()
        for _, claim_id, finding in finding_rows:
            evaluations.setdefault(claim_id, []).append(
                {
                    "claim_id": claim_id,
                    "rule_id": finding.rule_id,
                    "rule_version": finding.rule_version,
                    "status": finding.status,
                    "severity": finding.severity,
                    "affected_line_ids": list(finding.affected_line_ids or []),
                    "evidence": deepcopy(finding.evidence or []),
                    "rule_source": finding.rule_source,
                    "explanation": finding.explanation,
                    "corrective_action": finding.corrective_action,
                    "confidence": float(finding.confidence) if finding.confidence is not None else None,
                    "confidence_kind": finding.confidence_kind,
                    "requires_human_review": finding.requires_human_review,
                    "method": finding.method,
                    "review_status": "unreviewed",
                }
            )

        warning_data = batch.warnings or {}
        response: dict[str, Any] = {
            "batch_id": batch.id.hex,
            "claims": [deepcopy(claims_by_id[claim_id]) for claim_id in ordered_ids],
            "evaluations": evaluations,
            "rejected": deepcopy(batch.rejected or []),
        }
        if batch.fhir_findings is not None:
            response["fhir_findings"] = deepcopy(batch.fhir_findings)
        if isinstance(warning_data, dict):
            if warning_data.get("warnings_present"):
                response["warnings"] = deepcopy(warning_data.get("items", []))
            if warning_data.get("authorization_warning_present"):
                response["authorization_warning"] = deepcopy(
                    warning_data.get("authorization_warning")
                )
        elif warning_data:
            response["warnings"] = deepcopy(warning_data)
        return response

    def build_response(self, run_id: UUID | str) -> dict[str, Any]:
        try:
            batch_id = run_id if isinstance(run_id, UUID) else UUID(str(run_id))
            with Session(self.engine) as session:
                return self._build_response(session, batch_id)
        except IngestionStoreError:
            raise
        except (SQLAlchemyError, ValueError) as error:
            raise IngestionStoreError("Could not rebuild the ingestion response") from error

    def latest(self, limit: int | None = None) -> dict[str, Any]:
        try:
            with Session(self.engine) as session:
                batch_ids = session.scalars(
                    select(IngestionBatch.id).order_by(IngestionBatch.sequence)
                ).all()
                if not batch_ids:
                    return {
                        "batch_id": "",
                        "claims": [],
                        "evaluations": {},
                        "rejected": [],
                    }
            latest = None
            for batch_id in batch_ids:
                stored = self.build_response(batch_id)
                if latest is None:
                    latest = stored
                    continue
                existing_ids = {claim["claim_id"] for claim in latest["claims"]}
                new_claims = [
                    claim for claim in stored["claims"]
                    if claim["claim_id"] not in existing_ids
                ]
                latest["claims"].extend(new_claims)
                latest["evaluations"].update(
                    {
                        claim_id: results
                        for claim_id, results in stored["evaluations"].items()
                        if claim_id not in existing_ids
                    }
                )
                latest["rejected"].extend(stored.get("rejected", []))
                if "fhir_findings" in stored:
                    latest.setdefault("fhir_findings", []).extend(stored["fhir_findings"])
                if stored.get("authorization_warning"):
                    latest["authorization_warning"] = stored["authorization_warning"]
                latest["batch_id"] = stored["batch_id"]
            if latest is None:
                error = IngestionStoreError("No ingested claims are available")
                error.status_code = 404
                error.code = "claims_not_found"
                raise error
            result = deepcopy(latest)
            if limit is not None:
                result["claims"] = result["claims"][:limit]
                result["evaluations"] = {
                    claim["claim_id"]: result["evaluations"][claim["claim_id"]]
                    for claim in result["claims"]
                }
            return result
        except IngestionStoreError:
            raise
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not read ingested claims") from error

    def get_split_claims(
        self, split: str, limit: int | None = None
    ) -> list[dict[str, Any]]:
        try:
            with Session(self.engine) as session:
                statement = (
                    select(Claim.payload)
                    .where(Claim.split == split)
                    .order_by(Claim.claim_id)
                )
                if limit is not None:
                    statement = statement.limit(limit)
                return [deepcopy(payload) for payload in session.scalars(statement).all()]
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not read the PostgreSQL dataset") from error

    def runs(self) -> list[dict[str, Any]]:
        try:
            with Session(self.engine) as session:
                batches = session.execute(
                    select(IngestionBatch.id, IngestionBatch.fingerprint)
                    .order_by(IngestionBatch.sequence.desc())
                ).all()
            return [
                _run_summary(fingerprint, self.build_response(batch_id))
                for batch_id, fingerprint in batches
            ]
        except IngestionStoreError:
            raise
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not read ingestion runs") from error

    def claim(self, claim_id: str) -> dict[str, Any]:
        result = self.latest()
        for claim in result["claims"]:
            if claim.get("claim_id") == claim_id:
                return {
                    "batch_id": result["batch_id"],
                    "claim": claim,
                    "evaluation": result["evaluations"].get(claim_id, []),
                }
        error = IngestionStoreError("Claim not found in accumulated ingested claims")
        error.status_code = 404
        error.code = "claim_not_found"
        raise error

    def save_explanation(
        self,
        *,
        claim_id: str,
        rule_id: str,
        input_hash: str,
        provider: str,
        claim: dict[str, Any],
        finding_data: dict[str, Any],
        ruleset_hash: str,
        explanation: dict[str, Any],
        audit_idx: int,
    ) -> None:
        cited_paths = set(explanation.get("cited_evidence_paths", []))
        cited_evidence = [
            item for item in finding_data.get("evidence", [])
            if item.get("path") in cited_paths
        ]
        try:
            with Session(self.engine) as session, session.begin():
                active_ruleset = session.execute(
                    select(RulesetVersion.id, RulesetVersion.content_hash)
                    .where(RulesetVersion.is_active.is_(True))
                    .limit(1)
                ).first()
                if active_ruleset is None:
                    raise IngestionStoreError("No active PostgreSQL ruleset is seeded")
                ruleset_id, active_hash = active_ruleset
                if ruleset_hash != active_hash:
                    raise IngestionStoreError(
                        "The running ruleset differs from the active PostgreSQL snapshot"
                    )
                finding = session.scalar(
                    select(Finding)
                    .where(
                        Finding.claim_id == claim_id,
                        Finding.rule_id == rule_id,
                        Finding.finding_hash == input_hash,
                    )
                    .order_by(Finding.created_at.desc(), Finding.id.desc())
                    .limit(1)
                )
                if finding is None:
                    row = claim_row(claim, split=None)
                    existing_hash = session.scalar(
                        select(Claim.payload_hash).where(Claim.claim_id == claim_id)
                    )
                    if existing_hash is not None and existing_hash != row["payload_hash"]:
                        raise IngestionConflictError(
                            f"Claim ID {claim_id!r} already exists with a different payload"
                        )
                    if existing_hash is None:
                        session.execute(
                            insert(Claim.__table__)
                            .values(row)
                            .on_conflict_do_nothing(index_elements=[Claim.claim_id])
                        )
                        existing_hash = session.scalar(
                            select(Claim.payload_hash).where(Claim.claim_id == claim_id)
                        )
                        if existing_hash != row["payload_hash"]:
                            raise IngestionConflictError(
                                f"Claim ID {claim_id!r} conflicted with a different concurrent payload"
                            )

                    run = ValidationRun(
                        id=uuid4(),
                        ruleset_version_id=ruleset_id,
                        trigger_kind="api",
                        claim_count=1,
                        finished_at=datetime.now(timezone.utc),
                    )
                    session.add(run)
                    session.flush()
                    finding = Finding(
                        run_id=run.id,
                        claim_id=claim_id,
                        rule_id=rule_id,
                        rule_version=finding_data["rule_version"],
                        status=finding_data["status"],
                        severity=finding_data["severity"],
                        affected_line_ids=finding_data.get("affected_line_ids", []),
                        evidence=finding_data.get("evidence", []),
                        confidence=finding_data.get("confidence"),
                        requires_human_review=finding_data.get(
                            "requires_human_review", False
                        ),
                        rule_source=finding_data.get("rule_source"),
                        explanation=finding_data.get("explanation"),
                        corrective_action=finding_data.get("corrective_action"),
                        confidence_kind=finding_data.get("confidence_kind"),
                        method=finding_data.get("method"),
                        finding_hash=input_hash,
                    )
                    session.add(finding)
                    session.flush()
                    if finding.requires_human_review or (
                        finding.status == "FAIL" and finding.severity == "high"
                    ):
                        review_assessment = assess(finding_data, {}, "skipped")
                        session.add(
                            ReviewCase(
                                id=uuid4(),
                                run_id=run.id,
                                claim_id=claim_id,
                                status=ReviewStatus.open,
                                priority=max(
                                    1,
                                    6 - min(5, review_assessment["review_priority"]),
                                ),
                                escalation_reasons=review_assessment[
                                    "escalation_reasons"
                                ],
                            )
                        )
                session.add(
                    Explanation(
                        finding_id=finding.id,
                        provider=provider,
                        model=provider,
                        explanation=explanation.get("explanation", ""),
                        recommendation=explanation.get("recommendation"),
                        cited_evidence=cited_evidence,
                        fallback_used=bool(explanation.get("fallback_used", False)),
                        assessment=deepcopy(explanation.get("assessment")),
                        input_hash=input_hash,
                        audit_idx=audit_idx,
                    )
                )
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not persist the finding explanation") from error

    @staticmethod
    def _review_target(session: Session, decision: dict[str, Any]):
        return session.execute(
            select(ReviewCase.id, Finding.id)
            .join(
                Finding,
                (Finding.run_id == ReviewCase.run_id)
                & (Finding.claim_id == ReviewCase.claim_id),
            )
            .where(
                ReviewCase.claim_id == decision["claim_id"],
                ReviewCase.status != ReviewStatus.decided,
                Finding.rule_id == decision["rule_id"],
                Finding.status == decision["original_status"],
            )
            .order_by(ReviewCase.opened_at.desc(), Finding.id.desc())
            .limit(1)
            .with_for_update(of=ReviewCase)
        ).first()

    def validate_review(self, decision: dict[str, Any]) -> None:
        try:
            with Session(self.engine) as session:
                target = self._review_target(session, decision)
            if target is None:
                error = IngestionStoreError(
                    "No open review case matches this claim, rule, and original status"
                )
                error.status_code = 404
                error.code = "review_case_not_found"
                raise error
        except IngestionStoreError:
            raise
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not validate the review case") from error

    def record_review(self, decision: dict[str, Any], audit_idx: int) -> None:
        try:
            reviewer_id = UUID(str(decision["actor"]))
            with Session(self.engine) as session, session.begin():
                target = self._review_target(session, decision)
                if target is None:
                    error = IngestionStoreError(
                        "Review case changed after audit and before decision persistence"
                    )
                    error.status_code = 409
                    error.code = "review_case_changed"
                    raise error
                case_id, finding_id = target
                action = ReviewAction(decision["action"])
                reason_hash = hashlib.sha256(
                    decision["reason"].encode("utf-8")
                ).hexdigest()
                session.add(
                    ReviewDecision(
                        id=uuid4(),
                        case_id=case_id,
                        finding_id=finding_id,
                        claim_id=decision["claim_id"],
                        rule_id=decision["rule_id"],
                        action=action,
                        reason=decision["reason"],
                        reason_hash=reason_hash,
                        original_status=decision["original_status"],
                        reviewer_id=reviewer_id,
                        corrected_fields=None,
                        audit_idx=audit_idx,
                        created_at=decision["created_at"],
                    )
                )

                if action in {
                    ReviewAction.confirm_issue,
                    ReviewAction.dismiss_with_reason,
                }:
                    status = ReviewStatus.decided
                    closed_at = decision["created_at"]
                elif action == ReviewAction.request_information:
                    status = ReviewStatus.needs_info
                    closed_at = None
                else:
                    status = ReviewStatus.in_review
                    closed_at = None
                case = session.get(ReviewCase, case_id)
                case.status = status
                case.closed_at = closed_at
        except IngestionStoreError:
            raise
        except (SQLAlchemyError, ValueError, TypeError) as error:
            raise IngestionStoreError("Could not persist the review decision") from error

    def reconcile_reviews(self) -> dict[str, list[dict[str, Any]]]:
        try:
            with self.engine.connect() as connection:
                decisions_without_audit = connection.execute(
                    text(
                        "SELECT d.id::text AS decision_id, d.audit_idx, d.claim_id, d.rule_id "
                        "FROM app.review_decisions d "
                        "WHERE NOT EXISTS ("
                        "  SELECT 1 FROM audit.events a "
                        "  WHERE a.idx = d.audit_idx "
                        "    AND a.event_type = 'human_decision' "
                        "    AND a.claim_id = d.claim_id "
                        "    AND a.actor = d.reviewer_id::text "
                        "    AND a.payload->>'rule_id' = d.rule_id "
                        "    AND a.payload->>'action' = d.action::text "
                        "    AND a.payload->>'reason_hash' = d.reason_hash"
                        ") ORDER BY d.created_at, d.id"
                    )
                ).mappings().all()
                audits_without_decision = connection.execute(
                    text(
                        "SELECT a.idx AS audit_idx, a.claim_id, a.actor, "
                        "a.payload->>'rule_id' AS rule_id "
                        "FROM audit.events a "
                        "WHERE a.event_type = 'human_decision' "
                        "AND NOT EXISTS ("
                        "  SELECT 1 FROM app.review_decisions d "
                        "  WHERE d.audit_idx = a.idx "
                        "    AND d.claim_id = a.claim_id "
                        "    AND d.reviewer_id::text = a.actor "
                        "    AND d.rule_id = a.payload->>'rule_id' "
                        "    AND d.action::text = a.payload->>'action' "
                        "    AND d.reason_hash = a.payload->>'reason_hash'"
                        ") ORDER BY a.idx"
                    )
                ).mappings().all()
            return {
                "decisions_without_matching_audit": [
                    dict(row) for row in decisions_without_audit
                ],
                "human_decisions_without_matching_row": [
                    dict(row) for row in audits_without_decision
                ],
            }
        except SQLAlchemyError as error:
            raise IngestionStoreError("Could not reconcile review decisions") from error
