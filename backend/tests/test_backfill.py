import hashlib
import json
import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from db.backfill import (
    SPLITS,
    _load_jsonl,
    _validate_unique_claim_ids,
    claim_row,
    safe_date,
    safe_decimal,
    sha256_canonical,
)
from rule_engine.engine_core import config
from rule_engine.ruleset_hash import ruleset_hash


class BackfillTests(unittest.TestCase):
    def test_ruleset_hash_preserves_engine_canonicalization(self):
        rules = config(BACKEND_ROOT)
        expected = hashlib.sha256(
            json.dumps(
                rules,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(ruleset_hash(rules), expected)

    def test_claim_row_keeps_payload_and_best_effort_columns(self):
        claim = {
            "claim_id": "C-1",
            "schema_version": "2.0",
            "submission_date": "2026-04-05",
            "total_amount": "19.25",
            "lines": [{"line_id": "L1"}, {"line_id": "L2"}],
        }
        result = claim_row(claim, "development")
        self.assertEqual(result["payload"], claim)
        self.assertEqual(result["payload_hash"], sha256_canonical(claim))
        self.assertEqual(result["submission_date"], date(2026, 4, 5))
        self.assertEqual(result["total_amount"], Decimal("19.25"))
        self.assertEqual(result["line_count"], 2)

    def test_bad_filter_values_do_not_abort_backfill(self):
        self.assertIsNone(safe_date("not-a-date"))
        self.assertIsNone(safe_date(None))
        self.assertIsNone(safe_decimal("not-a-number"))
        self.assertIsNone(safe_decimal("NaN"))
        self.assertIsNone(safe_decimal("1000000000000"))

    def test_backfill_rejects_claim_ids_reused_across_splits(self):
        with self.assertRaisesRegex(ValueError, "globally unique"):
            _validate_unique_claim_ids(
                {
                    "development": [{"claim_id": "C-1"}],
                    "stress": [{"claim_id": "C-1"}],
                }
            )

    def test_bundled_split_counts_and_identities_match_manifest(self):
        manifest = json.loads(
            (BACKEND_ROOT / "data" / "dataset_manifest.json").read_text(encoding="utf-8")
        )
        claims = {
            split: _load_jsonl(BACKEND_ROOT / "data" / split / "claims.jsonl")
            for split in SPLITS
        }
        _validate_unique_claim_ids(claims)

        for split in SPLITS:
            self.assertEqual(len(claims[split]), manifest["splits"][split]["claims"])
            expected = _load_jsonl(
                BACKEND_ROOT / "data" / split / "expected_results.jsonl"
            )
            self.assertEqual(len(expected), manifest["splits"][split]["rule_results"])

        for field in ("claim_id", "invoice_number", "patient_id", "member_id"):
            for left_index, left_split in enumerate(SPLITS):
                left = {claim[field] for claim in claims[left_split] if claim[field]}
                for right_split in SPLITS[left_index + 1:]:
                    right = {claim[field] for claim in claims[right_split] if claim[field]}
                    self.assertFalse(left.intersection(right), (field, left_split, right_split))

        for left_index, left_split in enumerate(SPLITS):
            left = {
                claim["coverage"]["coverage_id"]
                for claim in claims[left_split]
                if claim["coverage"].get("coverage_id")
            }
            for right_split in SPLITS[left_index + 1:]:
                right = {
                    claim["coverage"]["coverage_id"]
                    for claim in claims[right_split]
                    if claim["coverage"].get("coverage_id")
                }
                self.assertFalse(left.intersection(right), ("coverage_id", left_split, right_split))


if __name__ == "__main__":
    unittest.main()
