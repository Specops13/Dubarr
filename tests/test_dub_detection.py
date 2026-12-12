"""Real-world dub titles, Sonarr's episode mapping, Search now, saved results and the pattern upgrade."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import timedelta

import app
from dubarr import db
from dubarr.rules import RuleSettings, Target, judge_release
from fakes.fake_sonarr import FakeSonarr
from test_engine import EngineCase
from test_rules import EP5, R, rel
from test_web import ServerCase

DUBS = [
    "Black Clover S02E01 The Battle Begins 1080p CR WEB-DL DUAL AAC2.0 H 264-VARYG",
    "Show.S01E05.1080p.WEB-DL.DUAL.AAC2.0.H.264-VARYG",
    "[ASW] Show - 05 [1080p HEVC x265 10Bit][AAC] (Dual Audio)",
    "Show S01E05 [JA+EN] 1080p", "Show S01E05 1080p BluRay ENG-JPN", "[Dub] Show - 05",
    "Show S01E05 English Dub", "Show S01E05 Dubbed 1080p", "Show 05 Multi-Audio", "Show 05 (JPN/ENG)",
]
NOT_DUBS = [
    "Show 05 [Multi-Subs]", "Show 05 Dual-Subs", "Show 05 Dual Subtitles", "Show S01E05 MULTi 1080p WEB",
    "[Erai-raws] Show - 05 [1080p][Multiple Subtitle]", "[SubsPlease] Show - 05 (1080p)", "Show 05 [Eng Sub]",
]


class PatternTests(unittest.TestCase):
    def test_real_world_dub_titles_pass(self) -> None:
        for title in DUBS:
            with self.subTest(title):
                v = judge_release(rel(title, langs=("Japanese",)), EP5, R)   # Sonarr lists no English
                self.assertTrue(v.ok, v.reason)

    def test_subtitle_titles_are_not_dubs(self) -> None:
        for title in NOT_DUBS:
            with self.subTest(title):
                self.assertFalse(judge_release(rel(title, langs=("Japanese",)), EP5, R).ok)

    def test_legacy_pattern_missed_dual(self) -> None:
        old = RuleSettings(dub_pattern=db.LEGACY_DUB_PATTERNS[0])
        self.assertFalse(judge_release(rel(DUBS[1], langs=("Japanese",)), EP5, old).ok)


class MappingTests(unittest.TestCase):
    T = Target(season_number=2, episode_number=1, absolute_number=52, episode_id=9001,
               current_quality={"quality": {"source": "web", "resolution": 1080}})

    def release(self, **kw: object) -> dict:
        r = rel("[Group] Black Clover - 52 (Dual Audio)", langs=("Japanese",), eps=())
        r.update(seasonNumber=0, absoluteEpisodeNumbers=[], quality={"quality": {"name": "WEBDL-1080p",
                                                                                 "source": "web", "resolution": 1080}})
        r.update(kw)
        return r

    def test_sonarr_mapping_decides(self) -> None:
        self.assertTrue(judge_release(self.release(episodeIds=[9001]), self.T, R).ok)
        self.assertTrue(judge_release(self.release(mappedEpisodeInfo=[{"id": 9001}]), self.T, R).ok)
        wrong = judge_release(self.release(episodeIds=[9002], seasonNumber=2, episodeNumbers=[1]), self.T, R)
        self.assertEqual(wrong.reason, "doesn't include this episode")      # Sonarr says another episode

    def test_without_mapping_falls_back(self) -> None:
        self.assertFalse(judge_release(self.release(), self.T, R).ok)        # nothing to go on
        self.assertTrue(judge_release(self.release(absoluteEpisodeNumbers=[52]), self.T, R).ok)
        # Sonarr sends mappedSeasonNumber as null when unmapped: use seasonNumber.
        self.assertTrue(judge_release(self.release(seasonNumber=2, episodeNumbers=[1], mappedSeasonNumber=None),
                                      self.T, R).ok)

    def test_pack_size_uses_mapping(self) -> None:
        pack = self.release(fullSeason=True, seasonNumber=2, size=40e9, episodeIds=list(range(9001, 9011)))
        self.assertTrue(judge_release(pack, self.T, R).ok)                   # 4 GB per episode


class SearchNowTests(EngineCase):
    def test_user_case_dual_release_found(self) -> None:
        """Your case: the only English release says just 'DUAL' and Sonarr lists Japanese."""
        self.fake.state["releases"]["episode:1003"] = [
            {**self.fake.state["releases"]["episode:1002"][2], "guid": "raw3", "title": "[Raw] Frieren - 03 (BD 1080p)"},
            {**self.fake.state["releases"]["episode:1002"][2], "guid": "varyg3", "episodeIds": [1003],
             "title": "Frieren S01E03 1080p BluRay DUAL AAC2.0 H 264-VARYG", "episodeNumbers": [3]}]
        self.watch(1)
        self.run_now()
        self.assertIn("varyg3", self.grabs())

    def test_search_now_ignores_wait_and_saves_results(self) -> None:
        self.settings.set("require_approval", True)
        self.watch(1)
        self.run_now()
        self.assertEqual(self.ep(1003)["state"], "not_found")
        n = len([r for r in self.fake.requests if "episodeId=1003" in r[1]])
        self.settings.set("max_searches_per_run", 1)
        self.engine.run("manual", 1, [1003])                                  # still inside the 7-day wait
        self.assertEqual(len([r for r in self.fake.requests if "episodeId=1003" in r[1]]), n + 1)
        saved = self.conn.execute("SELECT * FROM search_results WHERE episode_id = 1003").fetchone()
        self.assertEqual((saved["kind"], saved["total"]), ("episode", 1))
        import json
        rows = json.loads(saved["results_json"])
        self.assertEqual((rows[0]["ok"], rows[0]["reason"]), (False, "no sign of English audio (title or languages)"))
        picked = json.loads(self.conn.execute("SELECT results_json FROM search_results WHERE episode_id = 1002")
                            .fetchone()[0])
        self.assertEqual([r["picked"] for r in picked].count(True), 1)
        self.assertTrue(picked[0]["picked"] and picked[0]["title"].endswith("[Dual Audio]"))
        self.assertFalse(picked[-1]["ok"])

    def test_search_now_only_that_episode(self) -> None:
        self.watch(1, 4)
        self.engine.run("manual", 4, [4002])
        searched = [p for _, p in self.fake.requests if "/release?" in p]
        self.assertEqual(searched, ["/api/v3/release?episodeId=4002"])      # no season pack, no others


class WebAndSettingsTests(ServerCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.ENV = {"SONARR_URL": self.fake.url, "SONARR_API_KEY": "test"}
        super().setUp()
        self.ctx.settings.set_many({"search_delay_seconds": 0})
        self.c = self.signed_in()
        self.c.api("GET", "/api/series")
        self.c.api("POST", "/api/series/1/watch", {"watched": True})

    def tearDown(self) -> None:
        super().tearDown()
        self.fake.stop()

    def wait(self) -> None:
        for _ in range(200):
            if not self.c.api("GET", "/api/runs/current")[1]["running"]:
                return
            time.sleep(0.05)

    def test_search_now_and_results(self) -> None:
        self.assertEqual(self.c.api("POST", "/api/episodes/1003/search")[0], 404)   # not checked yet
        self.c.api("POST", "/api/runs", {"series_id": 1})
        self.wait()
        self.assertEqual(self.c.api("POST", "/api/episodes/1003/search")[0], 202)
        self.wait()
        r = self.c.api("GET", "/api/episodes/1003/results")[1]
        self.assertEqual((r["searched"], r["total"]), (True, 1))
        status, r = self.c.api("POST", "/api/episodes/1002/search")             # already pending
        self.assertEqual(status, 409)
        self.assertIn("waiting for approval", r["error"])
        detail = self.c.api("GET", "/api/series/1")[1]["episodes"]
        self.assertEqual({e["episode_number"]: e["has_results"] for e in detail}, {1: 0, 2: 1, 3: 1, 4: 0})
        self.c.api("POST", "/api/users", {"username": "v", "password": "temp-password-1", "role": "viewer"})
        v = self.client()
        v.login("v", "temp-password-1")
        self.assertEqual(v.api("POST", "/api/episodes/1003/search")[0], 403)
        self.assertEqual(v.api("GET", "/api/episodes/1003/results")[0], 200)

    def test_reset_pattern(self) -> None:
        self.c.api("PUT", "/api/settings", {"settings": {"dub_pattern": r"\bdub\b"}})
        status, _ = self.c.api("PUT", "/api/settings", {"settings": {"run_at_hour": 99}, "reset": ["dub_pattern"]})
        self.assertEqual(status, 400)
        self.assertEqual(self.ctx.settings.get("dub_pattern"), r"\bdub\b")       # nothing applied
        r = self.c.api("PUT", "/api/settings", {"reset": ["dub_pattern"]})[1]
        self.assertEqual(r["settings"]["dub_pattern"], db.DEFAULT_DUB_PATTERN)
        self.assertEqual(self.c.api("PUT", "/api/settings", {"reset": ["sonarr_api_key"]})[0], 400)


class UpgradeTests(unittest.TestCase):
    def test_saved_old_default_is_upgraded_custom_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(os.path.join(tmp, "t.db"))
            db.migrate(conn)
            s = db.Settings(conn)
            s.set("dub_pattern", db.LEGACY_DUB_PATTERNS[0])
            app.upgrade_settings(s)
            self.assertEqual(s.get("dub_pattern"), db.DEFAULT_DUB_PATTERN)
            s.set("dub_pattern", r"\bmy-own\b")
            app.upgrade_settings(s)
            self.assertEqual(s.get("dub_pattern"), r"\bmy-own\b")
            conn.close()


if __name__ == "__main__":
    unittest.main()
