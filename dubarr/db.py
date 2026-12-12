"""SQLite schema, numbered migrations, settings storage and small shared queries.

All times are stored as UTC ISO 8601 strings (see ``utcnow``).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Sequence

# --------------------------------------------------------------------------
# Allowed values (SPEC section 3). Enforced in Python rather than with SQL
# CHECK constraints, so adding a value later needs no table rebuild.
# --------------------------------------------------------------------------

SERIES_TYPES = ("anime", "standard", "daily")
AUDIO_CLASSES = ("english", "no_english", "unknown")
EPISODE_STATES = (
    "ok", "candidate", "searching", "pending", "grabbed", "importing",
    "import_blocked", "upgraded", "not_found", "skipped", "failed", "unmonitored",
)
FIND_STATUSES = (
    "pending", "approved", "rejected", "grabbed", "import_blocked",
    "imported", "failed", "expired",
)
RUN_TRIGGERS = ("schedule", "manual")
ACTIVITY_KINDS = (
    "run", "find", "grab", "import", "fail", "settings", "security",
    "sonarr_change",
)
SONARR_CHANGE_ACTIONS = (
    "create_custom_format", "update_profile", "undo", "manual_import",
    "grab_anyway",
)

ACTIVITY_RETENTION_DAYS = 90

log = logging.getLogger("dubarr.db")


def utcnow() -> str:
    """Return the current UTC time as an ISO 8601 string with seconds precision."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------
# Migrations
# --------------------------------------------------------------------------

Migration = tuple[int, str | Callable[[sqlite3.Connection], None]]

_SCHEMA_V1 = """
CREATE TABLE settings (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    encrypted  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE users (
    id               INTEGER PRIMARY KEY,
    username         TEXT NOT NULL UNIQUE,
    pw_hash          TEXT NOT NULL,
    totp_secret_enc  TEXT,
    totp_last_step   INTEGER,
    must_change_pw   INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL
);

CREATE TABLE sessions (
    id            INTEGER PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash    TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    ip            TEXT,
    user_agent    TEXT
);
CREATE INDEX idx_sessions_user ON sessions(user_id);

CREATE TABLE login_attempts (
    ip  TEXT NOT NULL,
    ts  TEXT NOT NULL,
    ok  INTEGER NOT NULL
);
CREATE INDEX idx_login_attempts_ip_ts ON login_attempts(ip, ts);
CREATE INDEX idx_login_attempts_ts ON login_attempts(ts);

CREATE TABLE series (
    sonarr_id             INTEGER PRIMARY KEY,
    title                 TEXT NOT NULL,
    sort_title            TEXT,
    year                  INTEGER,
    series_type           TEXT,
    original_language     TEXT,
    poster_url            TEXT,
    monitored             INTEGER NOT NULL DEFAULT 0,
    episode_file_count    INTEGER NOT NULL DEFAULT 0,
    watched               INTEGER NOT NULL DEFAULT 0,
    watched_at            TEXT,
    last_checked_at       TEXT,
    english_files         INTEGER NOT NULL DEFAULT 0,
    missing_english_files INTEGER NOT NULL DEFAULT 0,
    unknown_files         INTEGER NOT NULL DEFAULT 0,
    removed_from_sonarr   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_series_watched ON series(watched);

CREATE TABLE episodes (
    sonarr_episode_id       INTEGER PRIMARY KEY,
    series_id               INTEGER NOT NULL REFERENCES series(sonarr_id) ON DELETE CASCADE,
    season_number           INTEGER,
    episode_number          INTEGER,
    absolute_episode_number INTEGER,
    title                   TEXT,
    episode_file_id         INTEGER,
    file_relative_path      TEXT,
    file_size               INTEGER,
    file_quality            TEXT,
    audio_languages_raw     TEXT,
    audio_class             TEXT,
    state                   TEXT NOT NULL DEFAULT 'ok',
    last_searched_at        TEXT,
    next_search_after       TEXT,
    search_count            INTEGER NOT NULL DEFAULT 0,
    last_error              TEXT
);
CREATE INDEX idx_episodes_series ON episodes(series_id);
CREATE INDEX idx_episodes_state ON episodes(state);

CREATE TABLE finds (
    id                  INTEGER PRIMARY KEY,
    episode_id          INTEGER NOT NULL REFERENCES episodes(sonarr_episode_id) ON DELETE CASCADE,
    series_id           INTEGER NOT NULL REFERENCES series(sonarr_id) ON DELETE CASCADE,
    created_at          TEXT NOT NULL,
    release_title       TEXT NOT NULL,
    guid                TEXT NOT NULL,
    indexer_id          INTEGER,
    indexer             TEXT,
    protocol            TEXT,
    size                INTEGER,
    quality_name        TEXT,
    languages_json      TEXT,
    custom_format_score INTEGER,
    seeders             INTEGER,
    score               REAL,
    reason              TEXT,
    status              TEXT NOT NULL DEFAULT 'pending',
    decided_at          TEXT,
    grabbed_at          TEXT,
    download_id         TEXT,
    resolved_at         TEXT,
    error               TEXT
);
CREATE INDEX idx_finds_status ON finds(status);
CREATE INDEX idx_finds_episode ON finds(episode_id);
CREATE INDEX idx_finds_guid ON finds(guid);
CREATE INDEX idx_finds_download ON finds(download_id);

CREATE TABLE runs (
    id              INTEGER PRIMARY KEY,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    trigger         TEXT NOT NULL,
    series_checked  INTEGER NOT NULL DEFAULT 0,
    files_checked   INTEGER NOT NULL DEFAULT 0,
    candidates      INTEGER NOT NULL DEFAULT 0,
    searches        INTEGER NOT NULL DEFAULT 0,
    finds           INTEGER NOT NULL DEFAULT 0,
    grabs           INTEGER NOT NULL DEFAULT 0,
    errors          INTEGER NOT NULL DEFAULT 0,
    summary         TEXT
);

CREATE TABLE activity (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    kind        TEXT NOT NULL,
    message     TEXT NOT NULL,
    series_id   INTEGER,
    episode_id  INTEGER
);
CREATE INDEX idx_activity_ts ON activity(ts);
CREATE INDEX idx_activity_kind ON activity(kind);

CREATE TABLE sonarr_changes (
    id                    INTEGER PRIMARY KEY,
    ts                    TEXT NOT NULL,
    user_id               INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action                TEXT NOT NULL,
    target_type           TEXT,
    target_id             INTEGER,
    summary               TEXT,
    before_json           TEXT,
    after_json            TEXT,
    sonarr_response_code  INTEGER,
    undone_at             TEXT
);
"""

