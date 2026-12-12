"""Unmonitored episodes, the season-pack expiry fix, and Sonarr health on the dashboard."""

from __future__ import annotations

import time
from datetime import timedelta

from fakes.fake_sonarr import FakeSonarr
from test_engine import EngineCase
from test_web import ServerCase


class UnmonitoredTests(EngineCase):
    def ep_state(self, eid: int) -> str:
        return self.ep(eid)["state"]

    def set_monitored(self, eid: int, value: bool) -> None:
        for e in self.fake.state["episodes"]["1"]:
            if e["id"] == eid:
                e["monitored"] = value

    def test_unmonitored_episode_is_not_searched(self) -> None:
        self.set_monitored(1002, False)
        self.watch(1)
        run = self.run_now()
        self.assertEqual(self.ep_state(1002), "unmonitored")
        self.assertEqual(run["candidates"], 1)                    # only E03
        self.assertEqual(self.grabs(), [])
        self.set_monitored(1002, True)                            # monitored again in Sonarr
        self.run_now()
        self.assertEqual(self.grabs(), ["guid-1002-dual"])

    def test_unmonitored_series(self) -> None:
        self.fake.state["series"][0]["monitored"] = False
        self.settings.set_state("series_refreshed_at", 0)
        self.watch(1)
        self.assertEqual(self.run_now()["candidates"], 0)
        self.assertEqual({self.ep_state(i) for i in (1002, 1003)}, {"unmonitored"})
        self.assertEqual(self.ep_state(1001), "ok")               # English files stay ok

    def test_setting_off_searches_everything(self) -> None:
        self.settings.set("skip_unmonitored", False)
        self.set_monitored(1002, False)
        self.watch(1)
        self.run_now()
        self.assertEqual(self.grabs(), ["guid-1002-dual"])

    def test_pending_find_expires_when_unmonitored(self) -> None:
        self.settings.set("require_approval", True)
        self.watch(1)
        self.run_now()
        self.set_monitored(1002, False)
        self.run_now()
        f = next(f for f in self.finds() if f["episode_id"] == 1002)
        self.assertEqual((f["status"], f["error"]), ("expired", "not monitored in Sonarr"))

    def test_grab_in_progress_is_left_alone(self) -> None:
        self.watch(1)
        self.run_now()                                            # grabbed (approval off)
        self.set_monitored(1002, False)
        self.run_now()
        self.assertEqual(self.ep_state(1002), "grabbed")


class SeasonPackExpiryTests(EngineCase):
    def test_other_episodes_return_to_search(self) -> None:
        """Before the fix, a pack's other episodes stayed 'pending' forever."""
        self.settings.set("require_approval", True)
        self.watch(4)
        self.run_now()
        pack = next(f for f in self.finds() if f["full_season"])
        self.assertEqual({self.ep(i)["state"] for i in (4001, 4002, 4003)}, {"pending"})
        # E01 (the pack's first episode) gets English audio from somewhere else.
        self.fake.state["episodefiles"]["4"][0]["mediaInfo"]["audioLanguages"] = "jpn/eng"
        self.run_now()
        f = next(f for f in self.finds() if f["id"] == pack["id"])
        self.assertEqual((f["status"], f["error"]), ("expired", "the file has English audio now"))
        self.assertEqual(self.ep(4001)["state"], "ok")
        # E02 and E03 must be searchable again, not stuck as pending with no find.
        self.assertNotIn("pending", {self.ep(4002)["state"], self.ep(4003)["state"]})
        stuck = self.conn.execute(
            "SELECT COUNT(*) FROM episodes e WHERE e.state = 'pending' AND NOT EXISTS ("
            "SELECT 1 FROM finds f WHERE f.status = 'pending' AND f.episode_ids_json LIKE '%' || e.sonarr_episode_id || '%')"
        ).fetchone()[0]
        self.assertEqual(stuck, 0)


class HealthTests(EngineCase):
    def test_health_cached_and_filtered(self) -> None:
        self.fake.state["health"] = [
            {"source": "IndexerStatusCheck", "type": "warning", "message": "Indexers unavailable: Nyaa",
             "wikiUrl": "https://wiki.servarr.com/sonarr/system#indexers-are-unavailable"},
            {"source": "UpdateCheck", "type": "notice", "message": "New update"},
            {"source": "DownloadClientCheck", "type": "error", "message": "Unable to reach qBittorrent"}]
        items = self.engine.refresh_health()
        self.assertEqual([i["type"] for i in items], ["warning", "error"])
        calls = len(self.fake.requests)
        self.assertIsNone(self.engine.refresh_health())          # cached for 5 minutes
        self.assertEqual(len(self.fake.requests), calls)
        self.now += timedelta(minutes=6)
        self.fake.state["health"] = []
        self.assertEqual(self.engine.refresh_health(), [])

    def test_sonarr_down_keeps_last_known(self) -> None:
        self.fake.state["health"] = [{"type": "error", "message": "x", "source": "s"}]
        self.engine.refresh_health()
        self.now += timedelta(minutes=6)
        self.fake.fail_next = ["drop"]
        self.assertIsNone(self.engine.refresh_health())
        self.assertEqual(len(self.settings.get("sonarr_health")["items"]), 1)


class HealthWebTests(ServerCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.ENV = {"SONARR_URL": self.fake.url, "SONARR_API_KEY": "test"}
        super().setUp()

    def tearDown(self) -> None:
        super().tearDown()
        self.fake.stop()

    def test_dashboard_shows_health(self) -> None:
        self.fake.state["health"] = [{"source": "s", "type": "error", "message": "Unable to reach qBittorrent",
                                      "wikiUrl": "https://wiki.servarr.com/x"},
                                     {"source": "s2", "type": "warning", "message": "bad", "wikiUrl": "javascript:alert(1)"}]
        self.ctx.engine.refresh_health(force=True)
        c = self.signed_in()
        w = [x for x in c.api("GET", "/api/status")[1]["warnings"] if x["kind"] == "health"]
        self.assertEqual([(x["message"], x["wiki"]) for x in w],
                         [("Sonarr error: Unable to reach qBittorrent", "https://wiki.servarr.com/x"),
                          ("Sonarr warning: bad", "")])                     # only https links
