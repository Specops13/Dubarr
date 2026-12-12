"""Check now, the approval queue, history and series detail through the web API."""

from __future__ import annotations

import time

from fakes.fake_sonarr import FakeSonarr
from test_web import Client, ServerCase


class FlowTests(ServerCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.ENV = {"SONARR_URL": self.fake.url, "SONARR_API_KEY": "test"}
        super().setUp()
        self.ctx.settings.set("search_delay_seconds", 0)
        self.admin = self.signed_in()
        self.admin.api("GET", "/api/series")
        for sid in (1, 4):
            self.admin.api("POST", f"/api/series/{sid}/watch", {"watched": True})

    def tearDown(self) -> None:
        super().tearDown()
        self.fake.stop()

    def check_now(self, c: Client | None = None, series_id: int | None = None) -> dict:
        c = c or self.admin
        status, r = c.api("POST", "/api/runs", {"series_id": series_id})
        self.assertEqual(status, 202, r)
        for _ in range(200):
            cur = c.api("GET", "/api/runs/current")[1]
            if not cur["running"]:
                return cur["progress"]
            time.sleep(0.05)
        self.fail("run didn't finish")

    def test_check_now_then_approve(self) -> None:
        progress = self.check_now()
        self.assertEqual((progress["finds"], progress["grabs"], progress["phase"]), (2, 0, "done"))
        pending = self.admin.api("GET", "/api/finds?status=pending")[1]["finds"]
        self.assertEqual(sorted(f["label"] for f in pending),
                         ["Dungeon Meshi season 1 (3 episodes)", "Frieren: Beyond Journey's End S01E02"])
        frieren = next(f for f in pending if "Frieren" in f["label"])
        self.assertEqual(frieren["episodes"][0]["audio"], "jpn")
        self.assertEqual(frieren["episodes"][0]["quality"], "Bluray-1080p")
        self.assertIn("English", frieren["languages"])
        self.assertNotIn("guid", frieren)
        status = self.admin.api("GET", "/api/status")[1]
        self.assertEqual((status["pending"], status["watched_series"], status["missing_english"]), (2, 2, 5))
        self.assertIsNotNone(status["last_run"])
        # Approve: queued for the worker, which grabs it.
        self.assertEqual(self.admin.api("POST", f"/api/finds/{frieren['id']}/approve")[0], 200)
        self.assertEqual(self.ctx.engine.process_approval(frieren["id"]), "grabbed")
        self.assertEqual([w["body"]["guid"] for w in self.fake.writes], ["guid-1002-dual"])
        history = self.admin.api("GET", "/api/finds?status=history")[1]["finds"]
        self.assertEqual([(h["label"], h["status"]) for h in history],
                         [("Frieren: Beyond Journey's End S01E02", "grabbed")])
        self.assertEqual(self.admin.api("POST", f"/api/finds/{frieren['id']}/approve")[0], 409)

    def test_busy_and_viewer(self) -> None:
        self.fake.delay = 0.3
        self.assertEqual(self.admin.api("POST", "/api/runs", {"series_id": None})[0], 202)
        status, r = self.admin.api("POST", "/api/runs", {"series_id": None})
        self.assertEqual((status, r["error"]), (409, "A check is already running"))
        self.assertTrue(self.admin.api("GET", "/api/runs/current")[1]["running"])
        self.admin.api("POST", "/api/users", {"username": "v", "password": "temp-password-1", "role": "viewer"})
        v = self.client()
        v.login("v", "temp-password-1")
        self.assertEqual(v.api("POST", "/api/runs", {"series_id": None})[0], 403)
        self.assertEqual(v.api("GET", "/api/runs/current")[0], 200)
        self.fake.delay = 0
        while self.admin.api("GET", "/api/runs/current")[1]["running"]:
            time.sleep(0.05)
        f = v.api("GET", "/api/finds?status=pending")[1]["finds"][0]
        self.assertEqual(v.api("POST", f"/api/finds/{f['id']}/approve")[0], 403)
        self.assertEqual(v.api("POST", f"/api/episodes/1003/skip")[0], 403)

    def test_bulk_and_reject(self) -> None:
        self.check_now()
        ids = [f["id"] for f in self.admin.api("GET", "/api/finds?status=pending")[1]["finds"]]
        r = self.admin.api("POST", "/api/finds/bulk", {"action": "reject", "ids": ids[:1]})[1]
        self.assertEqual(r["done"], 1)
        r = self.admin.api("POST", "/api/finds/bulk", {"action": "approve", "all": True})[1]
        self.assertEqual((r["done"], r["skipped"]), (1, []))
        self.assertEqual(self.admin.api("POST", "/api/finds/bulk", {"action": "delete"})[0], 400)

    def test_sonarr_rejected_needs_grab_anyway(self) -> None:
        for rel in self.fake.state["releases"]["episode:1002"]:
            rel["rejected"], rel["rejections"] = True, ["Not an upgrade for existing episode file(s)"]
        self.check_now(series_id=1)
        f = self.admin.api("GET", "/api/finds?status=pending")[1]["finds"][0]
        self.assertEqual(f["sonarr_rejections"], ["Not an upgrade for existing episode file(s)"])
        status, r = self.admin.api("POST", f"/api/finds/{f['id']}/approve")
        self.assertEqual(status, 409)
        self.assertIn("Grab anyway", r["error"])
        r = self.admin.api("POST", "/api/finds/bulk", {"action": "approve", "all": True})[1]
        self.assertEqual((r["done"], len(r["skipped"])), (0, 1))

    def test_series_detail_and_episode_actions(self) -> None:
        self.check_now(series_id=1)
        d = self.admin.api("GET", "/api/series/1")[1]
        states = {e["episode_number"]: (e["audio_class"], e["state"]) for e in d["episodes"]}
        self.assertEqual(states, {1: ("english", "ok"), 2: ("no_english", "pending"),
                                  3: ("no_english", "not_found"), 4: ("unknown", "ok")})
        self.assertEqual(self.admin.api("POST", "/api/episodes/1003/retry")[0], 200)
        self.assertEqual(self.admin.api("POST", "/api/episodes/1001/retry")[0], 409)
        self.assertEqual(self.admin.api("POST", "/api/episodes/1003/skip")[1]["message"], "Skipped")
        self.assertEqual(self.admin.api("POST", "/api/episodes/1003/unskip")[1]["message"], "Unskipped")
        r = self.admin.api("POST", "/api/series/1/skip-season", {"season": 1, "skip": True})[1]
        self.assertEqual(r["message"], "Skipped 4 episodes")
        self.assertEqual(self.admin.api("GET", "/api/finds?status=pending")[1]["finds"], [])
        self.assertEqual(self.admin.api("GET", "/api/series/99")[0], 404)
        self.assertEqual(self.admin.api("POST", "/api/series/1/rescan")[0], 200)
        self.assertEqual(self.fake.writes[-1]["body"], {"name": "RescanSeries", "seriesId": 1})

    def test_schedule_follows_settings(self) -> None:
        self.admin.api("PUT", "/api/settings", {"settings": {"check_interval_hours": 6}})
        self.assertIsNotNone(self.admin.api("GET", "/api/status")[1]["next_run_at"])