_SCHEMA_V3_PASSKEYS = """
ALTER TABLE users ADD COLUMN webauthn_handle TEXT;
CREATE TABLE passkeys (
    id             INTEGER PRIMARY KEY,
    user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_id  TEXT NOT NULL UNIQUE,
    public_key     TEXT NOT NULL,
    alg            INTEGER NOT NULL,
    sign_count     INTEGER NOT NULL DEFAULT 0,
    name           TEXT NOT NULL,
    transports     TEXT,
    backed_up      INTEGER NOT NULL DEFAULT 0,
    rp_id          TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    last_used_at   TEXT
);
CREATE INDEX idx_passkeys_user ON passkeys(user_id)
"""

# Append new migrations here; never edit a released one.
MIGRATIONS: list[Migration] = [
    (1, _SCHEMA_V1),
    # step 1 = password accepted, waiting for the two-factor code; 2 = signed in
    (2, "ALTER TABLE sessions ADD COLUMN step INTEGER NOT NULL DEFAULT 2"),
    (3, _SCHEMA_V3_PASSKEYS),
    # roles (admin, viewer) and usernames unique regardless of case
    (4, "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'admin'; "
        "CREATE UNIQUE INDEX idx_users_username_nocase ON users(username COLLATE NOCASE)"),
    # season packs cover several episodes; Check now can target one series
    (5, "ALTER TABLE finds ADD COLUMN episode_ids_json TEXT; "
        "ALTER TABLE finds ADD COLUMN season_number INTEGER; "
        "ALTER TABLE finds ADD COLUMN full_season INTEGER NOT NULL DEFAULT 0; "
        "ALTER TABLE finds ADD COLUMN sonarr_rejections_json TEXT; "
        "ALTER TABLE runs ADD COLUMN series_id INTEGER; "
        "CREATE INDEX idx_episodes_search ON episodes(state, next_search_after)"),
    # which Sonarr quality profile each series uses (for the profile check)
    (6, "ALTER TABLE series ADD COLUMN quality_profile_id INTEGER"),
    # every result of the latest search for each episode, with Dubarr's verdict
    (7, "CREATE TABLE search_results (episode_id INTEGER PRIMARY KEY, ts TEXT NOT NULL, "
        "kind TEXT NOT NULL, total INTEGER NOT NULL, results_json TEXT NOT NULL)"),
    # auto-watch: each series' Sonarr tags, and whether you unticked it by hand
    (8, "ALTER TABLE series ADD COLUMN tags_json TEXT; "
        "ALTER TABLE series ADD COLUMN watch_locked INTEGER NOT NULL DEFAULT 0"),
]


