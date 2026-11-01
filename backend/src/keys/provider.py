"""Where ClaimGuard's keys come from (security plan P2.1), behind one small interface.

Every key the app uses is derived from one master secret with HKDF-SHA256, a separate label per
job, so no key ever does two jobs (review G3):

    claimguard/kek/v1          wraps each record's data key (AES-256-GCM, see keys.vault)
    claimguard/pepper/v1       keyed hashes of emails, addresses and free text (HMAC-SHA256)
    claimguard/audit-root/v1   Ed25519 key that certifies each audit epoch's signing key
    claimguard/backup/v1       encrypts database backups (python -m db.backup)

The master secret is CLAIMGUARD_MASTER_KEY (random, at least 32 bytes, checked like the audit
checkpoint key), or CLAIMGUARD_MASTER_KEY_FILE: a passphrase-encrypted key file in the
`python -m keys.backup export` format, opened with CLAIMGUARD_MASTER_KEY_PASSPHRASE (or the file
CLAIMGUARD_MASTER_KEY_PASSPHRASE_FILE names), so the key itself is never in the environment. CLAIMGUARD_MASTER_KEY_PREVIOUS, while set, still unwraps data keys wrapped
before a rotation (python -m keys.reencrypt rewraps them). LocalKeyProvider holds the derived
keys in this process; a Vault Transit, cloud KMS or HSM provider implements the KeyProvider
protocol below, so the app never depends on one vendor.

Audit epoch signing keys are not derived: each is generated at random, lives only in memory
and is dropped when its epoch closes (review G2), so a later server takeover cannot re-sign an
earlier epoch. Python cannot guarantee the bytes are wiped from memory; the key object is
released and never written anywhere.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from audit.checkpoint import CheckpointError, checkpoint_key

MASTER_KEY_ENV = "CLAIMGUARD_MASTER_KEY"
PREVIOUS_MASTER_KEY_ENV = "CLAIMGUARD_MASTER_KEY_PREVIOUS"
ROOT_PUBLIC_KEY_ENV = "CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY"
MASTER_KEY_FILE_ENV = "CLAIMGUARD_MASTER_KEY_FILE"
PASSPHRASE_ENV = "CLAIMGUARD_MASTER_KEY_PASSPHRASE"
PASSPHRASE_FILE_ENV = "CLAIMGUARD_MASTER_KEY_PASSPHRASE_FILE"


class KeyUnavailable(RuntimeError):
    """A key is missing, malformed, or does not match (a ciphertext from an unknown key)."""


def _derive(master: bytes, label: str, length: int = 32) -> bytes:
    return HKDF(algorithm=SHA256(), length=length, salt=None, info=label.encode("ascii")).derive(master)


def public_key_hex(key: Ed25519PublicKey) -> str:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


def parse_roots(text: str) -> list[tuple[str, str | None]]:
    """A root pin: entries separated by commas or new lines, the current root first. An entry is
    "<hex>" or "<hex>@<ISO time>": a root retired at that time, which still vouches for audit
    epochs opened before it, never for later ones (a master key rotation, review G3)."""
    roots = []
    for entry in text.replace(",", "\n").splitlines():
        entry = entry.strip().lower()
        if entry:
            key, _, until = entry.partition("@")
            roots.append((key.strip(), until.strip().upper() or None))
    return roots


def format_roots(roots: list[tuple[str, str | None]]) -> str:
    return "\n".join(key + (f"@{until}" if until else "") for key, until in roots) + "\n"


def load_public_key(hex_value: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(bytes.fromhex(hex_value))


@dataclass
class EpochKey:
    """One audit epoch's signing key: in memory only, dropped by close()."""
    public_hex: str
    _private: Ed25519PrivateKey | None = field(repr=False)

    def sign(self, message: bytes) -> str:
        if self._private is None:
            raise KeyUnavailable("this audit epoch is closed; its signing key is gone")
        return self._private.sign(message).hex()

    def close(self) -> None:
        self._private = None

    @property
    def closed(self) -> bool:
        return self._private is None


class KeyProvider(Protocol):
    """What the app needs from a key provider (plan P2.1). LocalKeyProvider derives everything in
    this process; a KMS or HSM provider wraps data keys and signs remotely behind the same calls."""

    kek_id: str
    pepper_id: str
    backup_key: bytes

    @property
    def pepper_ids(self) -> list[str]: ...
    def wrap(self, data_key: bytes, aad: bytes) -> tuple[str, bytes]: ...
    def unwrap(self, kek_id: str, wrapped: bytes, aad: bytes) -> bytes: ...
    def keyed_hash(self, purpose: str, value: str, *, day: date | None = None, pepper_id: str | None = None) -> str: ...
    def root_public_hex(self) -> str: ...
    def root_sign(self, message: bytes) -> str: ...
    def new_epoch_key(self) -> EpochKey: ...


