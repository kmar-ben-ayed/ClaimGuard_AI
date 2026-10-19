import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from db.backfill import SPLITS, _load_jsonl, backfill_reference_data, sha256_canonical
from db.models import Claim, GroundTruth, RulesetVersion
from db.seed_ruleset import seed_ruleset


@pytest.fixture(scope="module")
def postgres_engine():
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable migrated PostgreSQL database.")
    engine = create_engine(database_url, pool_pre_ping=True)
    if engine.url.database == "claimguard":
        engine.dispose()
        pytest.fail("TEST_DATABASE_URL must not target the main claimguard database.")
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    yield engine
    engine.dispose()


def test_backfill_is_idempotent_and_preserves_split_payloads(postgres_engine):
    expected = {
        split: {
            "claims": len(_load_jsonl(BACKEND_ROOT / "data" / split / "claims.jsonl")),
            "ground_truth": len(
                _load_jsonl(BACKEND_ROOT / "data" / split / "expected_results.jsonl")
            ),
        }
        for split in SPLITS
    }

    first_counts = backfill_reference_data(postgres_engine)
    second_counts = backfill_reference_data(postgres_engine)
    assert first_counts == second_counts
    assert {split: second_counts[split] for split in SPLITS} == expected
    assert second_counts["rulesets"]["active"] == 1

    with postgres_engine.connect() as connection:
        for split in SPLITS:
            source_claims = _load_jsonl(
                BACKEND_ROOT / "data" / split / "claims.jsonl"
            )
            stored_claims = connection.execute(
                select(Claim.claim_id, Claim.payload, Claim.payload_hash)
                .where(Claim.split == split)
            ).mappings().all()
            assert len(stored_claims) == len(source_claims)
            stored_by_id = {row["claim_id"]: row for row in stored_claims}
            for source_claim in source_claims:
                stored = stored_by_id[source_claim["claim_id"]]
                assert stored["payload"] == source_claim
                assert stored["payload_hash"] == sha256_canonical(source_claim)

            truth_count = connection.execute(
                select(text("count(*)"))
                .select_from(GroundTruth)
                .where(GroundTruth.split == split)
            ).scalar_one()
            assert truth_count == expected[split]["ground_truth"]

        active_rulesets = connection.execute(
            select(text("count(*)"))
            .select_from(RulesetVersion)
            .where(RulesetVersion.is_active.is_(True))
        ).scalar_one()
        assert active_rulesets == 1

        orphan_findings = connection.execute(
            text(
                "SELECT count(*) FROM app.findings f "
                "LEFT JOIN app.claims c USING (claim_id) WHERE c.claim_id IS NULL"
            )
        ).scalar_one()
        orphan_cases = connection.execute(
            text(
                "SELECT count(*) FROM app.review_cases rc "
                "LEFT JOIN app.claims c USING (claim_id) WHERE c.claim_id IS NULL"
            )
        ).scalar_one()
        assert orphan_findings == 0
        assert orphan_cases == 0


def test_ruleset_only_seed_does_not_import_claims_or_ground_truth(postgres_engine):
    with postgres_engine.connect() as connection:
        before = connection.execute(
            text(
                "SELECT "
                "(SELECT count(*) FROM app.claims), "
                "(SELECT count(*) FROM app.ground_truth)"
            )
        ).one()

    seed_ruleset(postgres_engine)

    with postgres_engine.connect() as connection:
        after = connection.execute(
            text(
                "SELECT "
                "(SELECT count(*) FROM app.claims), "
                "(SELECT count(*) FROM app.ground_truth)"
            )
        ).one()
        active_count = connection.scalar(
            select(text("count(*)"))
            .select_from(RulesetVersion)
            .where(RulesetVersion.is_active.is_(True))
        )
    assert after == before
    assert active_count == 1
