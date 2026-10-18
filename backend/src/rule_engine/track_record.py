"""How well each rule's implementation was validated: the confidence of its findings.

A rule's result on a claim is deterministic, so a finding's confidence is not a probability
the engine guesses. It is the rule's measured track record: on claims whose correct outcome is
known, how often did this implementation give the right status, counted per status it gave
("when R007 says FAIL, it was right on 31 of 31 claims").

Where the known outcomes come from, by how the rule was validated:

  official   the challenge rulebook's expected results (data/*/expected_results.jsonl, every
             split), used only while the rule still has the rulebook's text and version
  author     the outcomes the rule's author set while drafting it: corrections and confirmed
             test claims, measured when the rule was activated and stored with its revision

The number is the 95% Wilson lower bound of the share that was right, so a small sample
cannot look perfect (600/600 -> 0.994, 20/20 -> 0.839). A status the rule never gave on those
claims takes the rule's overall track record. UNABLE_TO_ASSESS is never above UNABLE_CAP: the
rule could not decide, whatever its track record. A rule with no known outcomes has no
confidence (None, "not_probabilistic").
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .catalogue import DATA_FILES, ReferenceData
from .interpreter import evaluate_rule
from .language import RuleSpec

SPLITS = ("development", "validation", "stress")
STATUSES = ("PASS", "FAIL", "UNABLE_TO_ASSESS", "NOT_APPLICABLE")
UNABLE = "UNABLE_TO_ASSESS"
UNABLE_CAP = 0.40
Z_95 = 1.959964


def wilson_lower(right: int, total: int, z: float = Z_95) -> float | None:
    """The lower end of the 95% Wilson interval for right/total (None without data)."""
    if total <= 0:
        return None
    share = right / total
    centre = share + z * z / (2 * total)
    margin = z * math.sqrt(share * (1 - share) / total + z * z / (4 * total * total))
    return round((centre - margin) / (1 + z * z / total), 4)


@dataclass(frozen=True)
class TrackRecord:
    """A rule's results on claims with a known outcome: status given -> [right, total]."""

    method: str
    by_status: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Known outcomes the rule contradicts whose given status was not kept (an author's outcomes
    # dropped when choosing a draft): counted wrong for every status.
    contradicted: int = 0

    @property
    def right(self) -> int:
        return sum(right for right, _ in self.by_status.values())

    @property
    def total(self) -> int:
        return sum(total for _, total in self.by_status.values())

    def confidence(self, status: str) -> float | None:
        right, total = self.by_status.get(status, (0, 0))
        if not total:
            right, total = self.right, self.total
        value = wilson_lower(right, total + self.contradicted)
        if value is not None and status == UNABLE:
            value = min(value, UNABLE_CAP)
        return value

    def to_json(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "right": self.right,
            "total": self.total + self.contradicted,
            "contradicted": self.contradicted,
            "by_status": {status: {"right": right, "total": total, "confidence": self.confidence(status)}
                          for status, (right, total) in sorted(self.by_status.items())},
            # What a finding with each status gets, including a status never given on these claims.
            "confidence": {status: self.confidence(status) for status in STATUSES},
            "unable_cap": UNABLE_CAP,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "TrackRecord":
        return cls(method=data["method"],
                   by_status={status: (int(counts["right"]), int(counts["total"]))
                              for status, counts in data.get("by_status", {}).items()},
                   contradicted=int(data.get("contradicted", 0)))


def measure(spec: RuleSpec, labelled: Iterable[tuple[dict[str, Any], str]], reference: ReferenceData,
            method: str, contradicted: int = 0) -> TrackRecord | None:
    """Run the spec on claims with a known outcome. None when there are none."""
    counts: dict[str, list[int]] = {}
    for claim, expected in labelled:
        try:
            got = evaluate_rule(spec, claim, reference).status
        except Exception:  # as run_rule: a rule that cannot be evaluated is unable to assess
            got = UNABLE
        tally = counts.setdefault(got, [0, 0])
        tally[0] += got == expected
        tally[1] += 1
    if not counts and not contradicted:
        return None
    return TrackRecord(method=method, by_status={status: (right, total) for status, (right, total) in counts.items()},
                       contradicted=contradicted)


# --------------------------------------------------------------------------- official outcomes

_lock = threading.Lock()
# The latest few data versions only (oldest dropped first), so edited data never piles up copies.
MAX_DATA_VERSIONS = 3
_official: dict[tuple, dict[tuple[str, str], list[tuple[dict[str, Any], str]]]] = {}
_records: dict[tuple, TrackRecord | None] = {}  # official measures only, keyed by data version first


def _files(root: Path) -> list[Path]:
    """The files a measure depends on: the labelled claims and the reference data rules read."""
    return ([root / "data" / split / name for split in SPLITS for name in ("claims.jsonl", "expected_results.jsonl")]
            + [root / "rules" / name for name in DATA_FILES])


_digests: dict[str, tuple[int, int, str]] = {}  # path -> (mtime, size, content hash): one entry per file


def _digest(path: Path) -> str | None:
    """The file's content hash, read again only when the file changes."""
    if not path.exists():
        return None
    stat = path.stat()
    resolved = str(path.resolve())
    known = _digests.get(resolved)
    if known is None or known[:2] != (stat.st_mtime_ns, stat.st_size):
        known = (stat.st_mtime_ns, stat.st_size, hashlib.sha256(path.read_bytes()).hexdigest())
        _digests[resolved] = known
    return known[2]


def _fingerprint(root: Path) -> tuple:
    """The official data's content: any change gives new measures, and copies of the same
    data (a test's temporary backend) share one."""
    return tuple((path.parent.name, path.name, _digest(path)) for path in _files(root))


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _official_outcomes(root: Path, key: tuple) -> dict[tuple[str, str], list[tuple[dict[str, Any], str]]]:
    """(rule_id, rule_source) -> [(claim, expected status)] over every split that has labels."""
    if key not in _official:
        outcomes: dict[tuple[str, str], list[tuple[dict[str, Any], str]]] = {}
        for split in SPLITS:
            claims_path = root / "data" / split / "claims.jsonl"
            expected_path = root / "data" / split / "expected_results.jsonl"
            if not (claims_path.exists() and expected_path.exists()):
                continue
            claims = {claim["claim_id"]: claim for claim in _load_jsonl(claims_path)}
            for row in _load_jsonl(expected_path):
                claim = claims.get(row["claim_id"])
                if claim is not None:
                    outcomes.setdefault((row["rule_id"], row.get("rule_source", "")), []).append((claim, row["status"]))
        _official[key] = outcomes
        while len(_official) > MAX_DATA_VERSIONS:
            dropped = next(iter(_official))
            del _official[dropped]
            for record_key in [k for k in _records if k[0] == dropped]:
                del _records[record_key]
    return _official[key]


def reference_version(root: Path) -> tuple:
    """The current version of the reference data rules read (policies, services, ...)."""
    with _lock:
        return tuple(_digest(Path(root) / "rules" / name) for name in DATA_FILES)


def data_version(root: Path) -> tuple:
    """The current version of the data measures depend on; pass it to track_record() when
    looking up many rules at once, so the files are checked once instead of once per rule."""
    with _lock:
        return _fingerprint(Path(root))


def track_record(root: Path, rule: dict[str, Any], stored: Any, reference: ReferenceData,
                 version: tuple | None = None) -> TrackRecord | None:
    """The track record of the running implementation of a rule (stored: a StoredSpec).

    Measured once per spec and data version, then reused. version: from data_version().
    """
    root = Path(root)
    with _lock:
        data_key = version if version is not None else _fingerprint(root)
        labelled = _official_outcomes(root, data_key).get((rule["rule_id"], rule.get("source", "")))
        if labelled:
            # Only official measures are cached: they depend on the spec and the data alone.
            key = (data_key, rule["rule_id"], rule.get("source", ""), stored.spec_sha256)
            if key not in _records:
                _records[key] = measure(stored.spec, labelled, reference, "official")
            return _records[key]
    saved = (stored.provenance or {}).get("track_record")  # this revision's own, set at activation
    return TrackRecord.from_json(saved) if saved else None
