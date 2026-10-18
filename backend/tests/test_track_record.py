import copy
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from rule_engine.engine_core import (baseline, config, deciding_paths, load_jsonl, rule_track_record,
                                     with_current_confidence)
from rule_engine.track_record import UNABLE_CAP, TrackRecord, data_version, track_record, wilson_lower


class WilsonTests(unittest.TestCase):
    def test_a_small_sample_cannot_look_perfect(self):
        self.assertEqual(wilson_lower(600, 600), 0.9936)
        self.assertEqual(wilson_lower(20, 20), 0.8389)
        self.assertLess(wilson_lower(20, 20), wilson_lower(600, 600))

    def test_no_data_gives_no_number(self):
        self.assertIsNone(wilson_lower(0, 0))


class TrackRecordTests(unittest.TestCase):
    def test_confidence_is_per_status_given(self):
        record = TrackRecord("official", {"PASS": (500, 500), "FAIL": (14, 14)})
        self.assertGreater(record.confidence("PASS"), record.confidence("FAIL"))

    def test_a_status_never_given_takes_the_overall_record(self):
        record = TrackRecord("official", {"PASS": (500, 500), "FAIL": (14, 14)})
        self.assertEqual(record.confidence("NOT_APPLICABLE"), wilson_lower(514, 514))

    def test_unable_to_assess_stays_low(self):
        record = TrackRecord("official", {"UNABLE_TO_ASSESS": (600, 600)})
        self.assertEqual(record.confidence("UNABLE_TO_ASSESS"), UNABLE_CAP)

    def test_contradicted_outcomes_count_against_every_status(self):
        clean = TrackRecord("author", {"PASS": (10, 10)})
        waived = TrackRecord("author", {"PASS": (10, 10)}, contradicted=2)
        self.assertLess(waived.confidence("PASS"), clean.confidence("PASS"))

    def test_round_trip_through_provenance(self):
        record = TrackRecord("author", {"PASS": (9, 10), "FAIL": (3, 3)}, contradicted=1)
        self.assertEqual(TrackRecord.from_json(record.to_json()), record)


class EngineConfidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = config(BACKEND_ROOT)
        cls.claim = load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")[0]

    def test_official_rules_are_measured_on_every_labelled_claim(self):
        record = rule_track_record(self.cfg, "R001")
        self.assertEqual(record.method, "official")
        self.assertEqual(record.total, 600)  # 400 development + 150 validation + 50 labelled stress claims

    def test_each_finding_carries_its_rules_measured_confidence(self):
        for result in baseline(self.claim, self.cfg):
            record = rule_track_record(self.cfg, result["rule_id"])
            self.assertEqual(result["confidence"], record.confidence(result["status"]))
            self.assertEqual(result["confidence_kind"], "uncalibrated")

    def test_a_rule_without_known_outcomes_has_no_confidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "backend"
            for folder in ("rules", "schemas"):
                shutil.copytree(BACKEND_ROOT / folder, root / folder)
            (root / "data" / "development").mkdir(parents=True)
            shutil.copy(BACKEND_ROOT / "data" / "development" / "claims.jsonl", root / "data" / "development")
            cfg = config(root)  # claims but no expected results: nothing to measure against
            for result in baseline(self.claim, cfg):
                self.assertIsNone(result["confidence"])
                self.assertEqual(result["confidence_kind"], "not_probabilistic")


class StoredResultTests(unittest.TestCase):
    """Stored results get the confidence their rule has today, only from its current version."""

    @classmethod
    def setUpClass(cls):
        cls.cfg = config(BACKEND_ROOT)
        cls.claim = load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")[0]

    def test_a_result_from_the_current_version_gets_todays_confidence(self):
        stored = [{**result, "confidence": 0.98, "confidence_kind": "uncalibrated"} for result in baseline(self.claim, self.cfg)]
        for before, after in zip(stored, with_current_confidence(stored, self.cfg)):
            self.assertEqual(after["confidence"], rule_track_record(self.cfg, after["rule_id"]).confidence(after["status"]))
            self.assertEqual(before["confidence"], 0.98)  # the stored result itself is not changed

    def test_a_result_from_an_older_version_keeps_its_own(self):
        old = {**baseline(self.claim, self.cfg)[0], "rule_version": "0.9.0", "confidence": 0.98}
        self.assertEqual(with_current_confidence([old], self.cfg)[0]["confidence"], 0.98)

    def test_the_api_shows_the_cap_it_applies(self):
        record = TrackRecord("official", {"UNABLE_TO_ASSESS": (600, 600)})
        self.assertEqual(record.to_json()["unable_cap"], UNABLE_CAP)
        self.assertEqual(record.to_json()["confidence"]["UNABLE_TO_ASSESS"], UNABLE_CAP)


class CacheTests(unittest.TestCase):
    def test_only_the_latest_data_versions_are_kept(self):
        from rule_engine import track_record as module
        with tempfile.TemporaryDirectory() as tmp:
            for version in range(module.MAX_DATA_VERSIONS + 2):
                root = Path(tmp) / f"copy{version}"
                (root / "data" / "development").mkdir(parents=True)
                (root / "data" / "development" / "claims.jsonl").write_text(json.dumps({"claim_id": f"C{version}"}) + "\n")
                (root / "data" / "development" / "expected_results.jsonl").write_text("")
                module._official_outcomes(root, module.data_version(root))
        self.assertLessEqual(len(module._official), module.MAX_DATA_VERSIONS)

    def test_a_given_data_version_is_used_as_is(self):
        version = data_version(BACKEND_ROOT)
        cfg = config(BACKEND_ROOT)
        rule = next(r for r in cfg["rules"] if r["rule_id"] == "R001")
        record = track_record(BACKEND_ROOT, rule, cfg["specs"]["R001"], cfg["reference"], version)
        self.assertEqual(record.total, 600)


class DecidingPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = config(BACKEND_ROOT)
        cls.claim = load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")[0]

    def test_a_failed_check_names_what_it_read(self):
        claim = copy.deepcopy(self.claim)
        claim["currency"] = "USD"
        result = next(r for r in baseline(claim, self.cfg) if r["rule_id"] == "R015")
        self.assertEqual(result["status"], "FAIL")
        deciding = deciding_paths(claim, "R015", self.cfg)
        self.assertIn("/currency", deciding)
        self.assertTrue(set(deciding) <= {item["path"] for item in result["evidence"]})

    def test_deciding_paths_are_never_outside_the_evidence(self):
        for result in baseline(self.claim, self.cfg):
            evidence = {item["path"] for item in result["evidence"]}
            self.assertTrue(set(deciding_paths(self.claim, result["rule_id"], self.cfg)) <= evidence, result["rule_id"])


if __name__ == "__main__":
    unittest.main()
