import hashlib
import json
from typing import Any


def ruleset_hash(rules_config: dict[str, Any]) -> str:
    canonical = json.dumps(
        rules_config,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()