class LocalKeyProvider:
    """Keys derived in this process from the master secret (development and small deployments)."""

    def __init__(self, master: bytes, previous: bytes | None = None):
        self._keks = {}
        for secret in (master, previous):
            if secret:
                kek = _derive(secret, "claimguard/kek/v1")
                self._keks[self._kek_id(kek)] = kek
        current_kek = _derive(master, "claimguard/kek/v1")
        self.kek_id = self._kek_id(current_kek)
        self._pepper = _derive(master, "claimguard/pepper/v1")
        self.pepper_id = "p" + hashlib.sha256(self._pepper).hexdigest()[:8]
        # During a rotation (CLAIMGUARD_MASTER_KEY_PREVIOUS set) hashes made under the old pepper still
        # match (review G3); new hashes always use the current one.
        self._previous_peppers = {}
        if previous:
            old = _derive(previous, "claimguard/pepper/v1")
            self._previous_peppers["p" + hashlib.sha256(old).hexdigest()[:8]] = old
        self._root = Ed25519PrivateKey.from_private_bytes(_derive(master, "claimguard/audit-root/v1"))
        # The root of the key being rotated away from: only its holder may add a new root to the pin.
        self.previous_root_hex = public_key_hex(Ed25519PrivateKey.from_private_bytes(
            _derive(previous, "claimguard/audit-root/v1")).public_key()) if previous else None
        self.backup_key = _derive(master, "claimguard/backup/v1")

    @staticmethod
    def _kek_id(kek: bytes) -> str:
        return "k" + hashlib.sha256(b"kek-id:" + kek).hexdigest()[:8]

    # ---------------------------------------------------------------- data keys

    def wrap(self, data_key: bytes, aad: bytes) -> tuple[str, bytes]:
        """(kek id, nonce + ciphertext): the data key under the current KEK, bound to aad and the KEK id."""
        nonce = os.urandom(12)
        sealed = AESGCM(self._keks[self.kek_id]).encrypt(nonce, data_key, aad + b"|" + self.kek_id.encode())
        return self.kek_id, nonce + sealed

    def unwrap(self, kek_id: str, wrapped: bytes, aad: bytes) -> bytes:
        kek = self._keks.get(kek_id)
        if kek is None:
            raise KeyUnavailable(f"data key wrapped by unknown KEK {kek_id}; set {PREVIOUS_MASTER_KEY_ENV} to the key it came from")
        return AESGCM(kek).decrypt(wrapped[:12], wrapped[12:], aad + b"|" + kek_id.encode())

    # ---------------------------------------------------------------- keyed hashes

    def keyed_hash(self, purpose: str, value: str, *, day: date | None = None, pepper_id: str | None = None) -> str:
        """HMAC-SHA256 of value under the pepper, separate per purpose. With a day, the key is that
        day's (review G7): a leaked day key exposes one day of client addresses, not all of them.
        pepper_id picks an older pepper still known during a rotation."""
        pepper = self._pepper if pepper_id in (None, self.pepper_id) else self._previous_peppers.get(pepper_id)
        if pepper is None:
            raise KeyUnavailable(f"pepper {pepper_id} is not known; set {PREVIOUS_MASTER_KEY_ENV} during a rotation")
        key = _derive(pepper, f"claimguard/hash/{purpose}" + (f"/{day.isoformat()}" if day else ""))
        return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()

    @property
    def pepper_ids(self) -> list[str]:
        """The current pepper first, then any still accepted during a rotation."""
        return [self.pepper_id, *self._previous_peppers]

    # ---------------------------------------------------------------- audit signing

    def root_public_hex(self) -> str:
        return public_key_hex(self._root.public_key())

    def root_sign(self, message: bytes) -> str:
        return self._root.sign(message).hex()

    @staticmethod
    def new_epoch_key() -> EpochKey:
        private = Ed25519PrivateKey.generate()
        return EpochKey(public_key_hex(private.public_key()), private)


def _from_key_file() -> tuple[str, str]:
    """(master, previous) from the encrypted key file, or ("", "") when none is configured."""
    path = os.getenv(MASTER_KEY_FILE_ENV, "").strip()
    if not path:
        return "", ""
    import json

    from .backup import open_backup  # here: backup imports this module

    passphrase = os.getenv(PASSPHRASE_ENV, "")
    if not passphrase and os.getenv(PASSPHRASE_FILE_ENV, "").strip():
        passphrase = Path(os.environ[PASSPHRASE_FILE_ENV].strip()).read_text(encoding="utf-8").strip()
    if not passphrase:
        raise KeyUnavailable(f"{MASTER_KEY_FILE_ENV} is set: give {PASSPHRASE_ENV} or {PASSPHRASE_FILE_ENV} too")
    try:
        secret = open_backup(json.loads(Path(path).read_text(encoding="utf-8")), passphrase.encode("utf-8"))
    except (OSError, ValueError) as error:
        raise KeyUnavailable(f"cannot read {MASTER_KEY_FILE_ENV}: {type(error).__name__}") from error
    except SystemExit as error:  # wrong passphrase or a changed file
        raise KeyUnavailable(str(error)) from None
    return secret["master"], secret.get("previous") or ""


def provider_from_environment() -> LocalKeyProvider | None:
    """The provider for CLAIMGUARD_MASTER_KEY (or the encrypted CLAIMGUARD_MASTER_KEY_FILE), or None
    when neither is set. A weak key, or a root public key pin that does not match, refuses to start."""
    if os.getenv(MASTER_KEY_ENV, "").strip() and os.getenv(MASTER_KEY_FILE_ENV, "").strip():
        raise KeyUnavailable(f"set {MASTER_KEY_ENV} or {MASTER_KEY_FILE_ENV}, not both")
    file_master, file_previous = _from_key_file()
    try:
        master = checkpoint_key(file_master or os.getenv(MASTER_KEY_ENV, ""), MASTER_KEY_ENV)
        previous = checkpoint_key(file_previous or os.getenv(PREVIOUS_MASTER_KEY_ENV, ""), PREVIOUS_MASTER_KEY_ENV)
    except CheckpointError as error:
        raise KeyUnavailable(str(error)) from error
    if master is None:
        return None
    provider = LocalKeyProvider(master, previous)
    pinned = parse_roots(os.getenv(ROOT_PUBLIC_KEY_ENV, ""))
    if pinned and pinned[0][0] != provider.root_public_hex():
        raise KeyUnavailable(f"{MASTER_KEY_ENV} does not match the pinned {ROOT_PUBLIC_KEY_ENV}: wrong master key?")
    return provider
