"""Observable explanation-quality signals and reviewer escalation metadata."""

import re
from typing import Any

from review.settings import REVIEW_CONFIG

COMPLETENESS_MIN = REVIEW_CONFIG["completeness_min"]
GROUNDING_MIN = REVIEW_CONFIG["grounding_min"]
# Where an explanation came from: a model ("llm"), nothing to review ("skipped"), the scripted
# provider ("mock"), or the engine's own text where a model explanation was needed ("fallback").
SOURCES = {"llm", "skipped", "mock", "fallback"}

_POSITIVE_CLAIM = re.compile(r"\b(valid|passes?|passed|compliant|approved|no issue)\b", re.IGNORECASE)
_NEGATIVE_CLAIM = re.compile(r"\b(invalid|fails?|failed|non-compliant|not approved|violation|issue found)\b", re.IGNORECASE)
# UNABLE_TO_ASSESS reached no verdict: saying the claim failed contradicts it as much as saying it passed.
_FAILURE_CLAIM = re.compile(r"\b(fails|failed|violates|violated|violation)\b", re.IGNORECASE)
# Negations, and hedges that keep a sentence from asserting the verdict ("whether it failed").
_NEGATORS = {"not", "no", "never", "isn't", "doesn't", "cannot", "can't", "without", "whether", "if", "may", "might", "could"}


def missing_paths(finding: dict[str, Any]) -> list[str]:
    """Return evidence paths whose observed values are absent."""
    evidence = finding.get("evidence")
    if not isinstance(evidence, list):
        return []
    return list(dict.fromkeys(
        item["path"]
        for item in evidence
        if isinstance(item, dict)
        and item.get("value") is None
        and isinstance(item.get("path"), str)
    ))


def evidence_completeness(finding: dict[str, Any]) -> float | None:
    """Return the present-value share for UNABLE_TO_ASSESS findings."""
    if finding.get("status") != "UNABLE_TO_ASSESS":
        return None

    evidence = finding.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        return None

    known = sum(
        1 for item in evidence
        if isinstance(item, dict) and item.get("value") is not None
    )
    return round(known / len(evidence), 2)


def grounding(finding: dict[str, Any], explanation: Any) -> float | None:
    """Measure the share of allowed evidence paths that the explanation cites."""
    evidence = finding.get("evidence")
    if not isinstance(evidence, list):
        return None
    decisive = finding.get("decisive_evidence_paths")
    allowed_paths = set(decisive) if isinstance(decisive, list) else {
        item["path"]
        for item in evidence
        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"]
    }
    if not allowed_paths:
        return None

    cited_paths = explanation.get("cited_evidence_paths", []) if isinstance(explanation, dict) else []
    cited = {path for path in cited_paths if isinstance(path, str)}
    return round(len(cited & allowed_paths) / len(allowed_paths), 2)


def explanation_contradicts_status(finding: dict[str, Any], explanation: Any) -> bool:
    """Detect plainly contradictory pass/fail wording without altering the rule verdict."""
    if not isinstance(explanation, dict):
        return False
    text = explanation.get("explanation", "")
    if not isinstance(text, str):
        return False
    status = str(finding.get("status", "")).upper()
    patterns = (
        [_POSITIVE_CLAIM, _FAILURE_CLAIM] if status == "UNABLE_TO_ASSESS"
        else [_POSITIVE_CLAIM] if status in {"FAIL", "NOT_IMPLEMENTED"}
        else [_NEGATIVE_CLAIM] if status in {"PASS", "NOT_APPLICABLE"}
        else []
    )
    for pattern in patterns:
        for match in pattern.finditer(text):
            preceding = text[max(0, match.start() - 24):match.start()].casefold()
            words = re.findall(r"[a-z']+", preceding)
            if not any(word in _NEGATORS for word in words[-3:]):
                return True
    return False


def assess(finding: dict[str, Any], explanation: Any, source: str) -> dict[str, Any]:
    """Return quality signals and review reasons, preserving the deterministic result."""
    if not isinstance(finding, dict):
        raise TypeError("finding must be a dictionary")
    if source not in SOURCES:
        raise ValueError(f"source must be one of {sorted(SOURCES)}")

    completeness = evidence_completeness(finding)
    absent_paths = missing_paths(finding)
    grounding_score = grounding(finding, explanation)
    status = str(finding.get("status", "")).upper()
    severity = str(finding.get("severity", "low")).lower()
    contradicts = explanation_contradicts_status(finding, explanation)

    reasons = []
    if status == "NOT_IMPLEMENTED":
        reasons.append("not_implemented")
    elif severity in {"high", "critical"} and status in {"FAIL", "UNABLE_TO_ASSESS"}:
        reasons.append("high_severity")
    if status == "UNABLE_TO_ASSESS" and not finding.get("evidence"):
        reasons.append("no_evidence")
    if completeness is not None and completeness < COMPLETENESS_MIN:
        reasons.append("low_evidence_completeness")
    if source == "fallback":
        reasons.append("ai_explanation_failed")
    if source == "llm" and grounding_score is not None and grounding_score < GROUNDING_MIN:
        reasons.append("weak_grounding")
    if contradicts:
        reasons.append("explanation_contradicts_status")

    severity_rank = {"high": 3, "medium": 2, "low": 1}
    status_rank = {"FAIL": 2, "UNABLE_TO_ASSESS": 1}
    line_ids = finding.get("affected_line_ids")
    line_count = len(line_ids) if isinstance(line_ids, list) else 0
    priority = (
        severity_rank.get(severity, 0) * status_rank.get(status, 0) * (1 + line_count)
        if status not in {"PASS", "NOT_APPLICABLE", "NOT_IMPLEMENTED"}
        else 1000 if status == "NOT_IMPLEMENTED"
        else 0
    )

    # The finding's confidence is its rule's measured track record (rule_engine.track_record),
    # passed on unchanged: how the explanation was written never changes how sure the result is.
    confidence = finding.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        confidence = None
    return {
        "confidence": confidence,
        "confidence_kind": finding.get("confidence_kind", "uncalibrated") if confidence is not None else "not_probabilistic",
        "evidence_completeness": completeness,
        "missing_paths": absent_paths,
        "explanation_grounding": grounding_score,
        "explanation_source": source,
        "explanation_contradicts_status": contradicts,
        "review_priority": priority,
        "escalate": bool(reasons),
        "escalation_reasons": list(dict.fromkeys(reasons)),
    }
