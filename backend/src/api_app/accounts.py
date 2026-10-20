"""Admin-managed user accounts: email and password sign-in with server-side sessions.

Passwords are stored only as salted scrypt hashes. A session is an opaque random
token handed to the browser once; the server keeps only its SHA-256, so a copy of
the database cannot be replayed as a login. Accounts are created by an administrator
(or by src/create_user.py for the first one); nobody can sign themselves up.
"""

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from api_app.storage_security import restrict_storage_file

ROLES = ("auditor", "reviewer", "administrator")
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256
SESSION_LIFETIME = timedelta(hours=8)
MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=15)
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


# Verified against when the email is unknown, so a miss costs the same time as a wrong password.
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


class UserStore:
    """SQLite-backed users and sessions. Public dictionaries never carry the password hash."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS users ("
                "user_id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL, "
                "role TEXT NOT NULL, password_hash TEXT NOT NULL, active INTEGER NOT NULL, "
                "failed_logins INTEGER NOT NULL DEFAULT 0, locked_until TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS sessions ("
                "token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id), "
                "expires_at TEXT NOT NULL)"
            )
        restrict_storage_file(self.path)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "user_id": row["user_id"],
            "email": row["email"],
            "display_name": row["display_name"],
            "role": row["role"],
            "active": bool(row["active"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _row(self, db: sqlite3.Connection, user_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            raise AccountError(404, "user_not_found", "User not found")
        return row

    @staticmethod
    def _other_active_admins(db: sqlite3.Connection, user_id: str) -> int:
        return db.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'administrator' AND active = 1 AND user_id != ?",
            (user_id,),
        ).fetchone()[0]

    def list_users(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            return [self._public(row) for row in db.execute("SELECT * FROM users ORDER BY email")]

    def get(self, user_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            return self._public(self._row(db, user_id))

    def find_by_email(self, email: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM users WHERE email = ?", (normalize_email(email),)).fetchone()
            if row is None:
                raise AccountError(404, "user_not_found", "No account has this email.")
            return self._public(row)

    def create_user(self, email: str, display_name: str, role: str, password: str) -> dict[str, Any]:
        email = normalize_email(email)
        if not EMAIL_PATTERN.match(email):
            raise AccountError(422, "invalid_email", "Enter a valid email address.")
        if role not in ROLES:
            raise AccountError(422, "invalid_role", f"Role must be one of: {', '.join(ROLES)}.")
        check_password_rules(password)
        password_hash = hash_password(password)
        now = _now().isoformat()
        user_id = uuid.uuid4().hex
        with self._lock, closing(self._connect()) as db, db:
            try:
                db.execute(
                    "INSERT INTO users (user_id, email, display_name, role, password_hash, active, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                    (user_id, email, display_name.strip(), role, password_hash, now, now),
                )
            except sqlite3.IntegrityError as error:
                raise AccountError(409, "email_taken", "An account with this email already exists.") from error
            return self._public(self._row(db, user_id))

    def update_user(self, user_id: str, *, display_name: str | None = None, role: str | None = None,
                    active: bool | None = None) -> tuple[dict[str, Any], dict[str, list[Any]]]:
        """Apply the given changes. Returns the user and {field: [before, after]} for what changed."""
        if role is not None and role not in ROLES:
            raise AccountError(422, "invalid_role", f"Role must be one of: {', '.join(ROLES)}.")
        with self._lock, closing(self._connect()) as db, db:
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
            if changes:
                db.execute(
                    "UPDATE users SET display_name = ?, role = ?, active = ?, updated_at = ? WHERE user_id = ?",
                    (
                        changes.get("display_name", [None, row["display_name"]])[1],
                        changes.get("role", [None, row["role"]])[1],
                        int(changes.get("active", [None, bool(row["active"])])[1]),
                        _now().isoformat(),
                        user_id,
                    ),
                )
                if "role" in changes or changes.get("active", [None, True])[1] is False:
                    # A role change or deactivation takes effect now, not at the next sign-in.
                    db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            return self._public(self._row(db, user_id)), changes

    def set_password(self, user_id: str, password: str) -> dict[str, Any]:
        check_password_rules(password)
        password_hash = hash_password(password)
        with self._lock, closing(self._connect()) as db, db:
            self._row(db, user_id)
            db.execute(
                "UPDATE users SET password_hash = ?, failed_logins = 0, locked_until = NULL, updated_at = ? WHERE user_id = ?",
                (password_hash, _now().isoformat(), user_id),
            )
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            return self._public(self._row(db, user_id))

    def authenticate(self, email: str, password: str) -> tuple[dict[str, Any] | None, str]:
        """(user, "ok") on success, else (user or None, reason). Reasons stay server-side;
        the caller gives every failure the same message."""
        with self._lock, closing(self._connect()) as db, db:
            row = db.execute("SELECT * FROM users WHERE email = ?", (normalize_email(email),)).fetchone()
            if row is None:
                verify_password(password, _DUMMY_HASH)
                return None, "unknown_email"
            user = self._public(row)
            now = _now()
            if row["locked_until"] and datetime.fromisoformat(row["locked_until"]) > now:
                return user, "locked"
            if not verify_password(password, row["password_hash"]):
                failures = row["failed_logins"] + 1
                locked_until = (now + LOCKOUT).isoformat() if failures >= MAX_FAILED_LOGINS else None
                db.execute(
                    "UPDATE users SET failed_logins = ?, locked_until = ? WHERE user_id = ?",
                    (0 if locked_until else failures, locked_until, row["user_id"]),
                )
                return user, "locked_now" if locked_until else "wrong_password"
            if not row["active"]:
                return user, "inactive"
            db.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE user_id = ?", (row["user_id"],))
            return user, "ok"

    def create_session(self, user_id: str) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        expires_at = (_now() + SESSION_LIFETIME).isoformat()
        with self._lock, closing(self._connect()) as db, db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (_now().isoformat(),))
            db.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                       (_token_hash(token), user_id, expires_at))
        return token, expires_at

    def user_for_session(self, token: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT users.* FROM sessions JOIN users USING (user_id) "
                "WHERE sessions.token_hash = ? AND sessions.expires_at > ? AND users.active = 1",
                (_token_hash(token), _now().isoformat()),
            ).fetchone()
            return self._public(row) if row is not None else None

    def session_expiry(self, token: str) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT expires_at FROM sessions WHERE token_hash = ?", (_token_hash(token),)).fetchone()
            return row["expires_at"] if row is not None else None

    def revoke_session(self, token: str) -> dict[str, Any] | None:
        user = self.user_for_session(token)
        with self._lock, closing(self._connect()) as db, db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
        return user
