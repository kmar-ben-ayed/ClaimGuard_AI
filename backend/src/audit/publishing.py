"""The audit root pin and the daily digest, kept outside the database (review G1, options A and C).

* **Root pin.** Epoch keys are certified by the audit root (keys.provider). Verification must use
  a root public key that does not come from the server's own keys: CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY
  when the operator set one, else the pin file `root_public_key.txt` in CLAIMGUARD_AUDIT_DIGEST_DIR,
  written on the first start (trust on first use). Every later start compares the master key's root
  with the pin and refuses to run on a mismatch: a swapped master key cannot quietly re-certify history.
* **Daily digest.** Once a UTC day is over, its stamps are written to `digest-YYYY-MM-DD.jsonl` in
  the same folder and, when CLAIMGUARD_AUDIT_DIGEST_WEBHOOK is set, sent to that address (another
  system: an auditor's mailbox gateway, a chat channel, a second server). The scheduled check then
  compares the history with every digest published so far.

Copy the folder (or receive the webhook) somewhere the server cannot edit: a digest that only
lives on the server protects less, because whoever takes the server over can edit it too.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from keys.provider import ROOT_PUBLIC_KEY_ENV, KeyUnavailable, format_roots, parse_roots

from .epochs import digest

log = logging.getLogger(__name__)

DIGEST_DIR_ENV = "CLAIMGUARD_AUDIT_DIGEST_DIR"
DIGEST_WEBHOOK_ENV = "CLAIMGUARD_AUDIT_DIGEST_WEBHOOK"
PIN_FILE = "root_public_key.txt"


def digest_dir() -> Path | None:
    configured = os.getenv(DIGEST_DIR_ENV, "").strip()
    return Path(configured) if configured else None


def pinned_roots(provider, folder: Path | None = None) -> list[tuple[str, str | None]]:
    """The audit roots to verify with, the current one first (keys.provider.parse_roots).

    CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY, when set, is the pin (provider_from_environment has checked
    its first entry). Otherwise the pin file in the digest folder is: written on the first start,
    then a different master key is refused, unless it is a rotation: the app also holds the
    previous master key (CLAIMGUARD_MASTER_KEY_PREVIOUS) whose root is the pinned one. Then the
    old root is marked retired now, so it keeps vouching only for earlier epochs, and the new one
    is added. Without the old key nobody can add a root."""
    current = provider.root_public_hex()
    configured = parse_roots(os.getenv(ROOT_PUBLIC_KEY_ENV, ""))
    if configured:
        return configured
    folder = folder or digest_dir()
    if folder is None:
        log.warning("No audit root pin: set %s, or %s for a pin file", ROOT_PUBLIC_KEY_ENV, DIGEST_DIR_ENV)
        return [(current, None)]
    pin = folder / PIN_FILE
    if not pin.exists():
        folder.mkdir(parents=True, exist_ok=True)
        pin.write_text(format_roots([(current, None)]), encoding="utf-8")
        log.warning("Audit root pinned in %s on first start: copy it off this server, or set %s", pin, ROOT_PUBLIC_KEY_ENV)
        return [(current, None)]
    roots = parse_roots(pin.read_text(encoding="utf-8"))
    active = {key for key, until in roots if until is None}
    if current in active:
        return roots
    previous = getattr(provider, "previous_root_hex", None)
    if previous and previous in active:
        now = datetime.now(timezone.utc).isoformat().upper()
        roots = [(current, None)] + [(key, now if key == previous and until is None else until) for key, until in roots]
        pin.write_text(format_roots(roots), encoding="utf-8")
        log.warning("Master key rotation: audit root %s... retired, %s... pinned in %s; update %s off the server too",
                    previous[:16], current[:16], pin, ROOT_PUBLIC_KEY_ENV)
        return roots
    raise KeyUnavailable(f"The master key's audit root does not match the pin in {pin}: wrong master key?")


def published_lines(folder: Path | None = None) -> list[dict[str, Any]]:
    folder = folder or digest_dir()
    if folder is None or not folder.exists():
        return []
    lines = []
    for path in sorted(folder.glob("digest-*.jsonl")):
        lines.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    return lines


def publish_finished_days(store, folder: Path | None = None, *, today: date | None = None, send=None) -> list[Path]:
    """Write (and send) the digest of every finished day that has stamps and no digest yet."""
    folder = folder or digest_dir()
    if folder is None:
        return []
    folder.mkdir(parents=True, exist_ok=True)
    today = today or datetime.now(timezone.utc).date()
    first = store.run(lambda cursor: cursor.execute("SELECT MIN(stamped_at) FROM audit.stamps").fetchone()[0])
    if not first:
        return []
    written = []
    day = date.fromisoformat(first[:10])
    while day < today:
        path = folder / f"digest-{day.isoformat()}.jsonl"
        if not path.exists():
            lines = digest(store, day.isoformat())
            if lines:
                path.write_text("".join(json.dumps(line, sort_keys=True) + "\n" for line in lines), encoding="utf-8")
                written.append(path)
                (send or _send)(day.isoformat(), lines)
        day += timedelta(days=1)
    return written


def _send(day: str, lines: list[dict[str, Any]]) -> None:
    url = os.getenv(DIGEST_WEBHOOK_ENV, "").strip()
    if not url:
        return
    import httpx

    try:
        httpx.post(url, json={"type": "claimguard-audit-digest", "day": day, "stamps": lines}, timeout=10).raise_for_status()
    except Exception:
        log.error("Could not send the audit digest of %s to %s; the file is kept for a later copy", day, DIGEST_WEBHOOK_ENV)
