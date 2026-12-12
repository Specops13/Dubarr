"""Dubarr entry point: config, database init, scheduler thread and HTTP server."""

from __future__ import annotations

import logging
import os
import signal
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Mapping

from dubarr import __version__, auth, db
from dubarr.engine import Engine, imported_audio, make_client
from dubarr.notify import Notifier
from dubarr.sonarr_fix import Fixer, check_profiles
from dubarr.crypto import SecretBox, load_master_key
from dubarr.web import DubarrServer, WebContext

log = logging.getLogger("dubarr")


@dataclass(frozen=True)
class Config:
    """Environment configuration (SPEC section 9). Only seeds first-start values."""

    web_user: str = "admin"
    web_password: str = "changeme"
    sonarr_url: str = ""
    sonarr_api_key: str = field(default="", repr=False)
    tz: str = "America/New_York"
    port: int = 8191
    host: str = "0.0.0.0"
    data_dir: str = "/data"
    public_url: str = ""
    trusted_proxies: tuple[str, ...] = ()
    secret_key: str = field(default="", repr=False)
    force_password_reset: str = field(default="", repr=False)
    login_enabled: bool = True
    log_level: str = "INFO"

    @property
    def db_path(self) -> str:
        """Path of the SQLite database file."""
        return os.path.join(self.data_dir, "dubarr.db")


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build a Config from environment variables, refusing bad values."""
    env = os.environ if env is None else env

    def get(name: str, default: str) -> str:
        return env.get(name, default).strip()

    port_raw = get("PORT", "8191")
    if not port_raw.isdigit() or not 1 <= int(port_raw) <= 65535:
        raise ValueError(f"PORT must be 1-65535, got {port_raw!r}")
    login_raw = get("LOGIN_ENABLED", "true").lower()
    if login_raw not in ("true", "false", "1", "0", "yes", "no"):
        raise ValueError(f"LOGIN_ENABLED must be true or false, got {login_raw!r}")
    level = get("LOG_LEVEL", "INFO").upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ValueError(f"LOG_LEVEL is not a log level: {level!r}")
    proxies = tuple(p.strip() for p in get("TRUSTED_PROXIES", "").split(",") if p.strip())
    return Config(
        web_user=get("WEB_USER", "admin") or "admin",
        web_password=env.get("WEB_PASSWORD", "changeme"),
        sonarr_url=get("SONARR_URL", "").rstrip("/"),
        sonarr_api_key=get("SONARR_API_KEY", ""),
        tz=get("TZ", "America/New_York") or "America/New_York",
        port=int(port_raw),
        host=get("HOST", "0.0.0.0") or "0.0.0.0",
        data_dir=get("DATA_DIR", "/data") or "/data",
        public_url=get("PUBLIC_URL", "").rstrip("/"),
        trusted_proxies=proxies,
        secret_key=env.get("DUBARR_SECRET_KEY", ""),
        force_password_reset=env.get("FORCE_PASSWORD_RESET", ""),
        login_enabled=login_raw in ("true", "1", "yes"),
        log_level=level,
    )


@dataclass
class AppContext:
    """Shared state handed to the HTTP handlers and the scheduler."""

    config: Config
    database: db.Database
    settings: db.Settings
    box: SecretBox
    web: WebContext
    engine: Engine
    stop: threading.Event = field(default_factory=threading.Event)

    @property
    def conn(self) -> sqlite3.Connection:
        """The calling thread's database connection."""
        return self.database.conn()


def init_database(config: Config) -> db.Database:
    """Create the data dir, open the database and apply migrations."""
    os.makedirs(config.data_dir, exist_ok=True)
    database = db.Database(config.db_path)
    version = db.migrate(database.conn())
    log.info("database ready at %s (schema v%d)", config.db_path, version)
    return database


def seed_settings(config: Config, settings: db.Settings) -> None:
    """Store first-start values from the environment when not already set."""
    if config.sonarr_url and not settings.is_set("sonarr_url"):
        settings.set("sonarr_url", config.sonarr_url)
        log.info("seeded sonarr_url from environment")
    if config.sonarr_api_key and not settings.is_set("sonarr_api_key"):
        settings.set("sonarr_api_key", config.sonarr_api_key)
        log.info("seeded sonarr_api_key from environment (stored encrypted)")


def upgrade_settings(settings: db.Settings) -> None:
    """Move saved copies of old built-in values to the current defaults."""
    if settings.is_set("dub_pattern") and settings.get("dub_pattern") in db.LEGACY_DUB_PATTERNS:
        settings.set("dub_pattern", db.DEFAULT_DUB_PATTERN)
        log.info("upgraded the saved dub pattern to the new built-in default")


def create_app(config: Config) -> tuple[DubarrServer, AppContext]:
    """Initialise everything and return a bound (not yet serving) server."""
    database = init_database(config)
    box = SecretBox(load_master_key(config.data_dir, config.secret_key))
    settings = db.Settings(database, encrypt=box.encrypt, decrypt=box.decrypt)
    seed_settings(config, settings)
    upgrade_settings(settings)
    auth.ensure_admin(database.conn(), config.web_user, config.web_password,
                      config.force_password_reset)
    if not config.login_enabled:
        log.warning("LOGIN_ENABLED=false: Dubarr has no sign-in; only use this behind "
                    "another login such as Authentik forward auth")
    notifier = Notifier(database, settings, config.public_url,
                        audio_lookup=lambda d: imported_audio(make_client(settings), d["series_id"],
                                                              d.get("episode_ids") or []))
    engine = Engine(database, settings, tz=config.tz, notify=notifier)
    engine.after_run = lambda client: check_profiles(client, database.conn(), settings, engine.notify)
    fixer = Fixer(database, settings, lambda: make_client(settings), engine=engine,
                  notify=lambda e, d: engine.notify(e, d))
    web = WebContext(database=database, settings=settings, box=box,
                     login_enabled=config.login_enabled,
                     trusted=auth.parse_trusted(config.trusted_proxies),
                     public_url=config.public_url, engine=engine, fixer=fixer, notifier=notifier)
    context = AppContext(config=config, database=database, settings=settings, box=box, web=web,
                         engine=engine)
    server = DubarrServer((config.host, config.port), context)
    return server, context


def main() -> int:
    """Run Dubarr until SIGTERM or SIGINT."""
    try:
        config = load_config()
    except ValueError as exc:
        print(f"dubarr: configuration error: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.environ["TZ"] = config.tz
    if hasattr(time, "tzset"):
        time.tzset()

    server, context = create_app(config)

    def shutdown(signum: int, _frame: object) -> None:
        log.info("signal %d received, shutting down", signum)
        context.stop.set()
        context.engine.shutdown()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    context.engine.start()
    log.info("Dubarr %s listening on %s:%d", __version__, config.host, config.port)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        context.database.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
