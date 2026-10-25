"""Forward-secure epoch stamps over the audit chain, verifiable with public keys only (plan P2.2).

How it works (tables in db/migrations/0003_audit_epochs.sql):

* An epoch key is a random Ed25519 key that lives only in this process's memory. Opening an
  epoch records its public key, certified by the audit root key (keys.provider) and, when the
  previous epoch closed in this same process, by the previous epoch's key as well (review G1).
* Stamps sign {stamp id, epoch, kind, event count, head hash, time, previous stamp hash}: when an
  epoch opens, every STAMP_EVERY events, and when it closes. Each stamp names the hash of the one
  before, so a missing or reordered stamp shows.
* An epoch closes after CLAIMGUARD_AUDIT_EPOCH_MINUTES (60 by default) or at shutdown: its last
  stamp is signed and its private key is dropped. A restart never reloads an old key; it opens a
  new epoch, and the one before shows as "ended without a closing stamp" (review G2).

What it gives: someone who can write to the database but holds no key cannot rewrite, cut or
reorder history up to the last stamp without verify_stamps() saying so. Someone who takes over
the server can forge only the open epoch: earlier epochs' keys are gone. The root key certifies
new epochs, so whoever holds it could certify a forged past epoch; publishing each day's digest
(digest(), review G1 option C) somewhere the server cannot edit closes that gap. The newest
events after the last stamp are protected by the HMAC checkpoint only (documented limit).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

from cryptography.exceptions import InvalidSignature

from keys.provider import EpochKey, KeyProvider, load_public_key

from .chain import GENESIS_HASH

log = logging.getLogger(__name__)

EPOCH_MINUTES_ENV = "CLAIMGUARD_AUDIT_EPOCH_MINUTES"
# How far the app's clock (the signed stamped_at) may drift from the database's (created_at).
MAX_SKEW_ENV = "CLAIMGUARD_AUDIT_MAX_SKEW_SECONDS"
STAMP_EVERY = 100
ZERO = "0" * 64


def _canonical(body: dict[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _certifies(root, signature: str, body: bytes) -> bool:
    try:
        root.verify(bytes.fromhex(signature), body)
        return True
    except (InvalidSignature, ValueError):
        return False


def certificate_body(epoch_id: int, public_key: str, opened_at: str, opened_after_event: int) -> bytes:
    return _canonical({"v": 1, "type": "claimguard-audit-epoch", "epoch_id": epoch_id, "public_key": public_key,
                       "opened_at": opened_at, "opened_after_event": opened_after_event})


def stamp_body(stamp: dict[str, Any]) -> bytes:
    return _canonical({"v": 1, "type": "claimguard-audit-stamp", **{key: stamp[key] for key in (
        "stamp_id", "epoch_id", "kind", "event_count", "head_hash", "stamped_at", "previous_stamp_hash")}})


def stamp_hash(stamp: dict[str, Any]) -> str:
    return hashlib.sha256(stamp_body(stamp) + bytes.fromhex(stamp["signature"])).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class EpochSigner:
    """Signs stamps for one API process. Every method runs inside the audit store's lock."""

    def __init__(self, store, provider: KeyProvider, *, epoch_minutes: float | None = None):
        self.store = store
        self.provider = provider
        configured = os.getenv(EPOCH_MINUTES_ENV, "").strip()
        self.epoch_seconds = 60 * (epoch_minutes if epoch_minutes is not None else float(configured or 60))
        self.key: EpochKey | None = None
        self.epoch_id: int | None = None
        self._opened = 0.0
        self._last_count = -1
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- reading the store

    def _head(self, cursor) -> tuple[int, str]:
        row = cursor.execute("SELECT idx, entry_hash FROM audit.events ORDER BY idx DESC LIMIT 1").fetchone()
        return (row[0] + 1, row[1]) if row else (0, GENESIS_HASH)

    def _last_stamp(self, cursor) -> dict[str, Any] | None:
        row = cursor.execute(
            "SELECT stamp_id, epoch_id, kind, event_count, head_hash, stamped_at, previous_stamp_hash, signature "
            "FROM audit.stamps ORDER BY stamp_id DESC LIMIT 1").fetchone()
        return _stamp_row(row) if row else None

    # ---------------------------------------------------------------- writing

    def _stamp(self, cursor, kind: str) -> dict[str, Any]:
        count, head = self._head(cursor)
        last = self._last_stamp(cursor)
        database_now = cursor.execute("SELECT now()").fetchone()[0]
        skew = abs((datetime.now(timezone.utc) - database_now).total_seconds())
        if skew > max_skew_seconds():
            log.error("The app's clock is %.0f s away from the database's: audit stamps will fail verification", skew)
        stamp = {"stamp_id": (last["stamp_id"] + 1) if last else 1, "epoch_id": self.epoch_id, "kind": kind,
                 "event_count": count, "head_hash": head, "stamped_at": _now(),
                 "previous_stamp_hash": stamp_hash(last) if last else ZERO}
        stamp["signature"] = self.key.sign(stamp_body(stamp))
        cursor.execute(
            "INSERT INTO audit.stamps (stamp_id, epoch_id, kind, event_count, head_hash, stamped_at, "
            "previous_stamp_hash, signature) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            tuple(stamp[key] for key in ("stamp_id", "epoch_id", "kind", "event_count", "head_hash",
                                         "stamped_at", "previous_stamp_hash", "signature")))
        self._last_count = count
        return stamp

    def _open(self, cursor, previous: EpochKey | None) -> None:
        key = self.provider.new_epoch_key()
        row = cursor.execute("SELECT COALESCE(MAX(epoch_id), 0) FROM audit.epoch_keys").fetchone()
        epoch_id = row[0] + 1
        count, _ = self._head(cursor)
        opened_at = _now()
        body = certificate_body(epoch_id, key.public_hex, opened_at, count)
        cursor.execute(
            "INSERT INTO audit.epoch_keys (epoch_id, public_key, opened_at, opened_after_event, root_signature, "
            "previous_signature) VALUES (%s, %s, %s, %s, %s, %s)",
            (epoch_id, key.public_hex, opened_at, count, self.provider.root_sign(body),
             previous.sign(body) if previous is not None and not previous.closed else None))
        self.key, self.epoch_id, self._opened = key, epoch_id, time.monotonic()
        self._stamp(cursor, "open")

    def after_append(self) -> None:
        """Called by AuditLogger after each append, with the store locked."""
        def work(cursor):
            with self._lock:
                if self.key is None:
                    self._open(cursor, None)
                    return
                if time.monotonic() - self._opened >= self.epoch_seconds:
                    self._rotate(cursor)
                    return
                count, _ = self._head(cursor)
                if count - self._last_count >= STAMP_EVERY:
                    self._stamp(cursor, "checkpoint")
        self.store.run(work)

    def _rotate(self, cursor) -> None:
        old = self.key
        self._stamp(cursor, "close")
        self._open(cursor, old)  # the old key certifies the new one, then is dropped
        old.close()

    def open(self) -> None:
        with self.store.locked():
            self.store.run(lambda cursor: self._open(cursor, None) if self.key is None else None)
        self._start_rotation()

    def unclean_epochs(self) -> list[dict[str, Any]]:
        """Earlier epochs that ended without a closing stamp (a crash, a kill) and are not yet recorded
        as such in the audit log (review G2). Their last stamp is the last point they vouch for."""
        def read(cursor):
            return cursor.execute(
                "SELECT e.epoch_id, MAX(s.stamp_id), MAX(s.event_count) FROM audit.epoch_keys e "
                "LEFT JOIN audit.stamps s ON s.epoch_id = e.epoch_id "
                "WHERE e.epoch_id <> %s "
                "AND NOT EXISTS (SELECT 1 FROM audit.stamps c WHERE c.epoch_id = e.epoch_id AND c.kind = 'close') "
                "AND NOT EXISTS (SELECT 1 FROM audit.events v WHERE v.event_type = 'audit_epoch_closed_uncleanly' "
                "                AND v.payload ->> 'epoch_id' = e.epoch_id::text) "
                "GROUP BY e.epoch_id ORDER BY e.epoch_id", (self.epoch_id or 0,)).fetchall()
        return [{"epoch_id": epoch_id, "last_stamp_id": last_stamp, "last_stamped_events": last_count}
                for epoch_id, last_stamp, last_count in self.store.run(read)]

    def rotate_if_due(self) -> None:
        """An idle app still ends its epoch on time, so no signing key outlives its epoch."""
        if self.key is None or self.key.closed or time.monotonic() - self._opened < self.epoch_seconds:
            return
        with self.store.locked():
            def work(cursor):
                with self._lock:
                    if time.monotonic() - self._opened >= self.epoch_seconds:
                        self._rotate(cursor)
            self.store.run(work)

    def _start_rotation(self) -> None:
        if getattr(self, "_thread", None) is not None:
            return
        self._stop = threading.Event()

        def loop() -> None:
            while not self._stop.wait(max(1.0, min(60.0, self.epoch_seconds))):
                try:
                    self.rotate_if_due()
                except Exception:  # PostgreSQL away: the next append or tick rotates instead
                    pass

        self._thread = threading.Thread(target=loop, name="audit-epoch-rotation", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """At shutdown: sign the closing stamp and drop the key."""
        if getattr(self, "_thread", None) is not None:
            self._stop.set()
            self._thread.join(timeout=5)
            self._thread = None
        if self.key is None or self.key.closed:
            return
        with self.store.locked():
            def work(cursor):
                with self._lock:
                    self._stamp(cursor, "close")
                    self.key.close()
            self.store.run(work)


def max_skew_seconds() -> float:
    return float(os.getenv(MAX_SKEW_ENV, "") or 120)


def _stamp_row(row) -> dict[str, Any]:
    keys = ("stamp_id", "epoch_id", "kind", "event_count", "head_hash", "stamped_at", "previous_stamp_hash", "signature")
    return dict(zip(keys, row))


def verify_stamps(store, roots: str | list[tuple[str, str | None]] | None, *,
                  published: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Check every epoch certificate and stamp with public keys only.

    roots is the pinned audit root (CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY), or the pin's list after a
    key rotation (keys.provider.parse_roots): a retired root vouches only for epochs opened before
    it was retired. published, when given, is a digest exported earlier (digest()): every stamp it
    lists must still be here, unchanged."""
    def read(cursor):
        epochs = cursor.execute(
            "SELECT epoch_id, public_key, opened_at, opened_after_event, root_signature, previous_signature "
            "FROM audit.epoch_keys ORDER BY epoch_id").fetchall()
        rows = cursor.execute(
            "SELECT stamp_id, epoch_id, kind, event_count, head_hash, stamped_at, previous_stamp_hash, signature, "
            "created_at FROM audit.stamps ORDER BY stamp_id").fetchall()
        stamps = [_stamp_row(row[:8]) for row in rows]
        for stamp, row in zip(stamps, rows):
            stamp["_database_time"] = row[8]  # the database's clock when the row arrived; not signed
        counts = sorted({stamp["event_count"] for stamp in stamps if stamp["event_count"] > 0})
        heads = dict(cursor.execute("SELECT idx + 1, entry_hash FROM audit.events WHERE idx + 1 = ANY(%s)",
                                    (counts,)).fetchall()) if counts else {}
        total = cursor.execute("SELECT COUNT(*) FROM audit.events").fetchone()[0]
        return epochs, stamps, heads, total

    with store.locked():  # one consistent view, never half of a rotation
        epochs, stamps, heads, total = store.run(read)
    problems: list[str] = []
    keys: dict[int, Any] = {}
    if isinstance(roots, str):
        roots = [(roots, None)]
    pinned = [(load_public_key(key), datetime.fromisoformat(until) if until else None) for key, until in roots or []]
    if not pinned and epochs:
        problems.append("no audit root public key to check epoch certificates with")
    previous_key = None
    for epoch_id, public_key, opened_at, opened_after, root_signature, previous_signature in epochs:
        body = certificate_body(epoch_id, public_key, opened_at, opened_after)
        if pinned and not any(_certifies(root, root_signature, body) for root, until in pinned
                              if until is None or datetime.fromisoformat(opened_at) < until):
            problems.append(f"epoch {epoch_id}: its key is not certified by the audit root")
        if previous_signature and previous_key is not None:
            try:
                previous_key.verify(bytes.fromhex(previous_signature), body)
            except (InvalidSignature, ValueError):
                problems.append(f"epoch {epoch_id}: the previous epoch's certificate does not verify")
        keys[epoch_id] = previous_key = load_public_key(public_key)

    expected_previous, closed, last_time = ZERO, set(), ""
    for position, stamp in enumerate(stamps, 1):
        label = f"stamp {stamp['stamp_id']}"
        if stamp["stamp_id"] != position:
            problems.append(f"{label}: stamps are missing before it (expected stamp {position})")
        if stamp["previous_stamp_hash"] != expected_previous:
            problems.append(f"{label}: does not link to the stamp before it")
        key = keys.get(stamp["epoch_id"])
        try:
            if key is None:
                raise InvalidSignature
            key.verify(bytes.fromhex(stamp["signature"]), stamp_body(stamp))
        except (InvalidSignature, ValueError):
            problems.append(f"{label}: signature does not verify with epoch {stamp['epoch_id']}'s public key")
        if stamp["epoch_id"] in closed:
            problems.append(f"{label}: signed after epoch {stamp['epoch_id']} closed")
        if stamp["kind"] == "close":
            closed.add(stamp["epoch_id"])
        if stamp["event_count"] > total:
            problems.append(f"{label}: covers {stamp['event_count']} events but the log holds {total} (events were cut)")
        elif stamp["event_count"] and heads.get(stamp["event_count"]) != stamp["head_hash"]:
            problems.append(f"{label}: event {stamp['event_count'] - 1} is not the one that was stamped")
        if stamp["stamped_at"] < last_time:
            problems.append(f"{label}: stamped earlier than the stamp before it")
        database_time = stamp.get("_database_time")
        if database_time is not None:
            skew = abs((datetime.fromisoformat(stamp["stamped_at"]) - database_time).total_seconds())
            if skew > max_skew_seconds():
                problems.append(f"{label}: signed at {stamp['stamped_at']} but stored at {database_time.isoformat()} "
                                f"({skew:.0f} s apart: a wrong clock, or a stamp written later than it claims)")
        last_time = stamp["stamped_at"]
        expected_previous = stamp_hash(stamp)

    if published:
        by_id = {stamp["stamp_id"]: stamp for stamp in stamps}
        for line in published:
            here = by_id.get(line["stamp_id"])
            if here is None or stamp_hash(here) != line["stamp_hash"]:
                problems.append(f"published stamp {line['stamp_id']} is missing or different here")

    open_epochs = [epoch[0] for epoch in epochs if epoch[0] not in closed]
    return {
        "valid": not problems,
        "problems": problems,
        "epochs": len(epochs),
        "stamps": len(stamps),
        "stamped_events": stamps[-1]["event_count"] if stamps else 0,
        "unstamped_events": total - (stamps[-1]["event_count"] if stamps else 0),
        # The newest one is normally the running process's; older ones ended without a closing stamp (a crash).
        "epochs_without_closing_stamp": open_epochs,
        "root_public_key": roots[0][0] if roots else None,
        "retired_roots": [key for key, until in (roots or [])[1:]],
    }


def digest(store, day: str) -> list[dict[str, Any]]:
    """The stamps signed on one UTC day (YYYY-MM-DD), to publish where the server cannot edit them."""
    rows = store.run(lambda cursor: cursor.execute(
        "SELECT s.stamp_id, s.epoch_id, s.kind, s.event_count, s.head_hash, s.stamped_at, s.previous_stamp_hash, "
        "s.signature, e.public_key FROM audit.stamps s JOIN audit.epoch_keys e USING (epoch_id) "
        "WHERE s.stamped_at LIKE %s ORDER BY s.stamp_id", (day + "%",)).fetchall())
    lines = []
    for row in rows:
        stamp = _stamp_row(row[:8])
        lines.append({"stamp_id": stamp["stamp_id"], "epoch_id": stamp["epoch_id"], "event_count": stamp["event_count"],
                      "head_hash": stamp["head_hash"], "stamp_hash": stamp_hash(stamp),
                      "epoch_key_fingerprint": hashlib.sha256(bytes.fromhex(row[8])).hexdigest()[:16]})
    return lines


def main(argv: list[str] | None = None) -> None:
    import argparse
    import sys

    from audit.pg_store import PostgresAuditStore
    from keys.provider import ROOT_PUBLIC_KEY_ENV, parse_roots, provider_from_environment

    parser = argparse.ArgumentParser(prog="python -m audit.epochs", description="Audit epoch stamps.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("digest", help="print one day's stamps as JSON lines, to publish").add_argument("--day", required=True)
    check = sub.add_parser("verify", help="check every stamp with public keys only")
    check.add_argument("--published", nargs="*", default=[], help="digest files published earlier")
    sub.add_parser("root", help="print the audit root public key, to pin in CLAIMGUARD_AUDIT_ROOT_PUBLIC_KEY")
    args = parser.parse_args(argv)
    if args.command == "root":
        provider = provider_from_environment()
        if provider is None:
            raise SystemExit("Set CLAIMGUARD_MASTER_KEY first.")
        print(provider.root_public_hex())
        return
    store = PostgresAuditStore(os.getenv("DATABASE_URL"))
    if args.command == "digest":
        for line in digest(store, args.day):
            print(json.dumps(line, sort_keys=True))
        return
    published = [json.loads(line) for path in args.published for line in open(path, encoding="utf-8") if line.strip()]
    report = verify_stamps(store, parse_roots(os.getenv(ROOT_PUBLIC_KEY_ENV, "")) or None, published=published)
    print(json.dumps(report, indent=2))
    sys.exit(0 if report["valid"] else 1)


if __name__ == "__main__":
    main()
