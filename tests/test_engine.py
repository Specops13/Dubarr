"""Engine tests against the fake Sonarr: runs, finds, grabs, approvals, tracking, scheduling."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dubarr import db, engine
from dubarr.engine import Engine, RunBusy, next_run_time
from dubarr.sonarr import SonarrClient
from fakes.fake_sonarr import FakeSonarr, finish_download, queue_item

T0 = datetime(2026, 12, 11, 23, 0, tzinfo=timezone.utc)


class EngineCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.tmp = tempfile.TemporaryDirectory()
        self.database = db.Database(os.path.join(self.tmp.name, "t.db"))
        db.migrate(self.database.conn())
        self.settings = db.Settings(self.database, encrypt=lambda v: "E" + v, decrypt=lambda v: v[1:])
        self.settings.set_many({"sonarr_url": self.fake.url, "sonarr_api_key": "test",
                                "search_delay_seconds": 0, "require_approval": False})
        self.now = T0
        self.sleeps: list[float] = []
        self.events: list[tuple[str, dict]] = []
        self.engine = Engine(self.database, self.settings,
                             client_factory=lambda: SonarrClient(self.fake.url, "test", retry_delays=()),
                             notify=lambda e, d: self.events.append((e, d)),
                             clock=lambda: self.now, sleep=lambda s: self.sleeps.append(s) or True)
        self.conn = self.database.conn()
        engine.refresh_series(self.conn, self.settings, self.client(), force=True)

    def tearDown(self) -> None:
        self.fake.stop()
        self.database.close()
        self.tmp.cleanup()

    def client(self) -> SonarrClient:
        return SonarrClient(self.fake.url, "test", retry_delays=())

    def watch(self, *ids: int) -> None:
        for i in ids:
            engine.set_watched(self.conn, i, True)

    def ep(self, episode_id: int) -> dict:
        return dict(self.conn.execute("SELECT * FROM episodes WHERE sonarr_episode_id = ?",
                                      (episode_id,)).fetchone())

    def finds(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM finds ORDER BY id")]

    def grabs(self) -> list[str]:
        return [w["body"]["guid"] for w in self.fake.writes if w["path"] == "/api/v3/release"]

    def run_now(self, series_id: int | None = None) -> dict:
        run_id = self.engine.run("manual", series_id)
        return dict(self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone())


class RunTests(EngineCase):
    def test_auto_grab_run(self) -> None:
        self.watch(1, 4)
        run = self.run_now()
        # Dungeon Meshi: 3 episodes without English -> one season pack search and grab.
        # Frieren: E02 gets the dual-audio BD, E03 has only a raw, E04 is unknown (not searched).
        self.assertEqual(sorted(self.grabs()), ["guid-1002-dual", "guid-dm-s1-dual"])
        self.assertEqual((run["series_checked"], run["files_checked"], run["candidates"], run["searches"],
                          run["finds"], run["grabs"], run["errors"]), (2, 7, 5, 3, 2, 2, 0))
        self.assertEqual(self.ep(1001)["state"], "ok")
        self.assertEqual((self.ep(1002)["state"], self.ep(1002)["audio_class"]), ("grabbed", "no_english"))
        e3 = self.ep(1003)
        self.assertEqual((e3["state"], e3["search_count"]), ("not_found", 1))
        self.assertEqual(e3["next_search_after"], (T0 + timedelta(days=7)).isoformat())
        self.assertIn("no sign of English audio", e3["last_error"])
        self.assertEqual((self.ep(1004)["state"], self.ep(1004)["audio_class"]), ("ok", "unknown"))
        self.assertEqual({self.ep(i)["state"] for i in (4001, 4002, 4003)}, {"grabbed"})
        pack = next(f for f in self.finds() if f["full_season"])
        self.assertEqual((pack["episode_ids_json"], pack["season_number"]), ("[4001, 4002, 4003]", 1))
        dual = next(f for f in self.finds() if f["guid"] == "guid-1002-dual")
        self.assertIn("title: Dual Audio", dual["reason"])
        series = dict(self.conn.execute("SELECT * FROM series WHERE sonarr_id = 1").fetchone())
        self.assertEqual((series["english_files"], series["missing_english_files"], series["unknown_files"]), (1, 2, 1))
        # Only the two grabs were written to Sonarr. Each names the series, and the
        # single-episode grab also the episode (the pack lets Sonarr map its episodes).
        self.assertEqual([w["path"] for w in self.fake.writes], ["/api/v3/release"] * 2)
        bodies = {w["body"]["guid"]: w["body"] for w in self.fake.writes}
        self.assertEqual(bodies["guid-1002-dual"], {"guid": "guid-1002-dual", "indexerId": 1,
                                                    "seriesId": 1, "episodeId": 1002})
        self.assertNotIn("episodeId", bodies["guid-dm-s1-dual"])
        self.assertIn("seriesId", bodies["guid-dm-s1-dual"])
        self.assertEqual([e for e, _ in self.events].count("grab"), 2)

    def test_second_run_respects_cooldowns(self) -> None:
        self.watch(1)
        self.run_now()
        searches = len([r for r in self.fake.requests if "/release?" in r[1]])
        run = self.run_now()
        self.assertEqual((run["candidates"], run["searches"]), (0, 0))
        self.assertEqual(len([r for r in self.fake.requests if "/release?" in r[1]]), searches)
        self.now += timedelta(days=7, minutes=1)
        self.assertEqual(self.run_now()["searches"], 1)        # E03 again after a week

    def test_search_unknown_setting(self) -> None:
        self.settings.set("search_unknown", True)
        self.watch(1)
        self.assertEqual(self.run_now()["candidates"], 3)

    def test_search_limit_and_delay(self) -> None:
        self.settings.set_many({"max_searches_per_run": 1, "search_delay_seconds": 20,
                                "season_pack_threshold": 10})
        self.watch(1, 4)
        run = self.run_now()
        self.assertEqual((run["candidates"], run["searches"]), (5, 1))
        self.assertEqual(self.sleeps, [])                     # no pause before the first search
        self.settings.set("max_searches_per_run", 3)
        run = self.run_now()
        self.assertEqual(run["searches"], 3)
        self.assertEqual(self.sleeps, [20, 20])

    def test_one_series_check_now(self) -> None:
        self.watch(1, 4)
        run = self.run_now(series_id=4)
        self.assertEqual((run["series_checked"], run["series_id"]), (1, 4))
        self.assertEqual(self.grabs(), ["guid-dm-s1-dual"])

    def test_single_run_lock(self) -> None:
        self.engine._run_lock.acquire()
        with self.assertRaises(RunBusy):
            self.engine.run()
        with self.assertRaises(RunBusy):
            self.engine.start_run()
        self.engine._run_lock.release()

    def test_backoff(self) -> None:
        self.watch(1)
        self.run_now()
        self.conn.execute("UPDATE episodes SET search_count = 10, next_search_after = NULL WHERE sonarr_episode_id = 1003")
        self.run_now()
        self.assertEqual(self.ep(1003)["next_search_after"], (T0 + timedelta(days=14)).isoformat())
        self.conn.execute("UPDATE episodes SET search_count = 20, next_search_after = NULL WHERE sonarr_episode_id = 1003")
        self.run_now()
        self.assertEqual(self.ep(1003)["next_search_after"], (T0 + timedelta(days=60)).isoformat())

    def test_sonarr_down(self) -> None:
        self.watch(1)
        self.fake.fail_next = ["drop"]
        self.settings.set_state("series_refreshed_at", 0)
        run = self.run_now()
        self.assertTrue(run["summary"].startswith("Stopped:"))
        self.assertEqual([d for e, d in self.events if e == "sonarr_status"][0]["up"], False)
        self.run_now()
        self.assertEqual(len([e for e, _ in self.events if e == "sonarr_status"]), 2)   # down once, back once

    def test_rejected_by_sonarr_waits_for_approval(self) -> None:
        for r in self.fake.state["releases"]["episode:1002"]:
            r["rejected"], r["rejections"] = True, ["Not an upgrade for existing episode file(s)"]
        self.watch(1)
        self.run_now()
        f = next(f for f in self.finds() if f["episode_id"] == 1002)
        self.assertEqual(f["status"], "pending")
        self.assertIn("Not an upgrade", f["sonarr_rejections_json"])
        self.assertEqual(self.grabs(), [])

    def test_file_with_english_now_expires_pending(self) -> None:
        self.settings.set("require_approval", True)
        self.watch(1)
        self.run_now()
        self.fake.state["episodefiles"]["1"][1]["mediaInfo"]["audioLanguages"] = "jpn/eng"
        self.run_now()
        f = next(f for f in self.finds() if f["episode_id"] == 1002)
        self.assertEqual(f["status"], "expired")
        self.assertEqual(self.ep(1002)["state"], "ok")


class ApprovalTests(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.settings.set("require_approval", True)
        self.watch(1)
        self.run_now()
        self.find = next(f for f in self.finds() if f["episode_id"] == 1002)

    def test_pending_then_approve(self) -> None:
        self.assertEqual((self.find["status"], self.ep(1002)["state"]), ("pending", "pending"))
        self.assertEqual(self.grabs(), [])
        self.assertEqual([e for e, _ in self.events].count("new_finds"), 1)
        self.engine.approve(self.find["id"], "admin")
        self.assertEqual(self.engine.process_approval(self.find["id"], self.client()), "grabbed")
        self.assertEqual(self.grabs(), ["guid-1002-dual"])
        self.assertEqual(self.ep(1002)["state"], "grabbed")
        with self.assertRaises(ValueError):
            self.engine.approve(self.find["id"], "admin")

    def test_stale_find_searches_again(self) -> None:
        self.now += timedelta(minutes=26)
        self.fake.state["releases"]["episode:1002"][0]["guid"] = "guid-1002-dual-v2"
        self.engine.approve(self.find["id"], "admin")
        self.assertEqual(self.engine.process_approval(self.find["id"], self.client()), "grabbed")
        self.assertEqual(self.grabs(), ["guid-1002-dual-v2"])

    def test_stale_find_gone(self) -> None:
        self.now += timedelta(minutes=26)
        self.fake.state["releases"]["episode:1002"] = self.fake.state["releases"]["episode:1002"][1:]
        self.engine.approve(self.find["id"], "admin")
        self.assertEqual(self.engine.process_approval(self.find["id"], self.client()), "expired")
        self.assertEqual((self.ep(1002)["state"], self.grabs()), ("candidate", []))

    def test_reject_never_offered_again(self) -> None:
        self.engine.reject(self.find["id"], "admin")
        self.assertEqual(self.ep(1002)["state"], "candidate")
        self.run_now()
        # The dual-audio guid is skipped; the 720p dub is lower quality than the BD file.
        self.assertEqual(self.ep(1002)["state"], "not_found")
        self.assertEqual(len([f for f in self.finds() if f["episode_id"] == 1002]), 1)

    def test_skip_and_unskip(self) -> None:
        self.engine.skip_episodes([1002, 1003], "admin")
        self.assertEqual(self.finds()[0]["status"], "expired")
        self.assertEqual({self.ep(1002)["state"], self.ep(1003)["state"]}, {"skipped"})
        self.now += timedelta(days=8)
        self.assertEqual(self.run_now()["candidates"], 0)
        self.engine.skip_episodes([1002], "admin", skip=False)
        self.assertEqual(self.ep(1002)["state"], "candidate")

    def test_pending_expiry(self) -> None:
        self.now += timedelta(days=14, minutes=1)
        self.assertEqual(self.engine.expire_pending(), 1)
        self.assertEqual((self.finds()[0]["status"], self.ep(1002)["state"]), ("expired", "candidate"))

    def test_retry(self) -> None:
        self.assertTrue(self.engine.retry_episode(1003))
        self.assertEqual(self.ep(1003)["next_search_after"], None)
        self.assertFalse(self.engine.retry_episode(1001))


class TrackerTests(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.watch(1)
        self.run_now()
        self.find = next(f for f in self.finds() if f["episode_id"] == 1002)
        self.dl = self.fake.grabbed[0]["downloadId"]

    def status(self) -> str:
        return self.conn.execute("SELECT status FROM finds WHERE id = ?", (self.find["id"],)).fetchone()[0]

    def test_downloading_then_imported(self) -> None:
        queue_item(self.fake, self.dl, 1)
        self.assertEqual(self.engine.track(self.client()), 1)
        self.assertEqual((self.status(), self.ep(1002)["state"]), ("importing", "importing"))
        self.assertEqual(self.conn.execute("SELECT download_id FROM finds WHERE id = ?",
                                           (self.find["id"],)).fetchone()[0], self.dl)
        finish_download(self.fake, self.dl)
        self.engine.track(self.client())
        self.assertEqual((self.status(), self.ep(1002)["state"]), ("imported", "upgraded"))
        self.assertIn("imported", [e for e, _ in self.events])
        # Next run reads the new file: English now, so it stays upgraded.
        self.fake.state["episodefiles"]["1"][1]["mediaInfo"]["audioLanguages"] = "jpn/eng"
        self.run_now()
        self.assertEqual(self.ep(1002)["state"], "upgraded")

    def test_import_blocked(self) -> None:
        queue_item(self.fake, self.dl, 1, state="importPending", status="warning",
                   messages=("Not an upgrade for existing episode file(s)",))
        self.engine.track(self.client())
        f = next(f for f in self.finds() if f["id"] == self.find["id"])
        self.assertEqual(f["status"], "import_blocked")
        self.assertIn("Not an upgrade", f["error"])
        self.assertEqual(self.ep(1002)["state"], "import_blocked")
        blocked = [d for e, d in self.events if e == "import_blocked"]
        self.assertEqual(len(blocked), 1)
        self.engine.track(self.client())                     # no repeat alert
        self.assertEqual(len([e for e, _ in self.events if e == "import_blocked"]), 1)
        self.now += timedelta(hours=72)                      # never times out while blocked
        self.engine.track(self.client())
        self.assertEqual(self.status(), "import_blocked")

    def test_failed_download_never_picked_again(self) -> None:
        finish_download(self.fake, self.dl, "downloadFailed", "Download client said no")
        self.engine.track(self.client())
        f = next(f for f in self.finds() if f["id"] == self.find["id"])
        self.assertEqual((f["status"], f["error"]), ("failed", "Download client said no"))
        self.assertEqual(self.ep(1002)["state"], "failed")
        self.assertEqual(self.run_now()["searches"], 0)       # waits a day
        self.now += timedelta(days=1, minutes=1)
        self.run_now()
        self.assertEqual(self.grabs(), ["guid-1002-dual"])    # not grabbed a second time
        self.assertEqual(self.ep(1002)["state"], "not_found")

    def test_gives_up_after_48_hours(self) -> None:
        self.fake.state["history"] = []                      # Sonarr lost track of it
        self.now += timedelta(hours=47)
        self.engine.track(self.client())
        self.assertEqual(self.status(), "grabbed")
        self.now += timedelta(hours=2)
        self.engine.track(self.client())
        f = next(f for f in self.finds() if f["id"] == self.find["id"])
        self.assertEqual((f["status"], f["error"]), ("failed", "no import within 48 h"))

    def test_season_pack_tracks_all_episodes(self) -> None:
        self.watch(4)
        self.run_now(series_id=4)
        dl = self.fake.grabbed[-1]["downloadId"]
        finish_download(self.fake, dl)
        self.engine.track(self.client())
        self.assertEqual({self.ep(i)["state"] for i in (4001, 4002, 4003)}, {"upgraded"})


class ScheduleTests(unittest.TestCase):
    NY = ZoneInfo("America/New_York")

    def test_daily_at_hour(self) -> None:
        now = datetime(2026, 12, 11, 23, 0, tzinfo=timezone.utc)          # 18:00 in New York
        self.assertEqual(next_run_time(now, None, 24, 4, self.NY), datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc))
        early = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)         # 03:00 in New York
        self.assertEqual(next_run_time(early, None, 24, 4, self.NY), datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc))
        last = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
        self.assertEqual(next_run_time(last + timedelta(minutes=5), last, 48, 4, self.NY),
                         datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc))

    def test_daylight_saving(self) -> None:
        summer = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(next_run_time(summer, None, 24, 4, self.NY), datetime(2026, 7, 2, 8, 0, tzinfo=timezone.utc))

    def test_hourly_intervals(self) -> None:
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(next_run_time(now, None, 6, 4, self.NY), now + timedelta(hours=6))
        last = now - timedelta(hours=2)
        self.assertEqual(next_run_time(now, last, 6, 4, self.NY), last + timedelta(hours=6))
        self.assertEqual(next_run_time(now, now - timedelta(hours=9), 6, 4, self.NY), now)

    def test_tick_starts_due_run(self) -> None:
        case = EngineCase("run")
        case.setUp()
        try:
            case.engine.reschedule()
            due = engine.parse(case.settings.get("next_run_at"))
            case.engine.tick()
            self.assertEqual(case.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)
            case.now = due + timedelta(seconds=1)
            case.engine.tick()
            runs = case.conn.execute("SELECT trigger FROM runs").fetchall()
            self.assertEqual([r[0] for r in runs], ["schedule"])
            self.assertGreater(engine.parse(case.settings.get("next_run_at")), case.now)
        finally:
            case.tearDown()


if __name__ == "__main__":
    unittest.main()
