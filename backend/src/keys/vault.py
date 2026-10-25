"""Encryption of stored records at rest (security plan P2.3).

seal(value, aad) turns any JSON value into one string:

    cg1:<kek id>:<wrapped data key>:<nonce>:<ciphertext>      (base64url parts)

A fresh random 256-bit data key encrypts the record with AES-256-GCM (random 96-bit nonce, so a
nonce never repeats under a key: each key encrypts once). The data key is wrapped by the KEK
(keys.provider). aad names the record and the field ("claims/CG-1/claim"), so a ciphertext copied
into another row or column does not decrypt. Rotating the KEK rewraps only the small data keys.

unseal(value, aad) returns the original value. Values written before encryption was turned on
are returned as they are (review E5: readers accept both until python -m keys.reencrypt has
sealed every row). Once it has, set CLAIMGUARD_REQUIRE_SEALED=true: a plaintext value is then
refused, so a row written or restored around the encryption cannot be read as if it were valid.

This protects data at rest: a database copy, a backup, or SQL access sees only ciphertext. The
running app decrypts in memory, so it does not protect against a takeover of the app itself.
Without CLAIMGUARD_MASTER_KEY nothing is sealed, and reading a sealed record fails loudly.
"""

from __future__ import annotations

import base64
import json
import os
import threading
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .provider import KeyProvider, KeyUnavailable

PREFIX = "cg1:"
REQUIRE_SEALED_ENV = "CLAIMGUARD_REQUIRE_SEALED"

_lock = threading.Lock()
_provider: KeyProvider | None = None


def configure(provider: KeyProvider | None) -> None:
    global _provider
    with _lock:
        _provider = provider


def current() -> KeyProvider | None:
    return _provider


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def is_sealed(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def seal(value: Any, aad: str, provider: KeyProvider | None = None) -> Any:
    """The sealed string, or the value itself when no master key is configured."""
    provider = provider or _provider
    if provider is None:
        return value
    # Always encrypted, even text that already looks sealed: a value copied from another record
    # is stored as this record's own ciphertext, never adopted as it is.
    data_key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    plaintext = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(data_key).encrypt(nonce, plaintext, aad.encode("utf-8"))
    kek_id, wrapped = provider.wrap(data_key, aad.encode("utf-8"))
    return PREFIX + ":".join((kek_id, _b64(wrapped), _b64(nonce), _b64(ciphertext)))


def require_sealed() -> bool:
    return os.getenv(REQUIRE_SEALED_ENV, "").strip().lower() in {"1", "true", "yes"}


def unseal(value: Any, aad: str, provider: KeyProvider | None = None) -> Any:
    if not is_sealed(value):
        if value is not None and require_sealed():
            raise KeyUnavailable(f"record {aad} is not encrypted and {REQUIRE_SEALED_ENV} is on; run python -m keys.reencrypt")
        return value  # written before encryption was on
    provider = provider or _provider
    if provider is None:
        raise KeyUnavailable("this record is encrypted; set CLAIMGUARD_MASTER_KEY to read it")
    try:
        kek_id, wrapped, nonce, ciphertext = value[len(PREFIX):].split(":")
        data_key = provider.unwrap(kek_id, _unb64(wrapped), aad.encode("utf-8"))
        plaintext = AESGCM(data_key).decrypt(_unb64(nonce), _unb64(ciphertext), aad.encode("utf-8"))
    except (ValueError, InvalidTag) as error:
        raise KeyUnavailable(f"record {aad} does not decrypt: wrong key, or the ciphertext was moved or changed") from error
    return json.loads(plaintext)


def rewrap(value: Any, aad: str, provider: KeyProvider | None = None) -> Any:
    """The same ciphertext with its data key wrapped by the current KEK (KEK rotation)."""
    provider = provider or _provider
    if not is_sealed(value) or provider is None:
        return value
    kek_id, wrapped, nonce, ciphertext = value[len(PREFIX):].split(":")
    if kek_id == provider.kek_id:
        return value
    data_key = provider.unwrap(kek_id, _unb64(wrapped), aad.encode("utf-8"))
    new_kek_id, new_wrapped = provider.wrap(data_key, aad.encode("utf-8"))
    return PREFIX + ":".join((new_kek_id, _b64(new_wrapped), nonce, ciphertext))


def kek_of(value: Any) -> str | None:
    return value[len(PREFIX):].split(":", 1)[0] if is_sealed(value) else None


def seal_json(value: Any, aad: str) -> str:
    """For a JSON or text column: the column text of the sealed (or plain) value."""
    return json.dumps(seal(value, aad), ensure_ascii=False)


def unseal_json(text: str | None, aad: str) -> Any:
    return None if text is None else unseal(json.loads(text), aad)
