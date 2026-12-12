"""Sonarr client tests against the fake Sonarr: retries, errors, key handling, write gate."""

from __future__ import annotations

import socket
import unittest

from dubarr import sonarr
from dubarr.sonarr import ConfirmedWrite, SonarrClient, SonarrError
from fakes.fake_sonarr import FakeSonarr


class ClientCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.sleeps: list[float] = []
        self.client = SonarrClient(self.fake.url, self.fake.api_key, sleep=self.sleeps.append)

    def tearDown(self) -> None:
        self.fake.stop()


class NotFoundMessageTests(ClientCase):
    def test_bare_404_points_at_the_url(self) -> None:
        with self.assertRaises(SonarrError) as ctx:
            self.client.request("GET", "/no-such-route")
        self.assertIn("Check the URL", ctx.exception.message)

    def test_404_with_sonarr_reason_shows_the_reason(self) -> None:
        with self.assertRaises(SonarrError) as ctx:
            self.client.grab("no-such-guid", 1)
        self.assertEqual(ctx.exception.message, "Sonarr answered 404: Couldn't find requested release "
                                                 "in cache, try searching again")


class ReadTests(ClientCase):
    def test_status_and_reads(self) -> None:
        st = self.client.system_status()
        self.assertEqual((st.app_name, st.version), ("Sonarr", "4.0.15.2941"))
        self.assertEqual(len(self.client.series()), 4)
        files = self.client.episode_files(1)
        self.assertEqual([f["mediaInfo"]["audioLanguages"] if f["mediaInfo"] else None for f in files],
                         ["jpn/eng", "jpn", "Japanese", ""])
        self.assertEqual(len(self.client.episodes(1)), 5)
        self.assertEqual(len(self.client.episode_releases(1002)), 4)
        self.assertEqual(len(self.client.season_releases(4, 1)), 1)
        self.assertEqual(self.client.history(1002), [])
        self.assertEqual(self.client.queue(1), [])
        self.assertEqual(self.client.quality_profile(1)["name"], "Remux-1080p - Anime")
        self.assertEqual(len(self.client.custom_formats()), 2)
        self.assertEqual({s["implementation"] for s in self.client.custom_format_schema()},
                         {"LanguageSpecification", "ReleaseTitleSpecification"})
        self.assertIn("English", [l["name"] for l in self.client.languages()])
        self.assertEqual(self.fake.writes, [])

    def test_query_strings(self) -> None:
        self.client.queue(7)
        self.client.history(1002)
        paths = [p for _, p in self.fake.requests]
        self.assertIn("/api/v3/queue?seriesIds=7&includeEpisode=true&pageSize=200", paths)
        self.assertIn("/api/v3/history?episodeId=1002&sortKey=date&sortDirection=descending&pageSize=50", paths)

    def test_url_rules(self) -> None:
        self.assertEqual(sonarr.normalize_url(" http://sonarr:8989/ "), "http://sonarr:8989")
        self.assertEqual(sonarr.normalize_url("https://h/sonarr"), "https://h/sonarr")
        for bad in ("", "sonarr:8989", "ftp://h", "http://", "http://h/?x=1"):
            with self.assertRaises(SonarrError):
                sonarr.normalize_url(bad)
        with self.assertRaises(SonarrError):
            SonarrClient("http://h", "")


