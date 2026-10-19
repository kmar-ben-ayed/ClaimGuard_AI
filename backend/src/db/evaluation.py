"""Run a dataset split and persist SQL-derived evaluation metrics."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from AI_agent.confidence import assess
from db.models import (
    Claim,
    EvalPerRule,
    EvalRun,
    Finding,
    ReviewCase,
    ReviewStatus,
    RulesetVersion,
    ValidationRun,
)
from db.pg_ingestion_store import IngestionStoreError, PgIngestionStore
from normalisation.schema_subset import validate as validate_claim_schema
from rule_engine.engine_core import baseline, validate_transport
from rule_engine.ruleset_hash import ruleset_hash

BACKEND_ROOT = Path(__file__).resolve().parents[2]
SPLITS = {"development", "validation", "stress"}


def _percentile(values: list[float], percentile: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    value = ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
    return int(round(value))


def _score_rows(connection, run_id, split: str) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(
            """
            WITH per_rule AS (
                SELECT rule_id,
                       count(*) AS total,
                       count(*) FILTER (
                           WHERE expected_status = 'FAIL'
                             AND predicted_status = 'FAIL'
                       ) AS tp,
                       count(*) FILTER (
                           WHERE expected_status <> 'FAIL'
                             AND predicted_status = 'FAIL'
                       ) AS fp,
                       count(*) FILTER (
                           WHERE expected_status = 'FAIL'
                             AND predicted_status <> 'FAIL'
                       ) AS fn,
                       count(*) FILTER (
                           WHERE expected_status <> 'FAIL'
                             AND predicted_status <> 'FAIL'
                       ) AS tn,
                       count(*) FILTER (
                           WHERE expected_status = 'PASS'
                             AND predicted_status = 'PASS'
                       ) AS preserved_passes
                  FROM app.v_findings_vs_truth
                 WHERE run_id = :run_id AND split = :split
                 GROUP BY rule_id
            )
            SELECT rule_id, total, tp, fp, fn, tn, preserved_passes,
                   CASE WHEN tp + fp = 0 THEN NULL
                        ELSE tp::numeric / (tp + fp) END AS precision_score,
                   CASE WHEN tp + fn = 0 THEN NULL
                        ELSE tp::numeric / (tp + fn) END AS recall_score,
                   CASE WHEN 2 * tp + fp + fn = 0 THEN 0
                        ELSE 2::numeric * tp / (2 * tp + fp + fn) END AS f1_score
              FROM per_rule
             ORDER BY rule_id
            """
        ),
        {"run_id": run_id, "split": split},
    ).mappings().all()
    return [dict(row) for row in rows]


def run_split_evaluation(
    engine: Engine,
    split: str,
    backend_root: Path = BACKEND_ROOT,
) -> dict[str, Any]:
    if split not in SPLITS:
        raise ValueError(f"Unknown split: {split}")
    backend_root = Path(backend_root)
    store = PgIngestionStore(engine)
    rules_config = store.get_active_engine_rules()
    content_hash = ruleset_hash(rules_config)
    claim_schema = json.loads(
        (backend_root / "schemas" / "claim.schema.json").read_text(encoding="utf-8")
    )
    run_id = uuid4()
    eval_id = uuid4()
    try:
        with Session(engine) as session, session.begin():
            active_ruleset = session.execute(
                select(RulesetVersion.id, RulesetVersion.content_hash)
                .where(RulesetVersion.is_active.is_(True))
                .limit(1)
            ).first()
            if active_ruleset is None:
                raise IngestionStoreError("No active PostgreSQL ruleset is seeded")
            ruleset_id, active_hash = active_ruleset
            if active_hash != content_hash:
                raise IngestionStoreError(
                    "Active ruleset changed while evaluation was starting"
                )
            claims = session.scalars(
                select(Claim)
                .where(Claim.split == split)
                .order_by(Claim.claim_id)
            ).all()
            if not claims:
                raise ValueError(f"No claims are backfilled for split {split!r}")

            findings = []
            review_by_claim: dict[str, list[dict[str, Any]]] = {}
            latencies = []
            for claim_row in claims:
                claim = claim_row.payload
                validate_claim_schema(claim, claim_schema)
                validate_transport(claim)
                started = time.perf_counter_ns()
                results = baseline(claim, rules_config)
                latencies.append((time.perf_counter_ns() - started) / 1_000_000)
                for result in results:
                    result_hash = hashlib.sha256(
                        json.dumps(
                            result,
                            sort_keys=True,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        ).encode("utf-8")
                    ).hexdigest()
                    findings.append(
                        {
                            "run_id": run_id,
                            "claim_id": claim["claim_id"],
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
                            "requires_human_review": result.get(
                                "requires_human_review", False
                            ),
                            "finding_hash": result_hash,
                        }
                    )
                    if result.get("requires_human_review") or (
                        result.get("status") == "FAIL"
                        and result.get("severity") == "high"
                    ):
                        review_by_claim.setdefault(claim["claim_id"], []).append(result)

            total_latency_ms = int(round(sum(latencies)))
            validation_run = ValidationRun(
                id=run_id,
                ruleset_version_id=ruleset_id,
                batch_id=None,
                trigger_kind="evaluation",
                claim_count=len(claims),
                finished_at=datetime.now(timezone.utc),
                latency_ms=total_latency_ms,
            )
            session.add(validation_run)
            session.flush()
            for start in range(0, len(findings), 1000):
                session.execute(
                    insert(Finding.__table__).values(findings[start : start + 1000])
                )

            for claim_id, results in review_by_claim.items():
                assessments = [assess(result, {}, "skipped") for result in results]
                priority = max(
                    1, 6 - min(5, max(a["review_priority"] for a in assessments))
                )
                escalation_reasons = sorted(
                    {
                        reason
                        for assessment in assessments
                        for reason in assessment["escalation_reasons"]
                    }
                )
                session.add(
                    ReviewCase(
                        id=uuid4(),
                        run_id=run_id,
                        claim_id=claim_id,
                        status=ReviewStatus.open,
                        priority=priority,
                        escalation_reasons=escalation_reasons,
                    )
                )

            per_rule = _score_rows(session.connection(), run_id, split)
            if not per_rule:
                raise ValueError(f"No ground-truth findings exist for split {split!r}")
            truth_count = session.execute(
                text("SELECT count(*) FROM app.ground_truth WHERE split = :split"),
                {"split": split},
            ).scalar_one()
            totals = {
                key: sum(row[key] for row in per_rule)
                for key in ("tp", "fp", "fn", "tn", "preserved_passes")
            }
            total = sum(totals[key] for key in ("tp", "fp", "fn", "tn"))
            if total != truth_count:
                raise IngestionStoreError(
                    f"Evaluation covered {total} of {truth_count} labeled findings"
                )
            false_positive_rate = (
                totals["fp"] / (totals["fp"] + totals["tn"])
                if totals["fp"] + totals["tn"]
                else 0.0
            )
            macro_f1 = sum(float(row["f1_score"] or 0) for row in per_rule) / len(
                per_rule
            )
            expected_passes = session.execute(
                text(
                    "SELECT count(*) FROM app.v_findings_vs_truth "
                    "WHERE run_id = :run_id AND split = :split "
                    "AND expected_status = 'PASS'"
                ),
                {"run_id": run_id, "split": split},
            ).scalar_one()
            valid_claim_preservation = (
                totals["preserved_passes"] / expected_passes
                if expected_passes
                else 0.0
            )
            latency_p50 = _percentile(latencies, 0.50)
            latency_p95 = _percentile(latencies, 0.95)
            metrics = {
                "tp": totals["tp"],
                "fp": totals["fp"],
                "fn": totals["fn"],
                "tn": totals["tn"],
                "matched_findings": total,
                "per_rule": [
                    {
                        **row,
                        "precision_score": (
                            float(row["precision_score"])
                            if row["precision_score"] is not None
                            else None
                        ),
                        "recall_score": (
                            float(row["recall_score"])
                            if row["recall_score"] is not None
                            else None
                        ),
                        "f1_score": float(row["f1_score"]),
                    }
                    for row in per_rule
                ],
            }
            session.add(
                EvalRun(
                    id=eval_id,
                    split=split,
                    ruleset_version_id=ruleset_id,
                    validation_run_id=run_id,
                    claim_count=len(claims),
                    macro_f1=round(macro_f1, 5),
                    false_positive_rate=round(false_positive_rate, 5),
                    valid_claim_preservation=round(valid_claim_preservation, 5),
                    latency_p50_ms=latency_p50,
                    latency_p95_ms=latency_p95,
                    metrics=metrics,
                )
            )
            session.flush()
            session.add_all(
                [
                    EvalPerRule(
                        eval_run_id=eval_id,
                        rule_id=row["rule_id"],
                        tp=row["tp"],
                        fp=row["fp"],
                        fn=row["fn"],
                        tn=row["tn"],
                        precision_score=row["precision_score"],
                        recall_score=row["recall_score"],
                        f1_score=row["f1_score"],
                    )
                    for row in per_rule
                ]
            )
        return {
            "eval_run_id": str(eval_id),
            "validation_run_id": str(run_id),
            "split": split,
            "claim_count": len(claims),
            "labeled_findings": total,
            "macro_f1": round(macro_f1, 5),
            "false_positive_rate": round(false_positive_rate, 5),
            "valid_claim_preservation": round(valid_claim_preservation, 5),
            "latency_p50_ms": latency_p50,
            "latency_p95_ms": latency_p95,
            "ruleset_hash": content_hash,
        }
    except (IngestionStoreError, ValueError):
        raise
    except SQLAlchemyError as error:
        raise IngestionStoreError("Could not persist the split evaluation") from error


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", required=True, choices=sorted(SPLITS))
    args = parser.parse_args()
    from db.session import engine

    print(json.dumps(run_split_evaluation(engine, args.split), indent=2))


if __name__ == "__main__":
    main()
