"""Optional HMAC-protected audit head checkpoint.

The key must be supplied outside the repository and the checkpoint should be
placed on storage with permissions separate from the JSONL ledger.
"""
import hashlib
import hmac
import json
import os
import tempfile
from pathlib import Path
from typing import Any


class CheckpointError(RuntimeError):
    pass


class AuditCheckpoint:
    KEY_ENV = "CLAIMGUARD_AUDIT_CHECKPOINT_KEY"
    PATH_ENV = "CLAIMGUARD_AUDIT_CHECKPOINT_PATH"
    INIT_ENV = "CLAIMGUARD_AUDIT_CHECKPOINT_INITIALIZE"

    def __init__(self, ledger_path: Path):
        raw_key = os.getenv(self.KEY_ENV, "")
        self.key = raw_key.encode("utf-8") if len(raw_key) >= 32 else None
        configured_path = os.getenv(self.PATH_ENV)
        self.path = Path(configured_path) if configured_path else Path(ledger_path).with_name(Path(ledger_path).name + ".checkpoint")
        ledger = Path(ledger_path).resolve()
        if self.path.resolve() in {ledger, ledger.with_name(ledger.name + ".lock")}:
            raise CheckpointError("Audit checkpoint must use a separate file from the ledger and its lock")

    @property
    def enabled(self) -> bool:
        return self.key is not None

    def _mac(self, body: dict[str, Any]) -> str:
        assert self.key is not None
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hmac.new(self.key, raw, hashlib.sha256).hexdigest()

    def check(self, count: int, head_hash: str) -> str:
        if not self.enabled:
            return "unavailable"
        if not self.path.exists():
            return "unavailable"
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
            body = {"version": 1, "event_count": count, "head_hash": head_hash}
            expected_mac = self._mac({"version": record["version"], "event_count": record["event_count"], "head_hash": record["head_hash"]})
            if not hmac.compare_digest(str(record["hmac_sha256"]), expected_mac):
                return "invalid"
            if record != {**body, "hmac_sha256": expected_mac}:
                return "invalid"
            return "verified"
        except (OSError, ValueError, TypeError, KeyError):
            return "unavailable"

    def initialize_empty(self) -> bool:
        return os.getenv(self.INIT_ENV, "").strip().lower() in {"1", "true", "yes"}

    def write(self, count: int, head_hash: str) -> None:
        if not self.enabled:
            return
        body = {"version": 1, "event_count": count, "head_hash": head_hash}
        record = {**body, "hmac_sha256": self._mac(body)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(record, stream, sort_keys=True, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
        except OSError as error:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise CheckpointError("Could not persist audit checkpoint") from error

