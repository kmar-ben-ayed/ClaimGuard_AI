"""Keyed hashes for values the audit log and the database identify but must not reveal (plan P2.4).

An unsalted SHA-256 of an email, a short reason or an IPv4 address can be reversed by trying
every likely value. With a master key these are HMAC-SHA256 under the pepper (keys.provider),
written as "<pepper id>:<hex>" so a later pepper rotation can tell old hashes from new ones.
Client addresses use that day's key (review G7). This protects against a copy of the database;
whoever holds the master key can still test guesses.

Without a master key (development), text keeps the plain SHA-256 it always had, and a client
address is hashed under a random key of this process, never stored raw or as a plain digest.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timezone

_PROCESS_KEY = secrets.token_bytes(32)


def keyed_hash(purpose: str, value: str) -> str:
    """For text that may be guessable: emails, reasons, notes, findings."""
    from .vault import current  # here, not at import: audit imports this module while keys loads

    provider = current()
    if provider is None:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"{provider.pepper_id}:{provider.keyed_hash(purpose, value)}"


def client_hash(address: str) -> str:
    """For a client network address: never reversible from a database copy, and unlinkable across days."""
    from .vault import current

    provider = current()
    today = datetime.now(timezone.utc).date()
    if provider is None:
        return hmac.new(_PROCESS_KEY, f"{today}:{address}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{provider.pepper_id}:{provider.keyed_hash('client', address, day=today)}"


def keyed_hash_matches(purpose: str, value: str, stored: str) -> bool:
    """Whether a stored keyed hash is of this value, under the current pepper or, during a rotation,
    an earlier one (review G3). For checking a reason or an email against the audit log, whose hashes
    can never be rewritten."""
    from .vault import current

    provider = current()
    if provider is None or ":" not in stored:
        return hmac.compare_digest(hashlib.sha256(value.encode("utf-8")).hexdigest(), stored)
    pepper_id, digest = stored.split(":", 1)
    if pepper_id not in provider.pepper_ids:
        return False
    return hmac.compare_digest(provider.keyed_hash(purpose, value, pepper_id=pepper_id), digest)


def client_hash_candidates(address: str) -> list[str]:
    """Today's hash of this address under every pepper still accepted, the current one first."""
    from .vault import current

    provider = current()
    if provider is None:
        return [client_hash(address)]
    today = datetime.now(timezone.utc).date()
    return [f"{pid}:{provider.keyed_hash('client', address, day=today, pepper_id=pid)}" for pid in provider.pepper_ids]