class RetryTests(ClientCase):
    def test_retries_5xx_with_backoff(self) -> None:
        self.fake.fail_next = [500, 503]
        self.assertEqual(self.client.system_status().version, "4.0.15.2941")
        self.assertEqual(self.sleeps, [2, 8])

    def test_gives_up_after_three_retries(self) -> None:
        self.fake.fail_next = [500, 502, 503, 504]
        with self.assertRaises(SonarrError) as ctx:
            self.client.series()
        self.assertEqual(ctx.exception.status, 504)
        self.assertEqual(self.sleeps, [2, 8, 30])
        self.assertEqual(len(self.fake.requests), 4)

    def test_no_retry_on_4xx(self) -> None:
        self.fake.fail_next = [400]
        with self.assertRaises(SonarrError) as ctx:
            self.client.series()
        self.assertEqual((ctx.exception.status, self.sleeps), (400, []))
        self.assertIn("injected 400", ctx.exception.message)

    def test_retries_dropped_connection(self) -> None:
        self.fake.fail_next = ["drop"]
        self.assertEqual(len(self.client.series()), 4)
        self.assertEqual(self.sleeps, [2])

    def test_wrong_key_is_clear_and_secret_free(self) -> None:
        bad = SonarrClient(self.fake.url, "wrong-key-xyz", sleep=self.sleeps.append)
        with self.assertRaises(SonarrError) as ctx:
            bad.system_status()
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("API key", ctx.exception.message)
        self.assertNotIn("wrong-key-xyz", ctx.exception.message + repr(bad) + str(ctx.exception))
        self.assertEqual(self.sleeps, [])

    def test_wrong_path_and_not_sonarr(self) -> None:
        with self.assertRaises(SonarrError) as ctx:
            SonarrClient(self.fake.url + "/sonarr", "test", sleep=self.sleeps.append).series()
        self.assertIn("404", ctx.exception.message)

    def test_unreachable_and_timeout(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        c = SonarrClient(f"http://127.0.0.1:{port}", "k", retry_delays=())
        with self.assertRaises(SonarrError) as ctx:
            c.series()
        self.assertIn("connection refused", ctx.exception.message)
        self.fake.delay = 1.0
        slow = SonarrClient(self.fake.url, "test", timeout=0.3, retry_delays=())
        with self.assertRaises(SonarrError) as ctx:
            slow.series()
        self.assertIn("didn't answer in time", ctx.exception.message)


class WriteGateTests(ClientCase):
    def test_automatic_writes(self) -> None:
        self.client.episode_releases(1002)
        self.client.grab("guid-1002-dual", 1)
        self.client.grab("guid-1002-dual", 1, 1, 1002)
        cmd = self.client.rescan_series(1)
        self.assertEqual(cmd["name"], "RescanSeries")
        self.assertEqual([(w["method"], w["path"], w["body"]) for w in self.fake.writes], [
            ("POST", "/api/v3/release", {"guid": "guid-1002-dual", "indexerId": 1}),
            ("POST", "/api/v3/release", {"guid": "guid-1002-dual", "indexerId": 1,
                                         "seriesId": 1, "episodeId": 1002}),
            ("POST", "/api/v3/command", {"name": "RescanSeries", "seriesId": 1})])

    def test_other_writes_need_a_confirmed_preview(self) -> None:
        profile = self.client.quality_profile(1)
        calls = [
            lambda c: self.client.create_custom_format({"name": "x"}, confirmed=c),
            lambda c: self.client.delete_custom_format(1, confirmed=c),
            lambda c: self.client.update_quality_profile(profile, confirmed=c),
            lambda c: self.client.manual_import([], confirmed=c),
            lambda c: self.client.grab_anyway("g", 1, confirmed=c),
        ]
        for call in calls:
            with self.assertRaises(PermissionError):
                call(None)
        with self.assertRaises(PermissionError):
            ConfirmedWrite("update_profile", 1)            # can't be made outside sonarr_fix
        wrong = sonarr._issue_confirmed_write("create_custom_format", 1)
        with self.assertRaises(PermissionError):           # permission is for one kind of change
            self.client.update_quality_profile(profile, confirmed=wrong)
        self.assertEqual(self.fake.writes, [])
        ok = sonarr._issue_confirmed_write("update_profile", 1)
        self.client.update_quality_profile(profile, confirmed=ok)
        self.assertEqual(len(self.fake.writes), 1)

    def test_scheduler_code_has_no_confirmed_writes(self) -> None:
        import inspect
        from dubarr import engine
        src = inspect.getsource(engine)
        for forbidden in ("_issue_confirmed_write", "create_custom_format", "update_quality_profile",
                          "delete_custom_format", "manual_import", "grab_anyway"):
            self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()
