"""Phase 1 tests: schema, migrations (R-10), settings (R-70) and activity."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from dubarr import db

EXPECTED_TABLES = {
    "settings", "users", "sessions", "login_attempts", "series", "episodes",
    "finds", "runs", "activity", "sonarr_changes", "schema_version", "passkeys", "search_results",
}


class TempDB(unittest.TestCase):
    """Base class giving each test a fresh on-disk database."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "dubarr.db")
        self.conn = db.connect(self.path)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()


class SchemaTests(TempDB):
    def test_first_start_creates_all_tables(self) -> None:
        self.assertEqual(db.migrate(self.conn), db.MIGRATIONS[-1][0])
        self.assertEqual(set(db.list_tables(self.conn)), EXPECTED_TABLES)

    def test_wal_and_foreign_keys_on(self) -> None:
        db.migrate(self.conn)
        self.assertEqual(self.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO episodes (sonarr_episode_id, series_id) VALUES (1, 999)")

    def test_migrate_is_idempotent(self) -> None:
        db.migrate(self.conn)
        db.migrate(self.conn)
        rows = self.conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0]
        self.assertEqual(rows, len(db.MIGRATIONS))

    def test_bad_migration_order_refused(self) -> None:
        with self.assertRaises(ValueError):
            db.migrate(self.conn, [(2, "SELECT 1"), (1, "SELECT 1")])


class UpgradeTests(TempDB):
    """R-10: a v1 database migrates in place with no data loss."""

    def test_rows_survive_later_migration(self) -> None:
        db.migrate(self.conn, db.MIGRATIONS[:1])
        now = db.utcnow()
        self.conn.execute(
            "INSERT INTO series (sonarr_id, title, watched) VALUES (7, 'Frieren', 1)")
        self.conn.execute(
            "INSERT INTO episodes (sonarr_episode_id, series_id, season_number, "
            "episode_number, audio_class, state) VALUES (70, 7, 1, 5, 'no_english', 'candidate')")
        self.conn.execute(
            "INSERT INTO finds (episode_id, series_id, created_at, release_title, guid) "
            "VALUES (70, 7, ?, 'Frieren S01E05 Dual Audio', 'g1')", (now,))
        db.Settings(self.conn).set("retry_days", 9)
        self.conn.close()

        def add_column(conn: sqlite3.Connection) -> None:
            conn.execute("ALTER TABLE series ADD COLUMN note TEXT DEFAULT 'x'")

        later = list(db.MIGRATIONS) + [
            (db.MIGRATIONS[-1][0] + 1, add_column),
            (db.MIGRATIONS[-1][0] + 2,
             "CREATE TABLE extra (id INTEGER PRIMARY KEY); "
             "CREATE INDEX idx_extra ON extra(id)"),
        ]
        self.conn = db.connect(self.path)
        self.assertEqual(db.migrate(self.conn, later), later[-1][0])

        series = self.conn.execute("SELECT * FROM series WHERE sonarr_id = 7").fetchone()
        self.assertEqual((series["title"], series["watched"], series["note"]),
                         ("Frieren", 1, "x"))
        ep = self.conn.execute("SELECT * FROM episodes WHERE sonarr_episode_id = 70").fetchone()
        self.assertEqual((ep["audio_class"], ep["state"]), ("no_english", "candidate"))
        find = self.conn.execute("SELECT * FROM finds").fetchone()
        self.assertEqual(find["guid"], "g1")
        self.assertEqual(db.Settings(self.conn).get("retry_days"), 9)

    def test_failed_migration_rolls_back(self) -> None:
        db.migrate(self.conn)
        self.conn.execute("INSERT INTO series (sonarr_id, title) VALUES (1, 'A')")
        v = db.MIGRATIONS[-1][0]

        def broken(conn: sqlite3.Connection) -> None:
            conn.execute("ALTER TABLE series ADD COLUMN half TEXT")
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            db.migrate(self.conn, list(db.MIGRATIONS) + [(v + 1, broken)])
        self.assertEqual(db.schema_version(self.conn), v)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(series)")]
        self.assertNotIn("half", cols)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM series").fetchone()[0], 1)


