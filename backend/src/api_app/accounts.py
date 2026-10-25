"""Admin-managed user accounts: email and password sign-in with server-side sessions.

Passwords are stored only as salted scrypt hashes. A session is an opaque random
token handed to the browser once; the server keeps only its SHA-256, so a copy of
the database cannot be replayed as a login. Accounts are created by an administrator,
by accepting an administrator's email invitation, or by src/create_user.py for the
first one; nobody can sign themselves up.

Accounts live in PostgreSQL. They are never cached on disk: while PostgreSQL is down
nobody can sign in, and a session checked in the last few minutes is remembered in
memory only, so its holder can keep reading (see recent_session_user).
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from functools import wraps

from db.connection import acting_as, current_identity
from db.sql import Sql
from keys import seal, unseal
from keys.hashing import client_hash, client_hash_candidates, keyed_hash

from api_app import totp


# Row-level security (migrations 0004 and 0007): sign-in acts as "signin" (actor: the typed
# email) and a session check as "session" (actor: the token's hash); each sees one account only.
NARROW_ROLES = ("signin", "session")


def _as_system(method):
    """Account bookkeeping that is not tied to one caller (sessions lists, two-step setup) acts as the
    internal "system" identity; inside sign-in it keeps sign-in's narrower one."""
    @wraps(method)
    def wrapped(*args, **kwargs):
        if current_identity()[0] in NARROW_ROLES:
            return method(*args, **kwargs)
        with acting_as("system", current_identity()[1] or "authentication"):
            return method(*args, **kwargs)
    return wrapped


def _as_session(method):
    """A session check sees that one session and its account (the "session" identity)."""
    @wraps(method)
    def wrapped(self, token, *args, **kwargs):
        with acting_as("session", _token_hash(token)):
            return method(self, token, *args, **kwargs)
    return wrapped

ROLES = ("auditor", "reviewer", "administrator")
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256
SESSION_LIFETIME = timedelta(hours=8)
# A session nobody has used for this long ends, however long it had left (review E3).
SESSION_IDLE = timedelta(minutes=int(os.getenv("CLAIMGUARD_SESSION_IDLE_MINUTES", "") or 30))
SESSION_TOUCH = timedelta(minutes=1)  # how often "last used" is written, not on every request
# Wrong passwords from one client address lock the account for that address only, so
# guessing at someone's email cannot lock them out. Far more failures across all
# addresses lock the account everywhere: a backstop against a distributed attack.
MAX_FAILED_LOGINS = 5
ACCOUNT_LOCK_THRESHOLD = 50
LOCKOUT = timedelta(minutes=15)
# How long a session that PostgreSQL confirmed stays usable, read-only, during an outage.
SESSION_GRACE = timedelta(minutes=5)
MAX_GRACE_SESSIONS = 10_000
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# scrypt parameters: N = 2**17 costs about 128 MB and a few hundred milliseconds per hash
# (security plan P2.5). Older, cheaper hashes are upgraded at the next successful sign-in.
# CLAIMGUARD_SCRYPT_N may lower it for the test suite only.
def scrypt_cost_from_environment() -> int:
    return int(os.getenv("CLAIMGUARD_SCRYPT_N", "") or 2**17)


_SCRYPT_N = scrypt_cost_from_environment()
_SCRYPT_R, _SCRYPT_P, _SCRYPT_LENGTH = 8, 1, 32


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, length: int) -> bytes:
    # hashlib refuses more than 32 MB by default: allow what these parameters need, with room.
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=length,
                          maxmem=2 * 128 * n * r * p + 16 * 1024 * 1024)


