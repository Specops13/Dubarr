"""Passwords, users, sessions, lockouts, TOTP two-factor and client IP handling.

Follows UpdateWatch v3: PBKDF2 hashes, hashed session tokens in SQLite,
a two-step sign-in when two-factor is on, a per-IP lockout that doubles,
and a global brake on distributed guessing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from dubarr import db

log = logging.getLogger("dubarr.auth")

# --------------------------------------------------------------------------
# Passwords
# --------------------------------------------------------------------------

PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 200
DEFAULT_PASSWORD = "changeme"

# At most two password hashes at once, so a burst of logins can't pin the CPU.
_hash_sem = threading.BoundedSemaphore(2)


def hash_password(password: str, iterations: int | None = None) -> str:
    """Hash a password as ``pbkdf2_sha256$<iterations>$<salt hex>$<hash hex>``."""
    it = iterations or PBKDF2_ITERATIONS
    salt = secrets.token_hex(16)  # 16 random bytes
    with _hash_sem:
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), it)
    return f"pbkdf2_sha256${it}${salt}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> tuple[bool, bool]:
    """Check a password in constant time. Returns (ok, needs_rehash)."""
    parts = (stored or "").split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256" or not parts[1].isdigit():
        # Burn similar time so unknown users can't be told apart by timing.
        hash_password(password)
        return False, False
    it, salt, want = int(parts[1]), parts[2], parts[3]
    with _hash_sem:
        got = hashlib.pbkdf2_hmac("sha256", password[:MAX_PASSWORD_LEN].encode(),
                                  salt.encode(), it).hex()
    ok = hmac.compare_digest(got, want)
    return ok, ok and it < PBKDF2_ITERATIONS


def password_problem(new: str, current: str | None = None) -> str | None:
    """Return why a new password is refused, or None when it is fine."""
    if len(new) < MIN_PASSWORD_LEN:
        return f"New password must be at least {MIN_PASSWORD_LEN} characters"
    if len(new) > MAX_PASSWORD_LEN:
        return f"New password must be at most {MAX_PASSWORD_LEN} characters"
    if new == DEFAULT_PASSWORD:
        return "Pick something other than the default password"
    if current is not None and new == current:
        return "New password must be different from the current one"
    return None


# --------------------------------------------------------------------------
# TOTP (RFC 6238: SHA-1, 30 s, 6 digits, one step either side)
# --------------------------------------------------------------------------

TOTP_STEP = 30


def new_totp_secret() -> str:
    """A random 160-bit base32 secret (no padding)."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp_at(secret: str, counter: int) -> str:
    """The 6-digit code for one time step."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    h = hmac.new(key, counter.to_bytes(8, "big"), hashlib.sha1).digest()
    o = h[-1] & 15
    return f"{(int.from_bytes(h[o:o + 4], 'big') & 0x7FFFFFFF) % 1000000:06d}"


def totp_check(secret: str, code: object, last_step: int = 0,
               now: float | None = None) -> int:
    """Accept the current code or one step either side, never one already used.

    Returns the matched time step (store it as ``totp_last_step``), or 0.
    """
    digits = re.sub(r"\D", "", str(code or ""))
    if len(digits) != 6 or not secret:
        return 0
    step = int((time.time() if now is None else now) // TOTP_STEP)
    for c in (step - 1, step, step + 1):
        if c > last_step and hmac.compare_digest(totp_at(secret, c), digits):
            return c
    return 0


def otpauth_uri(secret: str, username: str, issuer: str = "Dubarr") -> str:
    """The URI an authenticator app reads from the QR code."""
    label = urllib.parse.quote(f"{issuer}:{username}")
    return (f"otpauth://totp/{label}?secret={secret}&issuer={urllib.parse.quote(issuer)}"
            f"&digits=6&period={TOTP_STEP}")


def group_secret(secret: str) -> str:
    """Format a secret in groups of four for typing by hand."""
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


# --------------------------------------------------------------------------
# Lockouts
# --------------------------------------------------------------------------

class Limiter:
    """Per-IP lockout that doubles on repeat offenders, plus a global brake.

    Five failures from one IP lock it for 5 minutes; each later lockout
    doubles, up to 1 hour. A success clears the IP. More than 50 failures
    from all IPs in 10 minutes turns on the brake, which delays every
    sign-in attempt by ``brake_delay`` seconds.
    """

    FAILS_PER_LOCK = 5
    FIRST_LOCK = 300
    MAX_LOCK = 3600
    BRAKE_WINDOW = 600
    BRAKE_FAILS = 50

    def __init__(self, clock: Callable[[], float] = time.time,
                 brake_delay: float = 3.0) -> None:
        self.clock = clock
        self.brake_delay = brake_delay
        self._ips: dict[str, dict[str, float]] = {}
        self._global: deque[float] = deque()
        self._lock = threading.Lock()

    def locked_for(self, ip: str) -> float:
        """Seconds until this IP may try again (0 when not locked)."""
        with self._lock:
            entry = self._ips.get(ip)
            return max(0.0, entry["until"] - self.clock()) if entry else 0.0

    def braking(self) -> bool:
        """True while the global brake is on."""
        now = self.clock()
        with self._lock:
            while self._global and self._global[0] < now - self.BRAKE_WINDOW:
                self._global.popleft()
            return len(self._global) > self.BRAKE_FAILS

    def fail(self, ip: str) -> float:
        """Record a failure. Returns the new lock length in seconds, or 0."""
        now = self.clock()
        with self._lock:
            self._global.append(now)
            e = self._ips.setdefault(ip, {"n": 0, "until": 0.0, "strikes": 0, "ts": now})
            e["n"] += 1
            e["ts"] = now
            locked = 0.0
            if e["n"] >= self.FAILS_PER_LOCK:
                e["strikes"] += 1
                e["n"] = 0
                locked = float(min(self.FIRST_LOCK * 2 ** (e["strikes"] - 1), self.MAX_LOCK))
                e["until"] = now + locked
            if len(self._ips) > 5000:
                for key in sorted(self._ips, key=lambda k: self._ips[k]["ts"])[:1000]:
                    self._ips.pop(key, None)
            return locked

    def success(self, ip: str) -> None:
        """Clear an IP's record after a good sign-in."""
        with self._lock:
            self._ips.pop(ip, None)


