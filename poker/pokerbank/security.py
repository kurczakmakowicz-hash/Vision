"""Password hashing, server-side sessions and login throttling."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

SESSION_DAYS = 30

# scrypt parameters (interactive-login strength).
_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex), n=int(n), r=int(r), p=int(p), dklen=32
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


# --- sessions --------------------------------------------------------------
# The cookie holds a random token. Only its SHA-256 is stored, so a leaked
# database does not hand out live sessions.


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def create_session(conn: sqlite3.Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (_ts(now),))
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, csrf, expires_at) VALUES (?, ?, ?, ?)",
        (_token_hash(token), user_id, secrets.token_urlsafe(32), _ts(now + timedelta(days=SESSION_DAYS))),
    )
    return token


def load_session(conn: sqlite3.Connection, token: str | None) -> sqlite3.Row | None:
    if not token:
        return None
    return conn.execute(
        """SELECT s.token_hash, s.csrf, s.flash, u.id AS user_id, u.username, u.is_admin
           FROM sessions s JOIN users u ON u.id = s.user_id
           WHERE s.token_hash = ? AND s.expires_at > ?""",
        (_token_hash(token), _ts(datetime.now(timezone.utc))),
    ).fetchone()


def destroy_session(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


def destroy_user_sessions(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def set_flash(conn: sqlite3.Connection, token_hash: str, kind: str, text: str) -> None:
    conn.execute(
        "UPDATE sessions SET flash = ? WHERE token_hash = ?",
        (json.dumps({"kind": kind, "text": text}), token_hash),
    )


def pop_flash(conn: sqlite3.Connection, session: sqlite3.Row) -> dict | None:
    if not session["flash"]:
        return None
    conn.execute("UPDATE sessions SET flash = NULL WHERE token_hash = ?", (session["token_hash"],))
    try:
        return json.loads(session["flash"])
    except ValueError:
        return None


# --- login throttling ------------------------------------------------------
# In-memory, per process. Enough to stop casual password guessing; put a real
# rate limiter (reverse proxy) in front if this is ever exposed to strangers.


class LoginThrottle:
    def __init__(self, max_failures: int = 8, window_seconds: int = 900) -> None:
        self.max_failures = max_failures
        self.window = window_seconds
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [t for t in self._failures.get(key, []) if now - t < self.window]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key, time.monotonic())) >= self.max_failures

    def record_failure(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._failures[key] = self._recent(key, now) + [now]

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