def connect(path: str) -> sqlite3.Connection:
    """Open the database with WAL mode, foreign keys and Row results."""
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


class Database:
    """Hands each thread its own connection to one database file.

    ``sqlite3`` connections must not be shared between threads that run
    transactions, and the web server runs one thread per request.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._local = threading.local()
        self._all: list[sqlite3.Connection] = []
        self._lock = threading.Lock()

    def conn(self) -> sqlite3.Connection:
        """This thread's connection, opened on first use."""
        c = getattr(self._local, "conn", None)
        if c is None:
            c = connect(self.path)
            self._local.conn = c
            with self._lock:
                self._all.append(c)
        return c

    def close(self) -> None:
        """Close every connection opened through this object."""
        with self._lock:
            for c in self._all:
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            self._all.clear()
        self._local = threading.local()


def as_conn(source: "sqlite3.Connection | Database") -> sqlite3.Connection:
    """Return a usable connection from a connection or a Database."""
    return source.conn() if isinstance(source, Database) else source


def schema_version(conn: sqlite3.Connection) -> int:
    """Return the applied schema version, 0 for an empty database."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    return int(row["v"] or 0)


def migrate(conn: sqlite3.Connection,
            migrations: Sequence[Migration] | None = None) -> int:
    """Apply every pending migration in order, each in its own transaction.

    Returns the schema version after migrating. A failing migration is rolled
    back and re-raised, leaving the database at the previous version.
    """
    migrations = MIGRATIONS if migrations is None else migrations
    versions = [v for v, _ in migrations]
    if versions != sorted(versions) or len(set(versions)) != len(versions):
        raise ValueError("migrations must have unique, ascending versions")
    current = schema_version(conn)
    for version, step in migrations:
        if version <= current:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            if callable(step):
                step(conn)
            else:
                for statement in _split_sql(step):
                    conn.execute(statement)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        current = version
    return current


def _split_sql(script: str) -> list[str]:
    """Split a schema script into statements (no semicolons inside our DDL)."""
    return [s.strip() for s in script.split(";") if s.strip()]


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

DEFAULT_DUB_PATTERN = (
    r"\b(dual(?![ ._-]?sub)([ ._-]?audio)?|multi[ ._-]?audio|(eng(lish)?[ ._-]?)?dub(bed|s)?"
    r"|english[ ._-]?audio|(eng|en|english)[ ._+&/-]+(jpn|jap|ja|japanese)"
    r"|(jpn|jap|ja|japanese)[ ._+&/-]+(eng|en|english))\b"
)

# Earlier built-in patterns. A saved copy of one of these is upgraded to the current default
# at startup, so people who saved Settings before an upgrade get the better pattern too.
LEGACY_DUB_PATTERNS = (
    r"\b(dual[ ._-]?audio|multi[ ._-]?audio|eng(lish)?[ ._-]?dub(bed)?|dubbed"
    r"|eng[ ._-]?jpn|jpn[ ._-]?eng|english[ ._-]?audio)\b",
)

NOTIFY_EVENTS = (
    "notify_new_finds", "notify_grab", "notify_imported", "notify_failed",
    "notify_sonarr_status", "notify_profile_warning", "notify_run_summary",
    "notify_import_blocked", "notify_sonarr_changed",
)

DISCORD_PREFIXES = (
    "https://discord.com/api/webhooks/",
    "https://discordapp.com/api/webhooks/",
)
_MENTION_RE = re.compile(r"^(|@here|<@&\d+>|<@\d+>)$")


class SettingError(ValueError):
    """A setting value was refused; ``field`` names the setting (R-70)."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


@dataclass(frozen=True)
class SettingDef:
    """Definition of one setting: its type, default and validation."""

    kind: str                     # bool, int, float, str, list, regex
    default: Any
    secret: bool = False
    min: float | None = None
    max: float | None = None
    check: Callable[[Any], str | None] | None = None   # returns error or None


def _check_url(value: str) -> str | None:
    if value and not re.match(r"^https?://[^\s/]+", value):
        return "must start with http:// or https://"
    return None


def _check_discord(value: str) -> str | None:
    if value and not value.startswith(DISCORD_PREFIXES):
        return "must be a Discord webhook URL (https://discord.com/api/webhooks/...)"
    return None


