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
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from db.sql import Sql

ROLES = ("auditor", "reviewer", "administrator")
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256
SESSION_LIFETIME = timedelta(hours=8)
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

# scrypt parameters: about 16 MB and a few tens of milliseconds per hash.
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_LENGTH = 2**14, 8, 1, 32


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
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_LENGTH)
    encode = lambda raw: base64.b64encode(raw).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${encode(salt)}${encode(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        expected_bytes = base64.b64decode(expected)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt),
                                n=int(n), r=int(r), p=int(p), dklen=len(expected_bytes))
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
    return hashlib.sha256(normalize_email(email).encode("utf-8")).hexdigest()


def check_password_rules(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH or len(password) > MAX_PASSWORD_LENGTH:
        raise AccountError(422, "weak_password",
                           f"Passwords must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _client_hash(client: str) -> str:
    return hashlib.sha256(client.encode("utf-8")).hexdigest()


def _later_than(value: str | None, moment: datetime) -> bool:
    return bool(value) and datetime.fromisoformat(value) > moment


USERS_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
    role TEXT NOT NULL, password_hash TEXT NOT NULL, active BOOLEAN NOT NULL DEFAULT TRUE,
    failed_logins INTEGER NOT NULL DEFAULT 0, locked_until TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL);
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

    def _forget_sessions(self, *, token_hash: str | None = None, user_id: str | None = None) -> None:
        with self._grace_lock:
            if token_hash is not None:
                self._grace.pop(token_hash, None)
            if user_id is not None:
                for key in [key for key, (_, user) in self._grace.items() if user["user_id"] == user_id]:
                    del self._grace[key]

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

    def email_exists(self, email: str) -> bool:
        return self.sql.query_one("SELECT 1 FROM users WHERE email = ?", (normalize_email(email),)) is not None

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
        """(user, "ok") on success, else (user or None, reason). Reasons stay server-side;
        the caller gives every failure the same message. Every path checks one password
        hash, so response time does not tell an unknown or locked account from a wrong password."""
        email = normalize_email(email)
        client_hash = _client_hash(client)
        with self.sql.transaction() as db:
            db.advisory_lock("login:" + email)  # concurrent failures must all be counted
            row = db.one("SELECT * FROM users WHERE email = ?", (email,))
            if row is None:
                verify_password(password, _DUMMY_HASH)
                return None, "unknown_email"
            user = self._public(row)
            now = _now()
            pair = db.one(
                "SELECT failures, locked_until FROM login_failures WHERE user_id = ? AND client_hash = ?",
                (row["user_id"], client_hash),
            )
            if _later_than(row["locked_until"], now) or (pair is not None and _later_than(pair["locked_until"], now)):
                verify_password(password, _DUMMY_HASH)
                return user, "locked"
            if not verify_password(password, row["password_hash"]):
                # A lock that has run out starts a fresh count.
                pair_failures = (pair["failures"] if pair is not None and not pair["locked_until"] else 0) + 1
                pair_locked = (now + LOCKOUT).isoformat() if pair_failures >= MAX_FAILED_LOGINS else None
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
            db.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE user_id = ?", (row["user_id"],))
            db.execute("DELETE FROM login_failures WHERE user_id = ? AND client_hash = ?", (row["user_id"], client_hash))
            return user, "ok"

    def create_session(self, user_id: str) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        expires_at = (_now() + SESSION_LIFETIME).isoformat()
        with self.sql.transaction() as db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (_now().isoformat(),))
            db.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                       (_token_hash(token), user_id, expires_at))
        return token, expires_at

    def user_for_session(self, token: str) -> dict[str, Any] | None:
        """The active user behind a live session. Raises DatabaseUnavailable during an outage."""
        token_hash = _token_hash(token)
        row = self.sql.query_one(
            "SELECT users.* FROM sessions JOIN users USING (user_id) "
            "WHERE sessions.token_hash = ? AND sessions.expires_at > ? AND users.active = TRUE",
            (token_hash, _now().isoformat()),
        )
        if row is None:
            self._forget_sessions(token_hash=token_hash)
            return None
        user = self._public(row)
        self._remember_session(token_hash, user)
        return user

    def session_expiry(self, token: str) -> str | None:
        row = self.sql.query_one("SELECT expires_at FROM sessions WHERE token_hash = ?", (_token_hash(token),))
        return row["expires_at"] if row is not None else None

    def revoke_session(self, token: str) -> dict[str, Any] | None:
        user = self.user_for_session(token)
        token_hash = _token_hash(token)
        with self.sql.transaction() as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        self._forget_sessions(token_hash=token_hash)
        return user
