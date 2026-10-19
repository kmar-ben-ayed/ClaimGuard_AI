"""Explicit operator recovery for an already-investigated audit checkpoint mismatch."""
import argparse
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from .chain import GENESIS_HASH, verify_chain
from .checkpoint import AuditCheckpoint, CheckpointError
from .store import AuditStore


def preserve_and_reanchor(ledger_path: Path, evidence_dir: Path, *, confirmed: bool) -> dict:
    if not confirmed:
        raise ValueError("Explicit operator confirmation is required")
    ledger_path = Path(ledger_path)
    if not ledger_path.is_file():
        raise FileNotFoundError("Audit ledger does not exist")
    store = AuditStore(ledger_path)
    checkpoint = AuditCheckpoint(ledger_path)
    if not checkpoint.enabled:
        raise CheckpointError(f"Set {checkpoint.KEY_ENV} from the deployment secret manager before recovery")
    with store.locked():
        entries = store.all_entries()
        valid, broken_index = verify_chain(entries)
        if not valid:
            raise ValueError(f"Refusing recovery because the ledger chain is invalid at index {broken_index}")
        head_hash = entries[-1].entry_hash if entries else GENESIS_HASH
        if checkpoint.check(len(entries), head_hash) == "verified":
            raise ValueError("Checkpoint already matches the ledger; no recovery is needed")
        evidence_dir = Path(evidence_dir)
        evidence_dir.mkdir(parents=True, exist_ok=False)
        shutil.copy2(ledger_path, evidence_dir / "ledger.before-recovery.jsonl")
        prior_checkpoint = checkpoint.path
        if prior_checkpoint.exists():
            shutil.copy2(prior_checkpoint, evidence_dir / "checkpoint.before-recovery.json")
        report = {
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "ledger_path": str(ledger_path.resolve()),
            "checkpoint_path": str(prior_checkpoint.resolve()),
            "preserved_event_count": len(entries),
            "preserved_head_hash": head_hash,
            "chain_valid_before_reanchor": True,
            "prior_checkpoint_status": checkpoint.check(len(entries), head_hash),
            "operator_confirmed": True,
        }
        (evidence_dir / "recovery.json").write_text(json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        checkpoint.write(len(entries), head_hash)
        return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--evidence-dir", type=Path, required=True, help="New, empty path used to preserve pre-recovery files")
    parser.add_argument("--confirm-current-chain", action="store_true", help="Confirm incident review and explicitly establish a new trust baseline")
    args = parser.parse_args()
    report = preserve_and_reanchor(args.ledger, args.evidence_dir, confirmed=args.confirm_current_chain)
    print(json.dumps({"checkpoint_reanchored": True, **report}, indent=2))


if __name__ == "__main__":
    main()