def _check_mention(value: str) -> str | None:
    if not _MENTION_RE.match(value):
        return "must be blank, @here, <@&ROLE_ID> or <@USER_ID>"
    return None


SETTINGS: dict[str, SettingDef] = {
    # Sonarr
    "sonarr_url": SettingDef("str", "", check=_check_url),
    "sonarr_api_key": SettingDef("str", "", secret=True),
    # Sonarr profile
    "dub_format_score": SettingDef("int", 100, min=1, max=100000),
    "dub_format_name": SettingDef("str", "Dubarr - English Audio"),
    # Schedule
    "check_interval_hours": SettingDef("int", 24, min=1, max=168),
    "run_at_hour": SettingDef("int", 4, min=0, max=23),
    "max_searches_per_run": SettingDef("int", 25, min=1, max=1000),
    "search_delay_seconds": SettingDef("int", 20, min=0, max=3600),
    # Rules
    "require_approval": SettingDef("bool", True),
    "prefer_dual_audio": SettingDef("bool", True),
    "search_unknown": SettingDef("bool", False),
    "skip_unmonitored": SettingDef("bool", True),
    "auto_watch_anime": SettingDef("bool", False),
    "auto_watch_tags": SettingDef("list", []),
    "allow_lower_quality": SettingDef("bool", False),
    "blocked_qualities": SettingDef("list", ["CAM", "TELESYNC", "Unknown"]),
    "max_size_gb_per_episode": SettingDef("float", 8.0, min=0.1, max=1000),
    "min_seeders": SettingDef("int", 1, min=0, max=100000),
    "season_pack_threshold": SettingDef("int", 3, min=1, max=1000),
    "retry_days": SettingDef("int", 7, min=1, max=365),
    "pending_expiry_days": SettingDef("int", 14, min=1, max=365),
    "dub_pattern": SettingDef("regex", DEFAULT_DUB_PATTERN),
    "must_not_contain": SettingDef("list", []),
    # Notifications
    "discord_webhook_url": SettingDef("str", "", secret=True, check=_check_discord),
    "discord_mention": SettingDef("str", "", check=_check_mention),
    **{name: SettingDef("bool", name != "notify_run_summary") for name in NOTIFY_EVENTS},
}

# Internal state kept in the settings table but not editable from the UI.
STATE_KEYS = {"next_run_at", "last_run_at", "sonarr_reachable", "series_refreshed_at",
              "profile_check", "profile_warned", "sonarr_health"}


def validate_setting(key: str, value: Any) -> Any:
    """Coerce and validate one setting value; raise SettingError naming the field."""
    spec = SETTINGS.get(key)
    if spec is None:
        raise SettingError(key, "unknown setting")
    try:
        coerced = _coerce(spec, value)
    except (TypeError, ValueError) as exc:
        raise SettingError(key, str(exc)) from None
    if spec.check:
        error = spec.check(coerced)
        if error:
            raise SettingError(key, error)
    return coerced


def _coerce(spec: SettingDef, value: Any) -> Any:
    if spec.kind == "bool":
        if isinstance(value, bool):
            return value
        if value in (0, 1, "0", "1", "true", "false"):
            return value in (1, "1", "true")
        raise ValueError("must be true or false")
    if spec.kind in ("int", "float"):
        if isinstance(value, bool):
            raise ValueError("must be a number")
        number = int(value) if spec.kind == "int" else float(value)
        if spec.kind == "int" and isinstance(value, float) and value != number:
            raise ValueError("must be a whole number")
        if spec.min is not None and number < spec.min:
            raise ValueError(f"must be at least {_fmt(spec.min)}")
        if spec.max is not None and number > spec.max:
            raise ValueError(f"must be at most {_fmt(spec.max)}")
        return number
    if spec.kind == "list":
        if isinstance(value, str):
            value = [part for part in (p.strip() for p in value.split(",")) if part]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError("must be a list of text values")
        return [v.strip() for v in value if v.strip()]
    if spec.kind == "regex":
        if not isinstance(value, str) or not value:
            raise ValueError("must be a non-empty regular expression")
        try:
            re.compile(value, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"invalid regular expression: {exc}") from None
        return value
    if not isinstance(value, str):
        raise ValueError("must be text")
    return value.strip()


def _fmt(number: float) -> str:
    return str(int(number)) if float(number).is_integer() else str(number)


