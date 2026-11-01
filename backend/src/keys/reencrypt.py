"""Encrypt the records stored before encryption was on, and rewrap them after a key rotation (review E5).

    python -m keys.reencrypt              # seal plaintext rows; rewrap rows under an older KEK
    python -m keys.reencrypt --decrypt    # the way back: every sealed row to plaintext

Run it as the app's database login (DATABASE_URL) with CLAIMGUARD_MASTER_KEY set, after a key
backup and its drill (python -m keys.backup). Rows are handled in small batches, one transaction
each. Every new value is decrypted again and compared with the original before it is written,
and a row is only written if nobody changed it in the meantime, so the app can keep running and
an interrupted run can simply be started again. The read cache picks the new values up on its
next refresh.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from typing import Callable

from db.sql import Sql

from .provider import KeyProvider, provider_from_environment
from .vault import is_sealed, kek_of, rewrap, seal, unseal


@dataclass(frozen=True)
class Column:
    table: str
    key: str
    column: str
    aad: Callable[[str], str]
    json: bool = True  # a JSON column (the sealed string is stored as a JSON string) or a text column


COLUMNS = [
    Column("claims", "claim_id", "claim", lambda key: f"claims/{key}/claim"),
    Column("claims", "claim_id", "evaluation", lambda key: f"claims/{key}/evaluation"),
    Column("claims", "claim_id", "fhir_findings", lambda key: f"claims/{key}/fhir"),
    Column("ingestion_state", "id", "response", lambda key: "ingestion_state"),
    Column("ingestion_fingerprints", "fingerprint", "response", lambda key: f"fingerprints/{key}"),
    Column("claim_workflow", "claim_id", "record", lambda key: f"workflow/{key}"),
    Column("evidence_documents", "document_id", "filename", lambda key: f"evidence/{key}/filename", json=False),
    Column("evidence_passages", "passage_id", "text", lambda key: f"evidence/{key}/text", json=False),
]


def _new_value(stored, aad: str, provider: KeyProvider, decrypt: bool):
    """The value to write, or None when the row is already as wanted."""
    if decrypt:
        return unseal(stored, aad, provider) if is_sealed(stored) else None
    if not is_sealed(stored):
        return seal(stored, aad, provider)
    return rewrap(stored, aad, provider) if kek_of(stored) != provider.kek_id else None


def run(url: str, provider: KeyProvider, *, decrypt: bool = False, batch: int = 200, report=print) -> dict[str, int]:
    sql = Sql(url)
    changed: dict[str, int] = {}
    for spec in COLUMNS:
        name = f"{spec.table}.{spec.column}"
        changed[name] = 0
        after = ""
        while True:
            rows = sql.query(
                f"SELECT {spec.key}, {spec.column} FROM {spec.table} WHERE CAST({spec.key} AS TEXT) > ? "
                f"ORDER BY CAST({spec.key} AS TEXT) LIMIT ?", (after, batch))
            if not rows:
                break
            with sql.transaction() as db:
                for key, raw in rows:
                    key = str(key)
                    if raw is None:
                        continue
                    stored = json.loads(raw) if spec.json else raw
                    aad = spec.aad(key)
                    new = _new_value(stored, aad, provider, decrypt)
                    if new is None:
                        continue
                    old = unseal(stored, aad, provider) if is_sealed(stored) else stored
                    if (unseal(new, aad, provider) if is_sealed(new) else new) != old:  # never write what does not read back
                        raise RuntimeError(f"{name} {key}: the new value does not decrypt to the old one; stopped")
                    encoded = json.dumps(new, ensure_ascii=False) if spec.json else new
                    db.execute(
                        f"UPDATE {spec.table} SET {spec.column} = ? WHERE CAST({spec.key} AS TEXT) = ? AND {spec.column} = ?",
                        (encoded, key, raw))
                    changed[name] += db.rowcount
            after = str(rows[-1][0])
        report(f"{name}: {changed[name]} row(s) {'decrypted' if decrypt else 'sealed or rewrapped'}")
    return changed


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m keys.reencrypt", description=__doc__.split("\n\n")[0])
    parser.add_argument("--decrypt", action="store_true", help="turn every sealed row back into plaintext")
    parser.add_argument("--batch", type=int, default=200)
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    args = parser.parse_args(argv)
    provider = provider_from_environment()
    if provider is None or not args.database_url:
        raise SystemExit("Set CLAIMGUARD_MASTER_KEY and DATABASE_URL first.")
    run(args.database_url, provider, decrypt=args.decrypt, batch=args.batch)


if __name__ == "__main__":
    sys.exit(main())
