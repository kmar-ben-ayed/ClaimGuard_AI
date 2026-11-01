import hashlib
import json

from .models import AuditEntry

GENESIS_HASH = "0" * 64


def compute_hash(entry: AuditEntry) -> str:
    content = {
        "index": entry.index,
        "timestamp": entry.timestamp,
        "event_type": entry.event_type,
        "claim_id": entry.claim_id,
        "actor": entry.actor,
        "payload": entry.payload,
        "prev_hash": entry.prev_hash,
    }
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_chain(entries: list[AuditEntry]) -> tuple[bool, int | None]:
    """The whole chain, from the first event."""
    return verify_segment(entries, 0, GENESIS_HASH)


def verify_segment(entries: list[AuditEntry], first_index: int, previous_hash: str) -> tuple[bool, int | None]:
    """Consecutive events that must start at first_index and link to previous_hash (the hash of
    the event before them, or GENESIS_HASH). Returns the index of the first broken event."""
    expected_previous = previous_hash
    for expected_index, entry in enumerate(entries, first_index):
        if (
            type(entry.index) is not int
            or not isinstance(entry.timestamp, str)
            or not isinstance(entry.event_type, str)
            or not isinstance(entry.claim_id, str)
            or not isinstance(entry.actor, str)
            or not isinstance(entry.payload, dict)
            or not isinstance(entry.prev_hash, str)
            or not isinstance(entry.entry_hash, str)
            or len(entry.prev_hash) != 64
            or len(entry.entry_hash) != 64
            or any(char not in "0123456789abcdef" for char in entry.prev_hash + entry.entry_hash)
        ):
            return False, expected_index
        if entry.index != expected_index or entry.prev_hash != expected_previous:
            return False, expected_index
        try:
            calculated_hash = compute_hash(entry)
        except (TypeError, ValueError):
            return False, expected_index
        if calculated_hash != entry.entry_hash:
            return False, expected_index
        expected_previous = entry.entry_hash
    return True, None