class UnknownAccountFailures:
    """Failed sign-ins for email addresses with no account, written to the audit log at most
    twice per window: the first attempt as it happens, then one count of the rest when the
    window ends. Anyone can make these, so one event each would let anyone grow the log."""

    def __init__(self, window: timedelta = timedelta(minutes=5)):
        self.window = window.total_seconds()
        self._lock = threading.Lock()
        self._started: float | None = None
        self._count = 0
        self._emails: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, write) -> None:
        """Write each ended window's summary (write(summary)) even if no attempt follows it."""
        def loop() -> None:
            while not self._stop.wait(self.window):
                summary = self.take_due()
                if summary:
                    try:
                        write(summary)
                    except Exception:  # the audit log is down: the count is lost, not the app
                        pass

        self._thread = threading.Thread(target=loop, name="failed-sign-in-summary", daemon=True)
        self._thread.start()

    def stop(self) -> dict[str, Any] | None:
        """Stop the loop; the open window's summary, for the caller to write."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        return self.take_due(force=True)

    def record(self, email_digest: str) -> tuple[bool, dict[str, Any] | None]:
        """(write this attempt now?, a finished window's summary to write first, if any)."""
        with self._lock:
            summary = self._take_if_due(time.monotonic())
            if self._started is None:
                self._started = time.monotonic()
                return True, summary
            self._count += 1
            if len(self._emails) < 10_000:
                self._emails.add(email_digest)
            return False, summary

    def take_due(self, *, force: bool = False) -> dict[str, Any] | None:
        """The summary of a window that has ended (or the open one, when forced), else None."""
        with self._lock:
            return self._take_if_due(float("inf") if force else time.monotonic())

    def _take_if_due(self, now: float) -> dict[str, Any] | None:
        if self._started is None or now - self._started < self.window:
            return None
        summary = None
        if self._count:
            summary = {"reason": "unknown_email", "attempts": self._count,
                       "distinct_emails": len(self._emails), "window_seconds": int(self.window)}
        self._started, self._count, self._emails = None, 0, set()
        return summary


class LoginThrottle:
    """Failed sign-ins per client address, in a sliding window.

    The per-account lockout stops guessing one account's password; this stops one address
    trying a password across many accounts. Only failures count, so a successful sign-in
    from the same address does not reset it. Kept in memory: a restart clears it.
    """

    def __init__(self, limit: int = 20, window: timedelta = timedelta(minutes=10)):
        self.limit = limit
        self.window = window.total_seconds()
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> deque[float]:
        failures = self._failures.setdefault(key, deque())
        while failures and now - failures[0] > self.window:
            failures.popleft()
        return failures

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key, time.monotonic())) >= self.limit

    def record_failure(self, key: str) -> bool:
        """Count a failure. True when this one reaches the limit, so the block is audited once."""
        with self._lock:
            now = time.monotonic()
            failures = self._recent(key, now)
            failures.append(now)
            if len(self._failures) > 10_000:  # forget addresses with nothing recent
                for stale in [k for k, v in self._failures.items() if not v or now - v[-1] > self.window]:
                    del self._failures[stale]
            return len(failures) == self.limit


class AccountError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_LENGTH)
    encode = lambda raw: base64.b64encode(raw).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${encode(salt)}${encode(digest)}"


def needs_rehash(stored: str) -> bool:
    """True for a hash made with cheaper parameters than today's."""
    try:
        scheme, n, r, p, _salt, _digest = stored.split("$")
        return scheme != "scrypt" or (int(n), int(r), int(p)) < (_SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    except ValueError:
        return True


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        expected_bytes = base64.b64decode(expected)
        digest = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p), len(expected_bytes))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected_bytes)


# Verified against when the email is unknown or the account locked, so those cost the
# same time as a wrong password.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def normalize_email(email: str) -> str:
    return email.strip().lower()


def email_hash(email: str) -> str:
    """Identifies a failed sign-in attempt in the audit log without storing the typed address."""
    return keyed_hash("email", normalize_email(email))