def record_attempt(conn: sqlite3.Connection, ip: str, ok: bool) -> None:
    """Keep a row per sign-in attempt; rows older than a day are dropped."""
    conn.execute("INSERT INTO login_attempts (ip, ts, ok) VALUES (?, ?, ?)",
                 (ip, db.utcnow(), int(ok)))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    conn.execute("DELETE FROM login_attempts WHERE ts < ?", (cutoff,))


# --------------------------------------------------------------------------
# Client IP and trusted proxies
# --------------------------------------------------------------------------

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_trusted(entries: Iterable[str]) -> list[Network]:
    """Parse TRUSTED_PROXIES entries (IPs or CIDRs); bad ones are logged and skipped."""
    nets: list[Network] = []
    for entry in entries:
        try:
            nets.append(ipaddress.ip_network(entry.strip(), strict=False))
        except ValueError:
            log.warning("ignoring bad TRUSTED_PROXIES entry: %s", entry)
    return nets


def is_trusted(ip: str, nets: list[Network]) -> bool:
    """True when ``ip`` is inside one of the trusted networks."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in n for n in nets)


def client_ip(peer: str, forwarded_for: str | None, nets: list[Network]) -> str:
    """The real client IP.

    ``X-Forwarded-For`` is read only when the direct peer is a trusted proxy,
    from the right, skipping other trusted proxies, so a client can't fake it.
    """
    if nets and is_trusted(peer, nets):
        hops = [p.strip() for p in (forwarded_for or "").split(",") if p.strip()]
        for hop in reversed(hops):
            if not is_trusted(hop, nets):
                return hop[:64]
    return peer


# --------------------------------------------------------------------------
# Users
# --------------------------------------------------------------------------

def get_user(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    """Look up a user by id."""
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def get_user_by_name(conn: sqlite3.Connection, username: str) -> sqlite3.Row | None:
    """Look up a user by username (case doesn't matter)."""
    return conn.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE",
                        (username,)).fetchone()