class SettingsTests(TempDB):
    def setUp(self) -> None:
        super().setUp()
        db.migrate(self.conn)
        self.settings = db.Settings(self.conn)

    def test_defaults(self) -> None:
        s = self.settings
        self.assertEqual(s.get("check_interval_hours"), 24)
        self.assertEqual(s.get("run_at_hour"), 4)
        self.assertEqual(s.get("max_searches_per_run"), 25)
        self.assertEqual(s.get("search_delay_seconds"), 20)
        self.assertIs(s.get("require_approval"), True)
        self.assertIs(s.get("search_unknown"), False)
        self.assertEqual(s.get("blocked_qualities"), ["CAM", "TELESYNC", "Unknown"])
        self.assertEqual(s.get("max_size_gb_per_episode"), 8.0)
        self.assertEqual(s.get("dub_format_score"), 100)
        self.assertIs(s.get("notify_new_finds"), True)
        self.assertIs(s.get("notify_run_summary"), False)
        self.assertEqual(s.get("dub_pattern"), db.DEFAULT_DUB_PATTERN)

    def test_round_trip_and_coercion(self) -> None:
        s = self.settings
        s.set_many({"check_interval_hours": "12", "require_approval": False,
                    "must_not_contain": "HEVC, x265 ,", "max_size_gb_per_episode": 4})
        self.assertEqual(s.get("check_interval_hours"), 12)
        self.assertIs(s.get("require_approval"), False)
        self.assertEqual(s.get("must_not_contain"), ["HEVC", "x265"])
        self.assertEqual(s.get("max_size_gb_per_episode"), 4.0)

    def test_invalid_values_name_the_field(self) -> None:
        cases = {
            "check_interval_hours": 0,
            "run_at_hour": 24,
            "require_approval": "maybe",
            "dub_pattern": "(unclosed",
            "discord_webhook_url": "https://example.com/hook",
            "discord_mention": "@everyone",
            "sonarr_url": "sonarr:8989",
            "nonexistent": 1,
        }
        for key, value in cases.items():
            with self.subTest(key=key):
                with self.assertRaises(db.SettingError) as ctx:
                    self.settings.set(key, value)
                self.assertEqual(ctx.exception.field, key)

    def test_set_many_is_all_or_nothing(self) -> None:
        with self.assertRaises(db.SettingError):
            self.settings.set_many({"retry_days": 3, "run_at_hour": 99})
        self.assertEqual(self.settings.get("retry_days"), 7)

    def test_secret_refused_without_encryptor(self) -> None:
        with self.assertRaises(db.SettingError):
            self.settings.set("sonarr_api_key", "abc123")
        self.assertFalse(self.settings.is_set("sonarr_api_key"))

    def test_secret_stored_encrypted_and_hidden(self) -> None:
        s = db.Settings(self.conn, encrypt=lambda v: "ENC:" + v[::-1],
                        decrypt=lambda v: v[4:][::-1])
        s.set("sonarr_api_key", "abc123")
        raw = self.conn.execute(
            "SELECT value, encrypted FROM settings WHERE key='sonarr_api_key'").fetchone()
        self.assertEqual(raw["encrypted"], 1)
        self.assertNotIn("abc123", raw["value"])
        self.assertEqual(s.get("sonarr_api_key"), "abc123")
        public = s.public()
        self.assertEqual(public["sonarr_api_key"], {"set": True})
        self.assertEqual(public["discord_webhook_url"], {"set": False})
        self.assertNotIn("abc123", repr(public))

    def test_state_keys(self) -> None:
        self.assertIsNone(self.settings.get("next_run_at"))
        self.settings.set_state("next_run_at", "2026-12-12T09:00:00+00:00")
        self.assertEqual(self.settings.get("next_run_at"), "2026-12-12T09:00:00+00:00")
        with self.assertRaises(KeyError):
            self.settings.set_state("check_interval_hours", 1)


class ActivityTests(TempDB):
    def test_log_and_prune(self) -> None:
        db.migrate(self.conn)
        db.log_activity(self.conn, "run", "run started")
        old = (datetime.now(timezone.utc) - timedelta(days=91)).isoformat()
        self.conn.execute(
            "INSERT INTO activity (ts, kind, message) VALUES (?, 'run', 'old')", (old,))
        self.assertEqual(db.prune_activity(self.conn), 1)
        msgs = [r["message"] for r in self.conn.execute("SELECT message FROM activity")]
        self.assertEqual(msgs, ["run started"])
        with self.assertRaises(ValueError):
            db.log_activity(self.conn, "bogus", "x")


if __name__ == "__main__":
    unittest.main()
