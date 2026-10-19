import hashlib
import json
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any


def sha256_canonical(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def safe_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def safe_decimal(value: Any) -> Decimal | None:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not amount.is_finite() or amount.copy_abs() >= Decimal("1000000000000"):
        return None
    return amount


def claim_row(
    claim: dict[str, Any],
    split: str | None,
    batch_id: Any = None,
) -> dict[str, Any]:
    return {
        "claim_id": claim["claim_id"],
        "batch_id": batch_id,
        "split": split,
        "schema_version": claim.get("schema_version", "1.0.0"),
        "payload": claim,
        "payload_hash": sha256_canonical(claim),
        "patient_id": claim.get("patient_id"),
        "member_id": claim.get("member_id"),
        "provider_id": claim.get("provider_id"),
        "payer_id": claim.get("payer_id"),
        "policy_id": claim.get("policy_id"),
        "diagnosis_code": claim.get("diagnosis_code"),
        "submission_date": safe_date(claim.get("submission_date")),
        "currency": claim.get("currency"),
        "total_amount": safe_decimal(claim.get("total_amount")),
        "line_count": len(claim.get("lines") or []),
    }
