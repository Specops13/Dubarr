"""Series list from Sonarr, settings and Test connection, end to end with the fake Sonarr."""

from __future__ import annotations

import os
import tempfile
import unittest

from dubarr import db, engine
from fakes.fake_sonarr import FakeSonarr
from test_web import ServerCase


class RefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self.tmp.name, "t.db"))
        db.migrate(self.conn)
        self.settings = db.Settings(self.conn, encrypt=lambda v: "E" + v, decrypt=lambda v: v[1:])
        self.settings.set_many({"sonarr_url": self.fake.url, "sonarr_api_key": "test"})
        self.client = engine.make_client(self.settings, retry_delays=())
        self.now = 1_000_000.0

    def tearDown(self) -> None:
        self.fake.stop()
        self.conn.close()
        self.tmp.cleanup()

    def refresh(self, force: bool = False) -> dict | None:
        return engine.refresh_series(self.conn, self.settings, self.client, force, clock=lambda: self.now)

    def test_import_and_fields(self) -> None:
        self.assertEqual(self.refresh(), {"series": 4, "removed": 0, "auto_watched": 0})
        row = self.conn.execute("SELECT * FROM series WHERE sonarr_id = 1").fetchone()
        self.assertEqual((row["title"], row["series_type"], row["original_language"], row["year"],
                          row["episode_file_count"], row["watched"]),
                         ("Frieren: Beyond Journey's End", "anime", "Japanese", 2023, 4, 0))
        self.assertTrue(row["poster_url"].startswith("https://artworks.thetvdb.com/"))
        self.assertIs(self.settings.get("sonarr_reachable"), True)

    def test_at_most_every_5_minutes(self) -> None:
        self.refresh()
        calls = len(self.fake.requests)
        self.now += 299
        self.assertIsNone(self.refresh())
        self.assertEqual(len(self.fake.requests), calls)
        self.assertIsNotNone(self.refresh(force=True))
        self.now += 301
        self.assertIsNotNone(self.refresh())

    def test_keeps_watched_and_marks_removed(self) -> None:
        self.refresh()
        engine.set_watched(self.conn, 1, True)
        engine.set_watched(self.conn, 3, True)
        self.fake.state["series"] = [s for s in self.fake.state["series"] if s["id"] != 3]
        self.fake.state["series"][0]["title"] = "Frieren (renamed)"
        self.assertEqual(self.refresh(force=True), {"series": 3, "removed": 1, "auto_watched": 0})
        rows = {r["sonarr_id"]: r for r in self.conn.execute("SELECT * FROM series")}
        self.assertEqual((rows[1]["title"], rows[1]["watched"]), ("Frieren (renamed)", 1))
        self.assertEqual((rows[3]["removed_from_sonarr"], rows[3]["watched"]), (1, 1))
        self.fake.state["series"].append({"id": 3, "title": "Severance", "seriesType": "standard"})
        self.refresh(force=True)
        self.assertEqual(self.conn.execute("SELECT removed_from_sonarr FROM series WHERE sonarr_id = 3")
                         .fetchone()[0], 0)

    def test_unreachable_marks_state(self) -> None:
        self.fake.fail_next = [500]
        with self.assertRaises(Exception):
            self.refresh()
        self.assertIs(self.settings.get("sonarr_reachable"), False)

    def test_not_set_up(self) -> None:
        self.settings.clear("sonarr_url")
        with self.assertRaisesRegex(Exception, "isn't set up"):
            engine.make_client(self.settings)


