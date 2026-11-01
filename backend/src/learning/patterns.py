"""The small, pure pieces of learning from reviewer overrides (docs/LEARNING.md).

Nothing here reads or writes storage: which field paths an edit changed, which version of a rule
a review was about, and a claim with its identities masked before the rule drafter sees it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from rule_authoring.oracle import redact

REASON_CATEGORIES = (
    "implementation_mismatch",  # the rule's code does not do what its text says
    "rule_too_strict",          # the text is right as written but stricter than the policy means
    "missing_exception",        # the text misses a case the policy allows
    "data_entry_error",         # the claim's data was wrong: fix the claim, not the rule
    "wrong_reference_data",     # a provider, code or policy list is wrong: fix the reference data
    "other",
)
# Reasons that say the rule is wrong. Implementation: same text, new code. Policy: new text first.
IMPLEMENTATION_CATEGORIES = frozenset({"implementation_mismatch"})
POLICY_CATEGORIES = frozenset({"rule_too_strict", "missing_exception"})
RULE_CATEGORIES = IMPLEMENTATION_CATEGORIES | POLICY_CATEGORIES

EXPECTED_STATUSES = ("PASS", "FAIL", "UNABLE_TO_ASSESS", "NOT_APPLICABLE")
# A finding a fix pattern starts from: an edit that made a FAIL or UNABLE_TO_ASSESS pass.
FIXABLE_STATUSES = ("FAIL", "UNABLE_TO_ASSESS")



def proposal_kind(category: str) -> str | None:
    if category in IMPLEMENTATION_CATEGORIES:
        return "implementation"
    if category in POLICY_CATEGORIES:
        return "policy"
    return None


def _escape(segment: str) -> str:
    return segment.replace("~", "~0").replace("/", "~1")


def changed_paths(before: Any, after: Any, prefix: str = "") -> list[str]:
    """JSON pointers to every value that differs, with list indexes as * ("/lines/*/quantity").

    Only paths: the values themselves are never returned. A whole object or list that appears or
    disappears is one path (its own), not one per value inside it.
    """
    found: set[str] = set()
    _walk(before, after, prefix, found)
    return sorted(found)


def _walk(before: Any, after: Any, path: str, found: set[str]) -> None:
    if isinstance(before, dict) and isinstance(after, dict):
        for key in set(before) | set(after):
            child = f"{path}/{_escape(str(key))}"
            if key not in before or key not in after:
                found.add(child)
            else:
                _walk(before[key], after[key], child, found)
        return
    if isinstance(before, list) and isinstance(after, list):
        child = f"{path}/*"
        for index in range(max(len(before), len(after))):
            if index >= len(before) or index >= len(after):
                found.add(child)
            else:
                _walk(before[index], after[index], child, found)
        return
    if before != after:
        found.add(path or "/")


def paths_sha256(paths: list[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(paths)).encode("utf-8")).hexdigest()


def rule_version(cfg: dict[str, Any] | None, rule_id: str) -> str | None:
    """The running implementation a review was about: the rule's version and its spec's hash.
    A new revision (new spec) starts its counts from zero."""
    if not cfg:
        return None
    rule = next((item for item in cfg.get("rules", []) if item.get("rule_id") == rule_id), None)
    stored = (cfg.get("specs") or {}).get(rule_id)
    if rule is None or stored is None:
        return None
    return f"{rule.get('version') or '0'}:{stored.spec_sha256[:16]}"


def mask_identities(claim: dict[str, Any]) -> dict[str, Any]:
    """A copy of a claim for the rule drafter, hidden the way every claim shown to a model is
    (rule_authoring.oracle.redact, review E6): people's identifiers replaced by consistent
    pseudonyms, free text replaced. One definition of what is personal, for the whole project."""
    return redact(claim, set())
