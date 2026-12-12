"""Auto-watch: all anime, Sonarr tags, and manual unticks that stick."""

from __future__ import annotations

from dubarr import engine
from fakes.fake_sonarr import FakeSonarr
from test_engine import EngineCase
from test_web import ServerCase


class AutoWatchTests(EngineCase):
    def watched(self) -> set[int]:
        return {r[0] for r in self.conn.execute("SELECT sonarr_id FROM series WHERE watched = 1")}

    def refresh(self) -> dict:
        return engine.refresh_series(self.conn, self.settings, self.client(), force=True)

    def test_off_by_default(self) -> None:
        self.assertEqual(self.refresh()["auto_watched"], 0)
        self.assertEqual(self.watched(), set())

    def test_all_anime_including_new_ones(self) -> None:
        self.settings.set("auto_watch_anime", True)
        self.assertEqual(self.refresh()["auto_watched"], 3)
        self.assertEqual(self.watched(), {1, 2, 4})                      # Severance is not anime
        self.fake.state["series"].append({"id": 5, "title": "Black Clover", "seriesType": "standard",
                                          "originalLanguage": {"id": 8, "name": "Japanese"}})
        self.assertEqual(self.refresh()["auto_watched"], 1)              # added to Sonarr later
        self.assertIn(5, self.watched())
        log = [r[0] for r in self.conn.execute("SELECT message FROM activity WHERE kind = 'settings'")]
        self.assertIn("Auto-watch (all anime): started watching Black Clover", log)

    def test_by_tag(self) -> None:
        self.fake.state["tags"] = [{"id": 1, "label": "dub"}, {"id": 2, "label": "other"}]
        self.fake.state["series"][2]["tags"] = [1]                       # Severance
        self.fake.state["series"][1]["tags"] = [2]                       # Spy x Family
        self.settings.set("auto_watch_tags", ["DUB"])                    # case doesn't matter
        self.refresh()
        self.assertEqual(self.watched(), {3})

    def test_untick_by_hand_sticks(self) -> None:
        self.settings.set("auto_watch_anime", True)
        self.refresh()
        engine.set_watched(self.conn, 1, False)
        self.refresh()
        self.assertNotIn(1, self.watched())
        engine.set_watched(self.conn, 1, True)                           # ticking again clears the lock
        engine.set_watched(self.conn, 1, True)
        self.assertIn(1, self.watched())

    def test_untag_does_not_untick(self) -> None:
        self.fake.state["tags"] = [{"id": 1, "label": "dub"}]
        self.fake.state["series"][0]["tags"] = [1]
        self.settings.set("auto_watch_tags", ["dub"])
        self.refresh()
        self.fake.state["series"][0]["tags"] = []
        self.refresh()
        self.assertIn(1, self.watched())                                 # never unticks on its own


class AutoWatchWebTests(ServerCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.ENV = {"SONARR_URL": self.fake.url, "SONARR_API_KEY": "test"}
        super().setUp()

    def tearDown(self) -> None:
        super().tearDown()
        self.fake.stop()

    def test_saving_settings_applies_on_next_list(self) -> None:
        c = self.signed_in()
        c.api("GET", "/api/series")
        c.api("PUT", "/api/settings", {"settings": {"auto_watch_anime": True}})
        series = c.api("GET", "/api/series")[1]["series"]                # refreshes straight away
        self.assertEqual(sorted(s["title"] for s in series if s["watched"]),
                         ["Dungeon Meshi", "Frieren: Beyond Journey's End", "Spy x Family"])
        c.api("POST", "/api/series/2/watch", {"watched": False})
        r = c.api("GET", "/api/series?refresh=1")[1]["series"]
        self.assertEqual(next(s for s in r if s["sonarr_id"] == 2)["watch_locked"], 1)
        self.assertFalse(next(s for s in r if s["sonarr_id"] == 2)["watched"])
