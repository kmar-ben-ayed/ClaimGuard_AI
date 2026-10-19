"""Idempotently seed the initial ruleset, bundled claims, and expected results."""

import json
from datetime import date
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine

from db.models import Claim, GroundTruth, RulesetVersion
from db.claim_data import claim_row, safe_date, safe_decimal, sha256_canonical
from rule_engine.engine_core import config as load_engine_rules
from rule_engine.ruleset_hash import ruleset_hash

BACKEND_ROOT = Path(__file__).resolve().parents[2]
SPLITS = ("development", "validation", "stress")
RULESET_FILES = (
    "rules.json",
    "policies.json",
    "providers.json",
    "services.json",
    "diagnoses.json",
    "implementation_specs.json",
)


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    records = []
    with path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{line_number}: expected a JSON object")
            records.append(value)
    return records


def _validate_unique_claim_ids(claims_by_split: dict[str, list[dict[str, Any]]]) -> None:
    claim_splits: dict[str, str] = {}
    for split, claims in claims_by_split.items():
        for claim in claims:
            claim_id = claim["claim_id"]
            previous_split = claim_splits.get(claim_id)
            if previous_split is not None:
                raise ValueError(
                    f"Claim ID {claim_id!r} occurs in both {previous_split!r} and "
                    f"{split!r}; app.claims.claim_id is globally unique, so both "
                    "dataset records cannot be preserved without resolving the collision."
                )
            claim_splits[claim_id] = split


def _ruleset_snapshot(backend_root: Path) -> tuple[str, dict[str, Any]]:
    snapshot = {
        path.removesuffix(".json"): json.loads(
            (backend_root / "rules" / path).read_text(encoding="utf-8")
        )
        for path in RULESET_FILES
    }
    return ruleset_hash(load_engine_rules(backend_root)), snapshot


def _ensure_initial_ruleset(connection, content_hash: str, content: dict[str, Any]) -> None:
    active_id = connection.execute(
        select(RulesetVersion.id).where(RulesetVersion.is_active.is_(True)).limit(1)
    ).scalar_one_or_none()
    if active_id is not None:
        return

    version_id = connection.execute(
        select(RulesetVersion.id)
        .where(
            RulesetVersion.content_hash == content_hash,
            RulesetVersion.content == content,
        )
        .limit(1)
    ).scalar_one_or_none()
    if version_id is None:
        version_id = connection.execute(
            insert(RulesetVersion.__table__)
            .values(
                label="v1",
                content_hash=content_hash,
                content=content,
                note="Initial ruleset snapshot seeded from backend/rules.",
                is_active=False,
            )
            .returning(RulesetVersion.id)
        ).scalar_one_or_none()
    if version_id is None:
        raise RuntimeError("Could not create or locate the initial ruleset version")
    connection.execute(
        RulesetVersion.__table__.update()
        .where(RulesetVersion.id == version_id)
        .values(is_active=True)
    )


def backfill_reference_data(engine: Engine, backend_root: Path = BACKEND_ROOT) -> dict[str, dict[str, int]]:
    backend_root = Path(backend_root)
    content_hash, content = _ruleset_snapshot(backend_root)
    claims_by_split = {
        split: _load_jsonl(backend_root / "data" / split / "claims.jsonl")
        for split in SPLITS
    }
    _validate_unique_claim_ids(claims_by_split)
    truth_by_split = {
        split: _load_jsonl(backend_root / "data" / split / "expected_results.jsonl")
        for split in SPLITS
    }

    with engine.begin() as connection:
        _ensure_initial_ruleset(connection, content_hash, content)

        claims = [
            claim_row(claim, split)
            for split, rows in claims_by_split.items()
            for claim in rows
        ]
        if claims:
            connection.execute(
                insert(Claim.__table__)
                .values(claims)
                .on_conflict_do_nothing(index_elements=[Claim.claim_id])
            )

        truth = [
            {
                "split": split,
                "claim_id": row["claim_id"],
                "rule_id": row["rule_id"],
                "expected_status": row["status"],
                "expected_affected_line_ids": row.get("affected_line_ids", []),
            }
            for split, rows in truth_by_split.items()
            for row in rows
        ]
        if truth:
            connection.execute(
                insert(GroundTruth.__table__)
                .values(truth)
                .on_conflict_do_nothing(
                    index_elements=[
                        GroundTruth.split,
                        GroundTruth.claim_id,
                        GroundTruth.rule_id,
                    ]
                )
            )

        counts = {}
        for split in SPLITS:
            counts[split] = {
                "claims": connection.execute(
                    select(func.count()).select_from(Claim).where(Claim.split == split)
                ).scalar_one(),
                "ground_truth": connection.execute(
                    select(func.count())
                    .select_from(GroundTruth)
                    .where(GroundTruth.split == split)
                ).scalar_one(),
            }
        counts["rulesets"] = {
            "active": connection.execute(
                select(func.count()).select_from(RulesetVersion).where(RulesetVersion.is_active.is_(True))
            ).scalar_one()
        }
        return counts


def main() -> None:
    from db.session import engine

    counts = backfill_reference_data(engine)
    for split, result in counts.items():
        print(f"{split}: {result}")


if __name__ == "__main__":
    main()