def check_password_rules(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH or len(password) > MAX_PASSWORD_LENGTH:
        raise AccountError(422, "weak_password",
                           f"Passwords must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _client_hash(client: str) -> str:
    return client_hash(client)  # keyed and per day (keys.hashing): never the raw address


def _later_than(value: str | None, moment: datetime) -> bool:
    return bool(value) and datetime.fromisoformat(value) > moment


USERS_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
    role TEXT NOT NULL, password_hash TEXT NOT NULL, active BOOLEAN NOT NULL DEFAULT TRUE,
    failed_logins INTEGER NOT NULL DEFAULT 0, locked_until TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    totp_secret TEXT, totp_pending TEXT, totp_last_step INTEGER, recovery_codes TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT '', last_seen_at TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS login_failures (
    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE, client_hash TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0, locked_until TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, client_hash));
"""


class UserStore:
    """Users and sessions in PostgreSQL (or a SQLite file, for tools and tests).
    Public dictionaries never carry the password hash."""

    def __init__(self, target: Path | str):
        self.sql = Sql(target)
        self.sql.create_sqlite_tables(USERS_SQLITE_SCHEMA)
        # token hash -> (when PostgreSQL last confirmed it, the user); memory only.
        self._grace: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._grace_lock = threading.Lock()
        # Called with (user_id=..., token_hash=...) after sessions end, so open sockets for them
        # close at once (api_app.realtime); never allowed to fail the change that ended them.
        self.on_sessions_ended: Callable[..., None] | None = None

    @staticmethod
    def _public(row) -> dict[str, Any]:
        return {
            "user_id": row["user_id"],
            "email": row["email"],
            "display_name": row["display_name"],
            "role": row["role"],
            "active": bool(row["active"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "two_step_enabled": bool("totp_secret" in row.keys() and row["totp_secret"]),
        }

    @staticmethod
    def _row(db, user_id: str):
        row = db.one("SELECT * FROM users WHERE user_id = ?", (user_id,))
        if row is None:
            raise AccountError(404, "user_not_found", "User not found")
        return row

    @staticmethod
    def _other_active_admins(db, user_id: str) -> int:
        return db.one(
            "SELECT COUNT(*) FROM users WHERE role = 'administrator' AND active = TRUE AND user_id <> ?",
            (user_id,),
        )[0]

    # ------------------------------------------------------------- session grace (memory only)

    def _remember_session(self, token_hash: str, user: dict[str, Any]) -> None:
        with self._grace_lock:
            self._grace[token_hash] = (time.monotonic(), user)
            self._grace.move_to_end(token_hash)
            while len(self._grace) > MAX_GRACE_SESSIONS:
                self._grace.popitem(last=False)

    def _forget_sessions(self, *, token_hash: str | None = None, user_id: str | None = None, ended: bool = True) -> None:
        with self._grace_lock:
            if token_hash is not None:
                self._grace.pop(token_hash, None)
            if user_id is not None:
                for key in [key for key, (_, user) in self._grace.items() if user["user_id"] == user_id]:
                    del self._grace[key]
        if ended and self.on_sessions_ended is not None:
            try:
                self.on_sessions_ended(user_id=user_id, token_hash=token_hash)
            except Exception:  # the session already ended; sockets also re-check it on their heartbeat
                logging.getLogger(__name__).warning("Could not announce an ended session to open sockets")

    def recent_session_user(self, token: str) -> dict[str, Any] | None:
        """The user PostgreSQL confirmed for this session within SESSION_GRACE, else None.
        Only for read-only access while PostgreSQL is unreachable."""
        with self._grace_lock:
            remembered = self._grace.get(_token_hash(token))
        if remembered is None or time.monotonic() - remembered[0] > SESSION_GRACE.total_seconds():
            return None
        return remembered[1]

    # ------------------------------------------------------------- accounts

    def list_users(self) -> list[dict[str, Any]]:
        return [self._public(row) for row in self.sql.query("SELECT * FROM users ORDER BY email")]

    def get(self, user_id: str) -> dict[str, Any]:
        with self.sql.transaction() as db:
            return self._public(self._row(db, user_id))

    def find_by_email(self, email: str) -> dict[str, Any]:
        row = self.sql.query_one("SELECT * FROM users WHERE email = ?", (normalize_email(email),))
        if row is None:
            raise AccountError(404, "user_not_found", "No account has this email.")
        return self._public(row)

    def create_user(self, email: str, display_name: str, role: str, password: str, *, db=None) -> dict[str, Any]:
        """Create an account. Pass db to create it inside the caller's transaction."""
        email = normalize_email(email)
        if not EMAIL_PATTERN.match(email):
            raise AccountError(422, "invalid_email", "Enter a valid email address.")
        if role not in ROLES:
            raise AccountError(422, "invalid_role", f"Role must be one of: {', '.join(ROLES)}.")
        if not display_name.strip():
            raise AccountError(422, "invalid_display_name", "Enter a display name.")
        check_password_rules(password)
        password_hash = hash_password(password)
        now = _now().isoformat()
        user_id = uuid.uuid4().hex

        def insert(cursor) -> dict[str, Any]:
            cursor.advisory_lock("account:" + email)
            if cursor.one("SELECT 1 FROM users WHERE email = ?", (email,)) is not None:
                raise AccountError(409, "email_taken", "An account with this email already exists.")
            cursor.execute(
                "INSERT INTO users (user_id, email, display_name, role, password_hash, active, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, TRUE, ?, ?)",
                (user_id, email, display_name.strip(), role, password_hash, now, now),
            )
            return self._public(self._row(cursor, user_id))

        if db is not None:
            return insert(db)
        with self.sql.transaction() as cursor:
            return insert(cursor)

    def update_user(self, user_id: str, *, display_name: str | None = None, role: str | None = None,
                    active: bool | None = None) -> tuple[dict[str, Any], dict[str, list[Any]]]:
        """Apply the given changes. Returns the user and {field: [before, after]} for what changed."""
        if role is not None and role not in ROLES:
            raise AccountError(422, "invalid_role", f"Role must be one of: {', '.join(ROLES)}.")
        with self.sql.transaction() as db:
            # One role change at a time, so two demotions cannot both pass the last-admin check.
            db.advisory_lock("account-roles")
            row = self._row(db, user_id)
            changes: dict[str, list[Any]] = {}
            if display_name is not None and display_name.strip() != row["display_name"]:
                changes["display_name"] = [row["display_name"], display_name.strip()]
            if role is not None and role != row["role"]:
                changes["role"] = [row["role"], role]
            if active is not None and active != bool(row["active"]):
                changes["active"] = [bool(row["active"]), active]
            losing_admin = row["role"] == "administrator" and row["active"] and (
                changes.get("role", [None, "administrator"])[1] != "administrator"
                or changes.get("active", [None, True])[1] is False
            )
            if losing_admin and self._other_active_admins(db, user_id) == 0:
                raise AccountError(409, "last_administrator",
                                   "This is the only active administrator. Add another administrator first.")
            ends_sessions = "role" in changes or changes.get("active", [None, True])[1] is False
            if changes:
                db.execute(
                    "UPDATE users SET display_name = ?, role = ?, active = ?, updated_at = ? WHERE user_id = ?",
                    (
                        changes.get("display_name", [None, row["display_name"]])[1],
                        changes.get("role", [None, row["role"]])[1],
                        bool(changes.get("active", [None, bool(row["active"])])[1]),
                        _now().isoformat(),
                        user_id,
                    ),
                )
                if ends_sessions:
                    # A role change or deactivation takes effect now, not at the next sign-in.
                    db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            user = self._public(self._row(db, user_id))
        if ends_sessions:
            self._forget_sessions(user_id=user_id)
        return user, changes

    def set_password(self, user_id: str, password: str) -> dict[str, Any]:
        check_password_rules(password)
        password_hash = hash_password(password)
        with self.sql.transaction() as db:
            self._row(db, user_id)
            db.execute(
                "UPDATE users SET password_hash = ?, failed_logins = 0, locked_until = NULL, updated_at = ? WHERE user_id = ?",
                (password_hash, _now().isoformat(), user_id),
            )
            db.execute("DELETE FROM login_failures WHERE user_id = ?", (user_id,))
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            user = self._public(self._row(db, user_id))
        self._forget_sessions(user_id=user_id)
        return user

    def authenticate(self, email: str, password: str, client: str = "local") -> tuple[dict[str, Any] | None, str]:
        with acting_as("signin", normalize_email(email)):
            return self._authenticate(email, password, client)

    def _authenticate(self, email: str, password: str, client: str) -> tuple[dict[str, Any] | None, str]:
        """(user, "ok") on success, else (user or None, reason). Reasons stay server-side;
        the caller gives every failure the same message. Every path checks one password
        hash, so response time does not tell an unknown or locked account from a wrong password."""
        email = normalize_email(email)
        client_hash = _client_hash(client)
        with self.sql.transaction() as db:
            db.advisory_lock("login:" + email)  # concurrent failures must all be counted
            # Through the SECURITY DEFINER lookup on PostgreSQL (migration 0007): sign-in cannot read accounts itself.
            row = db.one("SELECT * FROM auth_lookup(?)" if self.sql.postgres else "SELECT * FROM users WHERE email = ?", (email,))
            if row is None:
                verify_password(password, _DUMMY_HASH)
                return None, "unknown_email"
            user = self._public(row)
            now = _now()
            # A lockout recorded under the old pepper still counts during a rotation (review G3).
            candidates = client_hash_candidates(client)
            marks = ", ".join("?" for _ in candidates)
            pair = db.one(
                f"SELECT failures, locked_until FROM login_failures WHERE user_id = ? AND client_hash IN ({marks}) "
                "ORDER BY failures DESC LIMIT 1",
                (row["user_id"], *candidates),
            )
            if _later_than(row["locked_until"], now) or (pair is not None and _later_than(pair["locked_until"], now)):
                verify_password(password, _DUMMY_HASH)
                return user, "locked"
            if not verify_password(password, row["password_hash"]):
                # A lock that has run out starts a fresh count.
                pair_failures = (pair["failures"] if pair is not None and not pair["locked_until"] else 0) + 1
                pair_locked = (now + LOCKOUT).isoformat() if pair_failures >= MAX_FAILED_LOGINS else None
                if len(candidates) > 1:  # the count moves to the current pepper's hash
                    db.execute(f"DELETE FROM login_failures WHERE user_id = ? AND client_hash IN ({', '.join('?' for _ in candidates[1:])})",
                               (row["user_id"], *candidates[1:]))
                db.execute(
                    "INSERT INTO login_failures (user_id, client_hash, failures, locked_until, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT (user_id, client_hash) DO UPDATE SET "
                    "failures = excluded.failures, locked_until = excluded.locked_until, updated_at = excluded.updated_at",
                    (row["user_id"], client_hash, 0 if pair_locked else pair_failures, pair_locked, now.isoformat()),
                )
                account_failures = row["failed_logins"] + 1
                account_locked = (now + LOCKOUT).isoformat() if account_failures >= ACCOUNT_LOCK_THRESHOLD else None
                db.execute(
                    "UPDATE users SET failed_logins = ?, locked_until = ? WHERE user_id = ?",
                    (0 if account_locked else account_failures, account_locked, row["user_id"]),
                )
                return user, "locked_now" if (pair_locked or account_locked) else "wrong_password"
            if not row["active"]:
                return user, "inactive"
            if not row["totp_secret"]:
                # With two-step on, the count is cleared only once the code is right too
                # (second_factor_passed): a known password must not reset wrong-code guesses.
                db.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE user_id = ?", (row["user_id"],))
            if needs_rehash(row["password_hash"]):  # the password is known now: store it with today's parameters
                db.execute("UPDATE users SET password_hash = ? WHERE user_id = ?", (hash_password(password), row["user_id"]))
            db.execute(f"DELETE FROM login_failures WHERE user_id = ? AND client_hash IN ({marks})", (row["user_id"], *candidates))
            return user, "ok"

    @_as_system
    def create_session(self, user_id: str) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        expires_at = (_now() + SESSION_LIFETIME).isoformat()
        now = _now().isoformat()
        with self.sql.transaction() as db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            db.execute("INSERT INTO sessions (token_hash, user_id, expires_at, created_at, last_seen_at) "
                       "VALUES (?, ?, ?, ?, ?)", (_token_hash(token), user_id, expires_at, now, now))
        return token, expires_at

    @_as_session
    def user_for_session(self, token: str) -> dict[str, Any] | None:
        """The active user behind a live session. Raises DatabaseUnavailable during an outage."""
        token_hash = _token_hash(token)
        now = _now()
        row = self.sql.query_one(
            "SELECT users.*, sessions.last_seen_at AS session_last_seen FROM sessions JOIN users USING (user_id) "
            "WHERE sessions.token_hash = ? AND sessions.expires_at > ? AND sessions.last_seen_at > ? AND users.active = TRUE",
            (token_hash, now.isoformat(), (now - SESSION_IDLE).isoformat()),
        )
        if row is None:
            self._forget_sessions(token_hash=token_hash, ended=False)  # unknown or expired: nothing to announce
            return None
        if not _later_than(row["session_last_seen"], now - SESSION_TOUCH):  # used now: the idle clock restarts
            with self.sql.transaction() as db:
                db.execute("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (now.isoformat(), token_hash))
        user = self._public(row)
        self._remember_session(token_hash, user)
        return user

    def user_for_session_hash(self, token_hash: str) -> dict[str, Any] | None:
        """The active user behind a live session, by the token's hash, without touching its idle
        clock: an open socket must not keep an idle session alive. Raises DatabaseUnavailable."""
        now = _now()
        with acting_as("session", token_hash):
            row = self.sql.query_one(
                "SELECT users.* FROM sessions JOIN users USING (user_id) "
                "WHERE sessions.token_hash = ? AND sessions.expires_at > ? AND sessions.last_seen_at > ? AND users.active = TRUE",
                (token_hash, now.isoformat(), (now - SESSION_IDLE).isoformat()),
            )
        return self._public(row) if row is not None else None

    @_as_session
    def session_expiry(self, token: str) -> str | None:
        row = self.sql.query_one("SELECT expires_at FROM sessions WHERE token_hash = ?", (_token_hash(token),))
        return row["expires_at"] if row is not None else None

    @_as_system
    def list_sessions(self, user_id: str, current_token: str | None) -> list[dict[str, Any]]:
        """This person's live sessions, newest first; the one in use is marked current."""
        now = _now()
        rows = self.sql.query(
            "SELECT token_hash, created_at, last_seen_at, expires_at FROM sessions "
            "WHERE user_id = ? AND expires_at > ? AND last_seen_at > ? ORDER BY created_at DESC",
            (user_id, now.isoformat(), (now - SESSION_IDLE).isoformat()))
        current = _token_hash(current_token) if current_token else None
        return [{"session_id": row["token_hash"][:12], "created_at": row["created_at"], "last_seen_at": row["last_seen_at"],
                 "expires_at": row["expires_at"], "current": row["token_hash"] == current} for row in rows]

    @_as_system
    def revoke_all_sessions(self, user_id: str) -> int:
        """Sign out everywhere: every session of this person ends at once."""
        with self.sql.transaction() as db:
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            ended = db.rowcount
        self._forget_sessions(user_id=user_id)
        return ended

    # ------------------------------------------------------------- two-step sign-in (review E3)

    @_as_system
    def start_two_step(self, user_id: str) -> str:
        """A new authenticator secret, pending until a code from it is confirmed."""
        secret = totp.new_secret()
        with self.sql.transaction() as db:
            if self._row(db, user_id)["totp_secret"]:
                # Replacing a working authenticator needs its current code: turn it off first (/disable).
                raise AccountError(409, "two_step_already_on", "Two-step sign-in is already on. Turn it off with a current code first.")
            db.execute("UPDATE users SET totp_pending = ? WHERE user_id = ?",
                       (seal(secret, f"users/{user_id}/totp-pending"), user_id))
        return secret

    @_as_system
    def confirm_two_step(self, user_id: str, code: str) -> list[str]:
        """Turn two-step sign-in on with the pending secret; returns the one-time recovery codes."""
        with self.sql.transaction() as db:
            row = self._row(db, user_id)
            if row["totp_secret"]:
                raise AccountError(409, "two_step_already_on", "Two-step sign-in is already on. Turn it off with a current code first.")
            if not row["totp_pending"]:
                raise AccountError(409, "two_step_not_started", "Start two-step sign-in first.")
            secret = unseal(row["totp_pending"], f"users/{user_id}/totp-pending")
            step = totp.accepted_step(secret, code, None)
            if step is None:
                raise AccountError(422, "wrong_code", "That code is not right. Check the time on your phone and try again.")
            codes = totp.new_recovery_codes()
            db.execute(
                "UPDATE users SET totp_secret = ?, totp_pending = NULL, totp_last_step = ?, recovery_codes = ? WHERE user_id = ?",
                (seal(secret, f"users/{user_id}/totp"), step, json.dumps([totp.recovery_hash(c) for c in codes]), user_id))
        return codes

    @_as_system
    def disable_two_step(self, user_id: str, code: str) -> None:
        if not self.check_second_factor(user_id, code):
            raise AccountError(422, "wrong_code", "That code is not right.")
        self.reset_two_step(user_id)

    @_as_system
    def reset_two_step(self, user_id: str) -> None:
        """Remove two-step sign-in (the person's own choice, or an administrator's for a lost phone)."""
        with self.sql.transaction() as db:
            self._row(db, user_id)
            db.execute("UPDATE users SET totp_secret = NULL, totp_pending = NULL, totp_last_step = NULL, "
                       "recovery_codes = '[]' WHERE user_id = ?", (user_id,))

    @_as_system
    def two_step_enabled(self, user_id: str) -> bool:
        with self.sql.transaction() as db:
            return bool(self._row(db, user_id)["totp_secret"])

    @_as_system
    def second_factor_failed(self, user_id: str) -> bool:
        """A wrong two-step code at sign-in counts toward the account lockout, like a wrong
        password. True when this one locks the account."""
        with self.sql.transaction() as db:
            row = self._row(db, user_id)
            failures = row["failed_logins"] + 1
            locked = (_now() + LOCKOUT).isoformat() if failures >= ACCOUNT_LOCK_THRESHOLD else None
            db.execute("UPDATE users SET failed_logins = ?, locked_until = ? WHERE user_id = ?",
                       (0 if locked else failures, locked, user_id))
        return locked is not None

    @_as_system
    def second_factor_passed(self, user_id: str) -> None:
        with self.sql.transaction() as db:
            db.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE user_id = ?", (user_id,))

    @_as_system
    def check_second_factor(self, user_id: str, code: str) -> bool:
        """A current authenticator code (never one already used) or an unused recovery code."""
        with self.sql.transaction() as db:
            db.advisory_lock("two-step:" + user_id)  # two requests cannot both spend one code
            row = self._row(db, user_id)
            if not row["totp_secret"]:
                return False
            secret = unseal(row["totp_secret"], f"users/{user_id}/totp")
            step = totp.accepted_step(secret, code, row["totp_last_step"])
            if step is not None:
                db.execute("UPDATE users SET totp_last_step = ? WHERE user_id = ?", (step, user_id))
                return True
            hashes = row["recovery_codes"]
            hashes = json.loads(hashes) if isinstance(hashes, str) else list(hashes or [])
            given = totp.recovery_hash(code)
            if given in hashes:
                hashes.remove(given)
                db.execute("UPDATE users SET recovery_codes = ? WHERE user_id = ?", (json.dumps(hashes), user_id))
                return True
            return False

    @_as_session
    def revoke_session(self, token: str) -> dict[str, Any] | None:
        user = self.user_for_session(token)
        token_hash = _token_hash(token)
        with self.sql.transaction() as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        self._forget_sessions(token_hash=token_hash)
        return user