def first_user(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The oldest admin (used when sign-in is turned off), else the oldest user."""
    return conn.execute(
        "SELECT * FROM users ORDER BY role != 'admin', id LIMIT 1").fetchone()


# --------------------------------------------------------------------------
# User management
# --------------------------------------------------------------------------

ROLES = ("admin", "viewer")
USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,39}")


class UserError(ValueError):
    """A user change was refused; the message is safe to show."""


def username_problem(name: str) -> str | None:
    """Why a username is refused, or None."""
    if not USERNAME_RE.fullmatch(name):
        return ("Usernames are 1-40 characters: letters, digits and . _ @ -, "
                "starting with a letter or digit")
    return None


def list_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every user with sign-in details for the Users page."""
    return conn.execute(
        "SELECT u.id, u.username, u.role, u.created_at, u.must_change_pw, "
        "u.totp_secret_enc IS NOT NULL AS totp_enabled, "
        "(SELECT COUNT(*) FROM passkeys p WHERE p.user_id = u.id) AS passkeys, "
        "(SELECT MAX(last_seen_at) FROM sessions s WHERE s.user_id = u.id AND s.step = 2) AS last_seen "
        "FROM users u ORDER BY u.username COLLATE NOCASE").fetchall()


def admin_count(conn: sqlite3.Connection) -> int:
    """How many admins exist."""
    return int(conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0])


def _check_name_free(conn: sqlite3.Connection, name: str, except_id: int | None = None) -> None:
    problem = username_problem(name)
    if problem:
        raise UserError(problem)
    other = get_user_by_name(conn, name)
    if other is not None and other["id"] != except_id:
        raise UserError(f"The username '{name}' is already taken")


def create_user(conn: sqlite3.Connection, username: str, password: str, role: str) -> int:
    """Add a user who must change the temporary password at first sign-in."""
    if role not in ROLES:
        raise UserError("Role must be admin or viewer")
    _check_name_free(conn, username)
    problem = password_problem(password)
    if problem:
        raise UserError(problem.replace("New password", "Temporary password"))
    cur = conn.execute(
        "INSERT INTO users (username, pw_hash, must_change_pw, created_at, role) "
        "VALUES (?, ?, 1, ?, ?)", (username, hash_password(password), db.utcnow(), role))
    return int(cur.lastrowid)


def rename_user(conn: sqlite3.Connection, user_id: int, new_name: str) -> str:
    """Change a username; returns the old one."""
    user = get_user(conn, user_id)
    if user is None:
        raise UserError("No such user")
    _check_name_free(conn, new_name, except_id=user_id)
    conn.execute("UPDATE users SET username = ? WHERE id = ?", (new_name, user_id))
    return str(user["username"])


def set_role(conn: sqlite3.Connection, user_id: int, role: str) -> None:
    """Change a role, refusing to demote the last admin."""
    if role not in ROLES:
        raise UserError("Role must be admin or viewer")
    user = get_user(conn, user_id)
    if user is None:
        raise UserError("No such user")
    if user["role"] == "admin" and role != "admin" and admin_count(conn) <= 1:
        raise UserError("Dubarr needs at least one admin")
    conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))


def delete_user(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row:
    """Remove a user with their sessions and passkeys; never the last admin."""
    user = get_user(conn, user_id)
    if user is None:
        raise UserError("No such user")
    if user["role"] == "admin" and admin_count(conn) <= 1:
        raise UserError("Dubarr needs at least one admin")
    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return user


def reset_sign_in(conn: sqlite3.Connection, user_id: int, temp_password: str) -> tuple[int, int]:
    """New temporary password, two-factor off, passkeys removed, signed out everywhere.

    Returns (passkeys removed, sessions ended).
    """
    problem = password_problem(temp_password)
    if problem:
        raise UserError(problem.replace("New password", "Temporary password"))
    conn.execute(
        "UPDATE users SET pw_hash = ?, must_change_pw = 1, totp_secret_enc = NULL, "
        "totp_last_step = NULL WHERE id = ?", (hash_password(temp_password), user_id))
    keys = conn.execute("DELETE FROM passkeys WHERE user_id = ?", (user_id,)).rowcount
    sessions = conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,)).rowcount
    return keys, sessions