class Settings:
    """Typed access to the settings table.

    Secret values pass through ``encrypt``/``decrypt`` callables, which the
    crypto module supplies (phase 2). Until then secrets cannot be stored,
    so they are never written in plain text by accident.
    """

    def __init__(self, source: "sqlite3.Connection | Database",
                 encrypt: Callable[[str], str] | None = None,
                 decrypt: Callable[[str], str] | None = None) -> None:
        self._source = source
        self.encrypt = encrypt
        self.decrypt = decrypt
        self._lock = threading.Lock()

    @property
    def conn(self) -> sqlite3.Connection:
        """The connection for the calling thread."""
        return as_conn(self._source)

    def get(self, key: str) -> Any:
        """Return a setting's value, or its default when unset."""
        spec = SETTINGS.get(key)
        row = self.conn.execute(
            "SELECT value, encrypted FROM settings WHERE key = ?", (key,)).fetchone()
        if spec is None:
            if key not in STATE_KEYS:
                raise KeyError(key)
            return None if row is None else json.loads(row["value"])
        if row is None or row["value"] is None:
            return spec.default
        raw = row["value"]
        if row["encrypted"]:
            if self.decrypt is None:
                raise RuntimeError(f"no decryptor available for {key}")
            try:
                raw = self.decrypt(raw)
            except ValueError:
                log.warning("could not decrypt saved %s (did DUBARR_SECRET_KEY "
                            "change?); treating it as unset", key)
                return spec.default
        return json.loads(raw)

    def is_set(self, key: str) -> bool:
        """True when the key has a stored (non-default) row."""
        row = self.conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone()
        return row is not None

    def set(self, key: str, value: Any) -> Any:
        """Validate and store one setting; returns the stored value."""
        return self.set_many({key: value})[key]

    def set_many(self, values: dict[str, Any]) -> dict[str, Any]:
        """Validate every value first, then store them all in one transaction.

        Nothing is written if any value is refused (R-70).
        """
        clean = {key: validate_setting(key, value) for key, value in values.items()}
        rows = []
        for key, value in clean.items():
            raw = json.dumps(value)
            encrypted = 0
            if SETTINGS[key].secret and value != "":
                if self.encrypt is None:
                    raise SettingError(key, "secret storage is not available yet")
                raw, encrypted = self.encrypt(raw), 1
            rows.append((key, raw, encrypted))
        with self._lock:
            with transaction(self.conn):
                self.conn.executemany(
                    "INSERT INTO settings (key, value, encrypted) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                    "encrypted = excluded.encrypted", rows)
        return clean

    def set_state(self, key: str, value: Any) -> None:
        """Store an internal state value (not user-editable, never secret)."""
        if key not in STATE_KEYS:
            raise KeyError(key)
        self.conn.execute(
            "INSERT INTO settings (key, value, encrypted) VALUES (?, ?, 0) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)))

    def public(self) -> dict[str, Any]:
        """All settings for the browser: secrets become a set/unset flag only."""
        out: dict[str, Any] = {}
        for key, spec in SETTINGS.items():
            if spec.secret:
                out[key] = {"set": self._secret_is_set(key)}
            else:
                out[key] = self.get(key)
        return out

    def clear(self, key: str) -> None:
        """Remove a stored value so the default applies again."""
        if key not in SETTINGS:
            raise KeyError(key)
        self.conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    def _secret_is_set(self, key: str) -> bool:
        row = self.conn.execute(
            "SELECT encrypted FROM settings WHERE key = ?", (key,)).fetchone()
        return bool(row and row["encrypted"])


class transaction:
    """Context manager for an explicit BEGIN/COMMIT on an autocommit connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")


# --------------------------------------------------------------------------
# Activity log
# --------------------------------------------------------------------------

def log_activity(conn: sqlite3.Connection, kind: str, message: str,
                 series_id: int | None = None, episode_id: int | None = None) -> int:
    """Append one Activity row and return its id."""
    if kind not in ACTIVITY_KINDS:
        raise ValueError(f"unknown activity kind {kind!r}")
    cur = conn.execute(
        "INSERT INTO activity (ts, kind, message, series_id, episode_id) "
        "VALUES (?, ?, ?, ?, ?)", (utcnow(), kind, message, series_id, episode_id))
    return int(cur.lastrowid)


def prune_activity(conn: sqlite3.Connection,
                   days: int = ACTIVITY_RETENTION_DAYS) -> int:
    """Delete Activity rows older than ``days``; returns rows removed."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).replace(
        microsecond=0).isoformat()
    cur = conn.execute("DELETE FROM activity WHERE ts < ?", (cutoff,))
    return cur.rowcount


def list_tables(conn: sqlite3.Connection) -> Iterable[str]:
    """Names of user tables, for tests and diagnostics."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name").fetchall()
    return [r["name"] for r in rows]
