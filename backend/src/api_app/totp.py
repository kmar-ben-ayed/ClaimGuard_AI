"""Time-based one-time codes (RFC 6238), the second step of signing in (review E3).

Any authenticator app works (Google Authenticator, Microsoft Authenticator, 1Password, Aegis...):
six digits from HMAC-SHA1 over 30-second steps. A code is accepted one step early or late, for
clock drift, and never twice: the last step used is remembered, so a code seen over someone's
shoulder cannot be replayed. The shared secret is stored encrypted (keys.vault).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

STEP_SECONDS = 30
DIGITS = 6
DRIFT_STEPS = 1


def new_secret() -> str:
    """160 random bits in base32, the form authenticator apps take."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _code(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def current_step(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def code_at(secret: str, now: float | None = None) -> str:
    return _code(secret, current_step(now))


def accepted_step(secret: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """The step this code belongs to, if it is valid and newer than the last one used; else None."""
    code = code.strip().replace(" ", "")
    if len(code) != DIGITS or not code.isdigit():
        return None
    step = current_step(now)
    for candidate in range(step - DRIFT_STEPS, step + DRIFT_STEPS + 1):
        if (last_step is None or candidate > last_step) and hmac.compare_digest(_code(secret, candidate), code):
            return candidate
    return None


def provisioning_uri(secret: str, email: str, issuer: str = "ClaimGuard") -> str:
    """The otpauth:// address an authenticator app adds (typed in, or shown as a QR code)."""
    return (f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}")


def new_recovery_codes(count: int = 8) -> list[str]:
    """One-time codes for a lost phone, shown once; only their hashes are stored."""
    return ["-".join(secrets.token_hex(3) for _ in range(3)) for _ in range(count)]


def recovery_hash(code: str) -> str:
    return hashlib.sha256(code.strip().lower().replace(" ", "").encode("utf-8")).hexdigest()
