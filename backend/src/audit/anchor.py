"""Write a signed snapshot of the PostgreSQL audit-chain head."""

import json
import os

from db.session import engine
from .pg_store import PostgresAuditStore


def main() -> None:
    key = os.environ.get("AUDIT_ANCHOR_KEY")
    if not key or len(key.encode("utf-8")) < 32:
        raise SystemExit("AUDIT_ANCHOR_KEY must be configured with at least 32 bytes.")
    anchor = PostgresAuditStore(engine).anchor_head(
        key.encode("utf-8"), note="scheduled audit head anchor"
    )
    if anchor is None:
        raise SystemExit("The audit chain is empty; no anchor was written.")
    print(
        json.dumps(
            {
                "last_idx": anchor["last_idx"],
                "head_hash": anchor["head_hash"],
                "signature": anchor["signature"],
                "anchored_at": anchor["anchored_at"].isoformat(),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
