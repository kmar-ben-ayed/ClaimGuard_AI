"""Alerts to a person, not only lines in the audit log (security plan Phase 7).

With CLAIMGUARD_ALERT_WEBHOOK set, these are posted as JSON ({"type": "claimguard-alert", "kind",
"at", "details"}) to that URL: a chat channel's incoming webhook, an on-call service, a mail relay.

    audit_integrity_failed     the audit chain, its checkpoint or its stamps do not verify
    break_glass_used           an emergency token was used
    login_rate_limited         one address reached the failed sign-in limit
    audit_epoch_closed_uncleanly   the API stopped without signing off its audit epoch
    backup_failed              the scheduled database backup did not complete
    requests_refused           a burst: at least CLAIMGUARD_ALERT_REFUSED_BURST (100) refused
                               requests in one counting window

Each kind is sent at most once per CLAIMGUARD_ALERT_QUIET_MINUTES (15), so a flood cannot become
a flood of alerts. Details carry hashes and counts only, never claim data, tokens or addresses.
Sending happens off the request: a slow or failing webhook never slows the app, and a failure is
logged.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("claimguard.alerts")

WEBHOOK_ENV = "CLAIMGUARD_ALERT_WEBHOOK"
ALERT_EVENTS = {"break_glass_used", "login_rate_limited", "audit_epoch_closed_uncleanly"}
SAFE_DETAILS = {"role", "method", "path", "failures", "window_seconds", "total", "distinct_callers",
                "epoch_id", "reason", "token_fingerprint"}

_lock = threading.Lock()
_last_sent: dict[str, float] = {}


def _quiet_seconds() -> float:
    return 60 * float(os.getenv("CLAIMGUARD_ALERT_QUIET_MINUTES", "15") or 15)


def _post(url: str, body: dict[str, Any]) -> None:
    import httpx

    try:
        httpx.post(url, json=body, timeout=10).raise_for_status()
    except Exception as error:
        log.error("Could not send the %s alert (%s)", body["kind"], type(error).__name__)


def alert(kind: str, details: dict[str, Any] | None = None, *, send=None) -> bool:
    """Send one alert of this kind unless one went out recently. True when it was sent."""
    url = os.getenv(WEBHOOK_ENV, "").strip()
    log.warning("ALERT %s %s", kind, details or {})
    if not url and send is None:
        return False
    now = time.monotonic()
    with _lock:
        last = _last_sent.get(kind)
        if last is not None and now - last < _quiet_seconds():
            return False
        _last_sent[kind] = now
    body = {"type": "claimguard-alert", "kind": kind, "at": datetime.now(timezone.utc).isoformat(),
            "details": {key: value for key, value in (details or {}).items() if key in SAFE_DETAILS}}
    if send is not None:
        send(body)
    else:
        threading.Thread(target=_post, args=(url, body), name="alert", daemon=True).start()
    return True


def on_audit_event(event_type: str, payload: dict[str, Any]) -> None:
    """The audit logger's listener: the events above become alerts."""
    if event_type in ALERT_EVENTS:
        alert(event_type, payload)
    elif event_type == "requests_refused" and payload.get("total", 0) >= int(os.getenv("CLAIMGUARD_ALERT_REFUSED_BURST", "100") or 100):
        alert("requests_refused", payload)


def on_audit_failure(reason: str) -> None:
    alert("audit_integrity_failed", {"reason": reason[:200]})