def ensure_admin(conn: sqlite3.Connection, username: str, password: str,
                 force_reset: str = "") -> sqlite3.Row:
    """Create the admin on first start; apply FORCE_PASSWORD_RESET when set.

    The default-password banner shows while ``must_change_pw`` is 1: on first
    start when the password is the default, and after a forced reset.
    """
    user = first_user(conn)
    if user is None:
        conn.execute(
            "INSERT INTO users (username, pw_hash, must_change_pw, created_at, role) "
            "VALUES (?, ?, ?, ?, 'admin')",
            (username, hash_password(password), int(password == DEFAULT_PASSWORD), db.utcnow()))
        db.log_activity(conn, "security", f"Created admin user '{username}' on first start")
        log.info("created admin user %s", username)
        user = first_user(conn)
    if force_reset:
        # WEB_USER if that user exists (it may have been renamed), else the oldest admin.
        user = get_user_by_name(conn, username) or first_user(conn)
        conn.execute(
            "UPDATE users SET pw_hash = ?, totp_secret_enc = NULL, totp_last_step = NULL, "
            "must_change_pw = 1, role = 'admin' WHERE id = ?",
            (hash_password(force_reset), user["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        removed = conn.execute("DELETE FROM passkeys WHERE user_id = ?", (user["id"],)).rowcount
        db.log_activity(conn, "security",
                        f"Password for '{user['username']}' reset by FORCE_PASSWORD_RESET; "
                        f"two-factor turned off, {removed} passkey(s) removed and all "
                        "sessions signed out")
        log.warning("FORCE_PASSWORD_RESET applied to '%s'; remove it from the compose file now",
                    user["username"])
        user = get_user(conn, user["id"])
    assert user is not None
    return user


def set_password(conn: sqlite3.Connection, user_id: int, new_password: str) -> None:
    """Store a new password hash and clear the default-password banner."""
    conn.execute("UPDATE users SET pw_hash = ?, must_change_pw = 0 WHERE id = ?",
                 (hash_password(new_password), user_id))


def set_password_hash_only(conn: sqlite3.Connection, user_id: int, password: str) -> None:
    """Re-hash a correct password at today's strength (keeps the banner state)."""
    conn.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (hash_password(password), user_id))


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------

STEP_PENDING_2FA = 1
STEP_SIGNED_IN = 2
IDLE_TIMEOUT = timedelta(hours=2)
ABSOLUTE_LIMIT = timedelta(days=7)
PENDING_LIMIT = timedelta(minutes=5)
SEEN_UPDATE_EVERY = timedelta(seconds=60)


def token_hash(token: str) -> str:
    """SHA-256 of a cookie token; only this is stored."""
    return hashlib.sha256(token.encode()).hexdigest()


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def create_session(conn: sqlite3.Connection, user_id: int, ip: str, user_agent: str,
                   step: int = STEP_SIGNED_IN) -> str:
    """Start a session and return the raw token for the cookie."""
    token = secrets.token_urlsafe(32)  # 32 random bytes
    now = db.utcnow()
    conn.execute(
        "INSERT INTO sessions (user_id, token_hash, created_at, last_seen_at, ip, user_agent, step) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, token_hash(token), now, now, ip[:64], (user_agent or "")[:200], step))
    return token


def get_session(conn: sqlite3.Connection, token: str | None,
                step: int = STEP_SIGNED_IN,
                now: datetime | None = None) -> sqlite3.Row | None:
    """Return the live session joined with its username, or None.

    Expired sessions are deleted. ``last_seen_at`` is refreshed at most once a minute.
    """
    if not token or len(token) > 100:
        return None
    row = conn.execute(
        "SELECT s.*, u.username, u.role FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = ?", (token_hash(token),)).fetchone()
    if row is None or row["step"] != step:
        return None
    now = now or datetime.now(timezone.utc)
    created, seen = _ts(row["created_at"]), _ts(row["last_seen_at"])
    if step == STEP_PENDING_2FA:
        expired = now - created > PENDING_LIMIT
    else:
        expired = now - created > ABSOLUTE_LIMIT or now - seen > IDLE_TIMEOUT
    if expired:
        conn.execute("DELETE FROM sessions WHERE id = ?", (row["id"],))
        return None
    if now - seen > SEEN_UPDATE_EVERY:
        conn.execute("UPDATE sessions SET last_seen_at = ? WHERE id = ?",
                     (now.replace(microsecond=0).isoformat(), row["id"]))
    return row


def delete_session(conn: sqlite3.Connection, token: str | None) -> None:
    """Remove a session by its raw token."""
    if token:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))


def revoke_other_sessions(conn: sqlite3.Connection, user_id: int, keep_session_id: int) -> int:
    """Sign out every other session of this user; returns how many."""
    cur = conn.execute("DELETE FROM sessions WHERE user_id = ? AND id != ?",
                       (user_id, keep_session_id))
    return cur.rowcount


def list_sessions(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    """Signed-in sessions of a user, newest activity first."""
    return conn.execute(
        "SELECT id, created_at, last_seen_at, ip, user_agent FROM sessions "
        "WHERE user_id = ? AND step = ? ORDER BY last_seen_at DESC",
        (user_id, STEP_SIGNED_IN)).fetchall()


def prune_sessions(conn: sqlite3.Connection, now: datetime | None = None) -> int:
    """Delete sessions past their idle, absolute or pending limit."""
    now = now or datetime.now(timezone.utc)
    fmt = lambda d: d.replace(microsecond=0).isoformat()  # noqa: E731
    cur = conn.execute(
        "DELETE FROM sessions WHERE (step = ? AND (created_at < ? OR last_seen_at < ?)) "
        "OR (step = ? AND created_at < ?)",
        (STEP_SIGNED_IN, fmt(now - ABSOLUTE_LIMIT), fmt(now - IDLE_TIMEOUT),
         STEP_PENDING_2FA, fmt(now - PENDING_LIMIT)))
    return cur.rowcount


class PendingStore:
    """Short-lived, single-use values kept in memory (2FA setup secrets, passkey challenges)."""

    def __init__(self, ttl: float = 600, clock: Callable[[], float] = time.time) -> None:
        self.ttl = ttl
        self.clock = clock
        self._items: dict[str, tuple[object, float]] = {}
        self._lock = threading.Lock()

    def put(self, key: str, value: object) -> None:
        """Store a value under a key, replacing any earlier one."""
        now = self.clock()
        with self._lock:
            for k in [k for k, (_, exp) in self._items.items() if exp < now]:
                del self._items[k]
            self._items[key] = (value, now + self.ttl)

    def peek(self, key: str) -> object | None:
        """Read a value without using it up."""
        with self._lock:
            item = self._items.get(key)
            if not item or item[1] < self.clock():
                return None
            return item[0]

    def pop(self, key: str) -> object | None:
        """Take a value, once; None when missing or expired."""
        with self._lock:
            item = self._items.pop(key, None)
        if not item or item[1] < self.clock():
            return None
        return item[0]


# --------------------------------------------------------------------------
# Passkeys (storage; verification lives in webauthn.py)
# --------------------------------------------------------------------------

MAX_PASSKEYS = 20


def user_handle(conn: sqlite3.Connection, user_id: int) -> bytes:
    """The random WebAuthn user handle for a user, created on first use."""
    row = conn.execute("SELECT webauthn_handle FROM users WHERE id = ?", (user_id,)).fetchone()
    if row and row["webauthn_handle"]:
        return bytes.fromhex(row["webauthn_handle"])
    handle = secrets.token_bytes(16)
    conn.execute("UPDATE users SET webauthn_handle = ? WHERE id = ?", (handle.hex(), user_id))
    return handle


def user_by_handle(conn: sqlite3.Connection, handle: bytes) -> sqlite3.Row | None:
    """Find the user a passkey's user handle points to."""
    return conn.execute("SELECT * FROM users WHERE webauthn_handle = ?",
                        (handle.hex(),)).fetchone()


def list_passkeys(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    """A user's passkeys, oldest first."""
    return conn.execute(
        "SELECT id, credential_id, name, alg, backed_up, rp_id, created_at, last_used_at, "
        "transports FROM passkeys WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()


def get_passkey(conn: sqlite3.Connection, credential_id: str) -> sqlite3.Row | None:
    """Look up a passkey by its base64url credential id."""
    return conn.execute("SELECT * FROM passkeys WHERE credential_id = ?",
                        (credential_id,)).fetchone()


def add_passkey(conn: sqlite3.Connection, user_id: int, name: str, rp_id: str,
                credential_id: str, public_key: str, alg: int, sign_count: int,
                transports: list[str], backed_up: bool) -> int:
    """Store a verified passkey; returns its row id."""
    cur = conn.execute(
        "INSERT INTO passkeys (user_id, credential_id, public_key, alg, sign_count, name, "
        "transports, backed_up, rp_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, credential_id, public_key, alg, sign_count, name[:60],
         ",".join(transports), int(backed_up), rp_id, db.utcnow()))
    return int(cur.lastrowid)


def touch_passkey(conn: sqlite3.Connection, passkey_id: int, sign_count: int) -> None:
    """Record a successful use and the new signature counter."""
    conn.execute("UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?",
                 (sign_count, db.utcnow(), passkey_id))


def delete_passkey(conn: sqlite3.Connection, user_id: int, passkey_id: int) -> sqlite3.Row | None:
    """Remove one of the user's passkeys; returns the removed row or None."""
    row = conn.execute("SELECT * FROM passkeys WHERE id = ? AND user_id = ?",
                       (passkey_id, user_id)).fetchone()
    if row:
        conn.execute("DELETE FROM passkeys WHERE id = ?", (passkey_id,))
    return row