class SonarrWebTests(ServerCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.ENV = {"SONARR_URL": self.fake.url, "SONARR_API_KEY": "test"}
        super().setUp()

    def tearDown(self) -> None:
        super().tearDown()
        self.fake.stop()

    def test_settings_hide_secrets(self) -> None:
        c = self.signed_in()
        s = c.api("GET", "/api/settings")[1]["settings"]
        self.assertEqual(s["sonarr_url"], self.fake.url)
        self.assertEqual(s["sonarr_api_key"], {"set": True})
        self.assertNotIn(b'"test"', c.request("GET", "/api/settings")[2])

    def test_save_settings(self) -> None:
        c = self.signed_in()
        status, r = c.api("PUT", "/api/settings", {"settings": {"retry_days": 9, "sonarr_api_key": ""}})
        self.assertEqual((status, r["message"]), (200, "Saved"))
        self.assertEqual(self.ctx.settings.get("sonarr_api_key"), "test")   # blank keeps the secret
        self.assertEqual(self.ctx.settings.get("retry_days"), 9)
        status, r = c.api("PUT", "/api/settings", {"settings": {"run_at_hour": 30}})
        self.assertEqual(status, 400)
        self.assertIn("run_at_hour", r["error"])
        self.assertEqual(c.api("PUT", "/api/settings", {"clear": ["retry_days"]})[0], 400)
        self.assertEqual(c.api("PUT", "/api/settings", {"clear": ["discord_webhook_url"]})[0], 200)
        log = [a["message"] for a in c.api("GET", "/api/activity?kind=settings")[1]["activity"]]
        self.assertTrue(any("changed settings: retry_days" in m for m in log))

    def test_test_connection(self) -> None:
        c = self.signed_in()
        status, r = c.api("POST", "/api/settings/test-sonarr")
        self.assertEqual((status, r["message"]), (200, "Connected to Sonarr 4.0.15.2941"))
        status, r = c.api("POST", "/api/settings/test-sonarr", {"sonarr_api_key": "nope"})
        self.assertEqual((status, r["ok"]), (200, False))
        self.assertIn("API key", r["error"])
        status, r = c.api("POST", "/api/settings/test-sonarr", {"sonarr_url": "sonarr:8989"})
        self.assertIn("http://", r["error"])
        self.assertEqual(self.ctx.settings.get("sonarr_url"), self.fake.url)  # tests never save

    def test_series_list_and_watch(self) -> None:
        c = self.signed_in()
        status, r = c.api("GET", "/api/series")
        self.assertEqual((status, r["warning"]), (200, None))
        self.assertEqual([s["title"] for s in r["series"]],
                         ["Dungeon Meshi", "Frieren: Beyond Journey's End", "Severance", "Spy x Family"])
        self.assertEqual(len(c.api("GET", "/api/series?anime=1")[1]["series"]), 3)
        self.assertEqual([s["sonarr_id"] for s in c.api("GET", "/api/series?q=fri")[1]["series"]], [1])
        self.assertEqual(c.api("GET", "/api/series?q=%25")[1]["series"], [])          # % is literal
        # Anime left as "Standard" in Sonarr still counts as anime when its original language is Japanese.
        self.fake.state["series"].append({"id": 5, "title": "Black Clover", "sortTitle": "black clover",
                                          "seriesType": "standard", "originalLanguage": {"id": 8, "name": "Japanese"},
                                          "year": 2017, "monitored": True})
        self.fake.state["series"].append({"id": 6, "title": "Clover Field", "sortTitle": "clover field",
                                          "seriesType": "standard", "originalLanguage": {"id": 1, "name": "English"}})
        c.api("GET", "/api/series?refresh=1")
        r = c.api("GET", "/api/series?anime=1&q=clover")[1]
        self.assertEqual(([s["title"] for s in r["series"]], r["hidden_by_anime_filter"]), (["Black Clover"], 1))
        self.assertEqual(c.api("GET", "/api/series?anime=1&q=field")[1]["hidden_by_anime_filter"], 1)
        # A watched series always shows, whatever Sonarr calls it.
        c.api("POST", "/api/series/6/watch", {"watched": True})
        r = c.api("GET", "/api/series?anime=1&q=field")[1]
        self.assertEqual(([s["title"] for s in r["series"]], r["hidden_by_anime_filter"]), (["Clover Field"], 0))
        c.api("POST", "/api/series/6/watch", {"watched": False})
        self.assertEqual(c.api("POST", "/api/series/1/watch", {"watched": True})[1]["message"],
                         "Watching Frieren: Beyond Journey's End")
        self.assertEqual(c.api("POST", "/api/series/1/watch", {"watched": "yes"})[0], 400)
        self.assertEqual(c.api("POST", "/api/series/999/watch", {"watched": True})[0], 404)
        self.assertEqual([s["sonarr_id"] for s in c.api("GET", "/api/series?watched=1")[1]["series"]], [1])
        self.assertEqual(self.fake.writes, [])        # browsing never changes Sonarr

    def test_viewer_can_browse_not_change(self) -> None:
        c = self.signed_in()
        c.api("POST", "/api/users", {"username": "v", "password": "temp-password-1", "role": "viewer"})
        v = self.client()
        v.login("v", "temp-password-1")
        self.assertEqual(v.api("GET", "/api/series")[0], 200)
        self.assertEqual(v.api("POST", "/api/series/1/watch", {"watched": True})[0], 403)
        self.assertEqual(v.api("GET", "/api/settings")[0], 403)
        self.assertEqual(v.api("POST", "/api/settings/test-sonarr")[0], 403)

    def test_sonarr_down_still_lists_cached(self) -> None:
        c = self.signed_in()
        c.api("GET", "/api/series")
        self.fake.fail_next = [401]
        r = c.api("GET", "/api/series?refresh=1")[1]
        self.assertEqual(len(r["series"]), 4)
        self.assertIn("API key", r["warning"])


if __name__ == "__main__":
    unittest.main()
