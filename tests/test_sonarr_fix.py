"""Sonarr fixes: profile check, previews, confirm tokens, confirmed writes and Undo."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

from dubarr import db, engine, sonarr_fix
from dubarr.engine import Engine
from dubarr.sonarr import SonarrClient, SonarrError
from dubarr.sonarr_fix import FixError, Fixer
from fakes.fake_sonarr import FakeSonarr, queue_item
from test_web import ServerCase

ADMIN, SESSION = 1, 10


class FixCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.tmp = tempfile.TemporaryDirectory()
        self.database = db.Database(os.path.join(self.tmp.name, "t.db"))
        self.conn = self.database.conn()
        db.migrate(self.conn)
        self.conn.execute("INSERT INTO users (id, username, pw_hash, created_at) VALUES (1, 'admin', 'x', 'now')")
        self.settings = db.Settings(self.database, encrypt=lambda v: "E" + v, decrypt=lambda v: v[1:])
        self.settings.set_many({"sonarr_url": self.fake.url, "sonarr_api_key": "test",
                                "search_delay_seconds": 0, "require_approval": True})
        self.events: list[tuple[str, dict]] = []
        factory = lambda: SonarrClient(self.fake.url, "test", retry_delays=())  # noqa: E731
        self.engine = Engine(self.database, self.settings, client_factory=factory,
                             notify=lambda e, d: self.events.append((e, d)), sleep=lambda s: True)
        self.now = 1_000_000.0
        self.fixer = Fixer(self.database, self.settings, factory, engine=self.engine,
                           notify=lambda e, d: self.events.append((e, d)), clock=lambda: self.now,
                           sleep=lambda s: None)
        engine.refresh_series(self.conn, self.settings, factory(), force=True)
        engine.set_watched(self.conn, 1, True)       # Frieren uses profile 1

    def tearDown(self) -> None:
        self.fake.stop()
        self.database.close()
        self.tmp.cleanup()

    def preview(self, action: str, **params: object) -> dict:
        return self.fixer.preview(action, dict(params, action=action), ADMIN, SESSION)

    def confirm(self, token: str, user: int = ADMIN, session: int = SESSION) -> dict:
        return self.fixer.confirm(token, user, session, "admin")

    def writes(self) -> list[tuple[str, str]]:
        return [(w["method"], w["path"]) for w in self.fake.writes]


class CheckTests(FixCase):
    def test_ready_check(self) -> None:
        rows = self.fixer.profiles_view()
        self.assertEqual([r["id"] for r in rows["profiles"]], [1])          # only profiles in use
        r = rows["profiles"][0]
        self.assertFalse(r["ready"])
        self.assertEqual(r["reason"], "upgrades are off; no English or dual-audio format with a score; "
                                      "upgrade-until score is 0, below 100")
        self.assertEqual([(f["id"], f["name"]) for f in rows["dub_formats"]], [(1, "Anime Dual Audio")])
        p = self.fake.state["qualityprofiles"][0]
        p["upgradeAllowed"], p["cutoffFormatScore"], p["formatItems"][0]["score"] = True, 2000, 2000
        r = self.fixer.profiles_view()["profiles"][0]
        self.assertEqual((r["ready"], r["dub_format"], r["dub_score"]), (True, "Anime Dual Audio", 2000))

    def test_dub_format_detection(self) -> None:
        lang = {"implementation": "LanguageSpecification", "negate": False,
                "fields": [{"name": "value", "value": 1}, {"name": "exceptLanguage", "value": False}]}
        self.assertTrue(sonarr_fix.is_dub_format({"specifications": [lang]}, 1))
        self.assertFalse(sonarr_fix.is_dub_format({"specifications": [dict(lang, negate=True)]}, 1))
        trash = {"implementation": "ReleaseTitleSpecification", "negate": False,
                 "fields": [{"name": "value", "value": r"\b(JA|ZH|KO)\+EN\b"}]}
        self.assertTrue(sonarr_fix.is_dub_format({"specifications": [trash]}, 1))
        broken = dict(trash, fields=[{"name": "value", "value": "(?<bad"}])
        self.assertFalse(sonarr_fix.is_dub_format({"specifications": [broken]}, 1))

    def test_scheduled_check_reads_only_and_alerts_once(self) -> None:
        client = SonarrClient(self.fake.url, "test")
        sonarr_fix.check_profiles(client, self.conn, self.settings, lambda e, d: self.events.append((e, d)))
        sonarr_fix.check_profiles(client, self.conn, self.settings, lambda e, d: self.events.append((e, d)))
        self.assertEqual([e for e, _ in self.events], ["profile_warning"])
        self.assertEqual(self.fake.writes, [])
        self.assertFalse(self.settings.get("profile_check")["rows"][0]["ready"])


class FormatWarningTests(FixCase):
    def test_users_format_from_screenshot(self) -> None:
        """Dual Audio Tag + English Dub Tag (titles) + Language: English: needs BOTH a title tag and the label."""
        cf = {"name": "Language: English Dubbed", "specifications": [
            {"name": "Dual Audio Tag", "implementation": "ReleaseTitleSpecification", "negate": False,
             "fields": [{"name": "value", "value": r"\bdual[ ._-]?audio\b"}]},
            {"name": "English Dub Tag", "implementation": "ReleaseTitleSpecification", "negate": False,
             "fields": [{"name": "value", "value": r"\beng(lish)?[ ._-]?dub(bed)?\b"}]},
            {"name": "Language: English", "implementation": "LanguageSpecification", "negate": False,
             "fields": [{"name": "value", "value": 1}, {"name": "exceptLanguage", "value": False}]}]}
        w = sonarr_fix.format_warnings(cf, 1)
        self.assertEqual(len(w), 2)
        self.assertIn("label the release English", w[0])
        self.assertIn("doesn't match releases titled just", w[1])

    def test_dubarr_format_has_no_warnings(self) -> None:
        body = sonarr_fix.build_custom_format(self.fake.state["customformat_schema"], "x", db.DEFAULT_DUB_PATTERN)
        self.assertEqual(sonarr_fix.format_warnings(body, 1), [])

    def test_shown_in_profiles_view(self) -> None:
        fmt = self.fixer.profiles_view()["dub_formats"][0]
        self.assertEqual(fmt["name"], "Anime Dual Audio")
        self.assertEqual(len(fmt["warnings"]), 1)                     # "dual[ ._-]?audio" misses bare DUAL


class CreateFormatTests(FixCase):
    def test_preview_then_confirm(self) -> None:
        out = self.preview("create_custom_format")
        body = out["body"]
        self.assertEqual(body["name"], "Dubarr - English Audio")
        # One condition type only: Sonarr needs one match of EACH type, so a Language condition
        # would turn this into "dub title AND labelled English" and miss "DUAL" releases.
        (title,) = body["specifications"]
        self.assertEqual((title["implementation"], title["required"], title["negate"]),
                         ("ReleaseTitleSpecification", False, False))
        self.assertEqual(next(f["value"] for f in title["fields"] if f["name"] == "value"), db.DEFAULT_DUB_PATTERN)
        self.assertEqual(self.fake.writes, [])                                  # preview writes nothing
        res = self.confirm(out["confirm_token"])
        self.assertEqual(self.writes(), [("POST", "/api/v3/customformat")])
        self.assertEqual(self.fake.writes[0]["body"], body)                     # exactly what was previewed
        change = self.conn.execute("SELECT * FROM sonarr_changes").fetchone()
        self.assertEqual((change["action"], change["target_id"]), ("create_custom_format", res["format_id"]))
        again = self.preview("create_custom_format")
        self.assertTrue(again["nothing_to_do"])
        self.assertEqual(again["existing_id"], res["format_id"])

    def test_tokens(self) -> None:
        out = self.preview("create_custom_format")
        with self.assertRaises(FixError) as ctx:
            self.confirm("made-up")
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(FixError) as ctx:
            self.confirm(out["confirm_token"], user=2)                          # someone else's preview
        self.assertEqual(ctx.exception.status, 403)
        out = self.preview("create_custom_format")
        self.now += 601                                                         # 10 minutes
        with self.assertRaises(FixError):
            self.confirm(out["confirm_token"])
        out = self.preview("create_custom_format")
        self.confirm(out["confirm_token"])
        with self.assertRaises(FixError):                                       # works once
            self.confirm(out["confirm_token"])
        self.assertEqual(len(self.fake.writes), 1)


class ProfileTests(FixCase):
    def test_only_listed_fields_change(self) -> None:
        before = copy.deepcopy(self.fake.state["qualityprofiles"][0])
        out = self.preview("update_profile", profile_ids=[1], format_id=1, score=500)
        self.assertEqual([(l["field"], l["before"], l["after"]) for l in out["lines"]], [
            ("score for Anime Dual Audio", 0, 500), ("Upgrades allowed", False, True),
            ("Upgrade until custom format score", 0, 500)])
        self.confirm(out["confirm_token"])
        self.assertEqual(self.writes(), [("PUT", "/api/v3/qualityprofile/1")])
        after = self.fake.state["qualityprofiles"][0]
        expected = copy.deepcopy(before)
        expected["formatItems"][0]["score"] = 500
        expected["upgradeAllowed"] = True
        expected["cutoffFormatScore"] = 500
        self.assertEqual(after, expected)                                       # nothing else changed
        self.assertEqual((after["minFormatScore"], after["minUpgradeFormatScore"], after["items"]),
                         (before["minFormatScore"], before["minUpgradeFormatScore"], before["items"]))
        self.assertTrue(self.fixer.profiles_view()["profiles"][0]["ready"])

    def test_optional_ticks(self) -> None:
        out = self.preview("update_profile", profile_ids=[1], format_id=1, score=150,
                           enable_upgrades=False, raise_cutoff=False)
        self.assertEqual([l["field"] for l in out["lines"]], ["score for Anime Dual Audio"])

    def test_stale_profile_refused(self) -> None:
        out = self.preview("update_profile", profile_ids=[1], format_id=1, score=500)
        self.fake.state["qualityprofiles"][0]["name"] = "Renamed in Sonarr"
        with self.assertRaises(FixError) as ctx:
            self.confirm(out["confirm_token"])
        self.assertIn("changed in Sonarr since the preview", ctx.exception.message)
        self.assertEqual(self.fake.writes, [])

    def test_only_profiles_in_use(self) -> None:
        with self.assertRaises(FixError) as ctx:
            self.preview("update_profile", profile_ids=[2], format_id=1, score=100)
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(FixError):
            self.preview("update_profile", profile_ids=[1], format_id=99, score=100)
        with self.assertRaises(FixError):
            self.preview("update_profile", profile_ids=[1], format_id=1, score=0)

    def test_nothing_to_do(self) -> None:
        p = self.fake.state["qualityprofiles"][0]
        p["upgradeAllowed"], p["cutoffFormatScore"], p["formatItems"][0]["score"] = True, 100, 100
        self.assertTrue(self.preview("update_profile", profile_ids=[1], format_id=1, score=100)["nothing_to_do"])


class UndoTests(FixCase):
    def test_undo_profile_change(self) -> None:
        original = copy.deepcopy(self.fake.state["qualityprofiles"][0])
        self.confirm(self.preview("update_profile", profile_ids=[1], format_id=1, score=500)["confirm_token"])
        change = self.fixer.changes()[0]
        self.assertTrue(change["can_undo"])
        out = self.preview("undo", change_id=change["id"])
        self.confirm(out["confirm_token"])
        self.assertEqual(self.fake.state["qualityprofiles"][0], original)
        self.assertFalse(next(c for c in self.fixer.changes() if c["id"] == change["id"])["can_undo"])
        with self.assertRaises(FixError):
            self.preview("undo", change_id=change["id"])

    def test_undo_refused_after_someone_else_changed_it(self) -> None:
        self.confirm(self.preview("update_profile", profile_ids=[1], format_id=1, score=500)["confirm_token"])
        self.fake.state["qualityprofiles"][0]["formatItems"][0]["score"] = 777
        with self.assertRaises(FixError) as ctx:
            self.preview("undo", change_id=self.fixer.changes()[0]["id"])
        self.assertIn("changed in Sonarr", ctx.exception.message)

    def test_undo_created_format_only_when_unscored(self) -> None:
        fid = self.confirm(self.preview("create_custom_format")["confirm_token"])["format_id"]
        self.confirm(self.preview("update_profile", profile_ids=[1], format_id=fid, score=300)["confirm_token"])
        create = next(c for c in self.fixer.changes() if c["action"] == "create_custom_format")
        with self.assertRaises(FixError) as ctx:
            self.preview("undo", change_id=create["id"])
        self.assertIn("still gives this format a score", ctx.exception.message)
        profile = next(c for c in self.fixer.changes() if c["action"] == "update_profile")
        self.confirm(self.preview("undo", change_id=profile["id"])["confirm_token"])
        self.confirm(self.preview("undo", change_id=create["id"])["confirm_token"])
        self.assertEqual(self.writes()[-1], ("DELETE", f"/api/v3/customformat/{fid}"))
        self.assertNotIn(fid, [cf["id"] for cf in self.fake.state["customformats"]])

    def test_never_touches_formats_it_did_not_create(self) -> None:
        self.conn.execute("INSERT INTO sonarr_changes (ts, action, target_type, target_id, summary, before_json, "
                          "after_json) VALUES ('t', 'grab_anyway', 'find', 1, 's', 'null', 'null')")
        with self.assertRaises(FixError):
            self.preview("undo", change_id=1)
        self.assertNotIn("delete", " ".join(m for m in dir(self.fixer) if "format" in m and "delete" in m))


class GrabAndImportTests(FixCase):
    def find_for(self, rejected: bool = True) -> dict:
        if rejected:
            for rel in self.fake.state["releases"]["episode:1002"]:
                rel["rejected"], rel["rejections"] = True, ["Not an upgrade for existing episode file(s)"]
        self.engine.run("manual", 1)
        return dict(self.conn.execute("SELECT * FROM finds WHERE episode_id = 1002").fetchone())

    def test_grab_anyway(self) -> None:
        f = self.find_for()
        out = self.preview("grab_anyway", find_id=f["id"])
        self.assertEqual(out["lines"][0]["before"], "Not an upgrade for existing episode file(s)")
        self.assertEqual(self.fake.writes, [])
        self.confirm(out["confirm_token"])
        self.assertEqual(self.fake.writes[0]["body"], {"guid": "guid-1002-dual", "indexerId": 1,
                                                       "seriesId": 1, "episodeId": 1002})
        status = self.conn.execute("SELECT status FROM finds WHERE id = ?", (f["id"],)).fetchone()[0]
        self.assertEqual(status, "grabbed")
        self.assertEqual(self.fixer.changes()[0]["action"], "grab_anyway")
        with self.assertRaises(FixError):
            self.preview("grab_anyway", find_id=f["id"])          # already grabbed

    def test_grab_anyway_unknown_series(self) -> None:
        """Sonarr couldn't tie the title to the show: the grab must name the series and episode."""
        for rel in self.fake.state["releases"]["episode:1002"]:
            rel["rejected"], rel["rejections"] = True, ["Unknown Series"]
        self.engine.run("manual", 1)
        f = dict(self.conn.execute("SELECT * FROM finds WHERE episode_id = 1002").fetchone())
        out = self.preview("grab_anyway", find_id=f["id"])
        self.assertIn("couldn't match this release's title", out["summary"])
        self.confirm(out["confirm_token"])
        self.assertEqual(self.fake.grabbed[0]["body"]["episodeId"], 1002)
        status, error = self.conn.execute("SELECT status, error FROM finds WHERE id = ?", (f["id"],)).fetchone()
        self.assertEqual((status, error), ("grabbed", None))

    def test_fake_refuses_unknown_series_without_ids(self) -> None:
        """Guards the test above: the old body (guid + indexer only) is refused like real Sonarr does."""
        for rel in self.fake.state["releases"]["episode:1002"]:
            rel["rejected"], rel["rejections"] = True, ["Unknown Series"]
        with self.assertRaises(SonarrError) as ctx:
            SonarrClient(self.fake.url, "test", retry_delays=()).request(
                "POST", "/release", body={"guid": "guid-1002-dual", "indexerId": 1})
        self.assertIn("Unable to find matching series", ctx.exception.message)

    def test_import_anyway(self) -> None:
        f = self.find_for(rejected=False)
        self.engine.approve(f["id"], "admin")
        self.engine.process_approval(f["id"])
        dl = self.fake.grabbed[0]["downloadId"]
        queue_item(self.fake, dl, 1, state="importPending", status="warning",
                   messages=("Not an upgrade for existing episode file(s)",))
        self.engine.track()
        self.fake.state["manualimport"][dl] = [{
            "path": "/downloads/Frieren - 02 [Dual Audio].mkv", "relativePath": "Frieren - 02 [Dual Audio].mkv",
            "series": {"id": 1}, "seasonNumber": 1,
            "episodes": [{"id": 1002, "seasonNumber": 1, "episodeNumber": 2}],
            "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}}, "languages": [{"id": 8, "name": "Japanese"},
                                                                               {"id": 1, "name": "English"}],
            "releaseGroup": "Group", "indexerFlags": 0, "releaseType": "singleEpisode",
            "rejections": [{"reason": "Not an upgrade for existing episode file(s)", "type": "permanent"}]}]
        out = self.preview("manual_import", find_id=f["id"])
        line = out["lines"][0]
        self.assertEqual((line["after"], line["note"]), ("S01E02", "Not an upgrade for existing episode file(s)"))
        self.assertIn("S01E02", line["before"])                     # the file it replaces
        n = len(self.fake.writes)
        self.confirm(out["confirm_token"])
        cmd = self.fake.writes[n]
        self.assertEqual((cmd["path"], cmd["body"]["name"], cmd["body"]["importMode"]),
                         ("/api/v3/command", "ManualImport", "auto"))
        sent = cmd["body"]["files"][0]
        self.assertEqual((sent["path"], sent["seriesId"], sent["episodeIds"], sent["downloadId"]),
                         ("/downloads/Frieren - 02 [Dual Audio].mkv", 1, [1002], dl))
        self.assertEqual(sorted(sent), sorted(["path", "seriesId", "episodeIds", "quality", "languages",
                                               "releaseGroup", "downloadId", "indexerFlags", "releaseType"]))
        status = self.conn.execute("SELECT status FROM finds WHERE id = ?", (f["id"],)).fetchone()[0]
        self.assertEqual(status, "importing")

    def test_import_only_for_blocked_finds(self) -> None:
        f = self.find_for(rejected=False)
        with self.assertRaises(FixError) as ctx:
            self.preview("manual_import", find_id=f["id"])
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(FixError):
            self.preview("manual_import", find_id=999)


class SchedulerNeverWritesTests(FixCase):
    def test_run_with_profile_hook_only_grabs(self) -> None:
        self.settings.set("require_approval", False)
        self.engine.after_run = lambda client: sonarr_fix.check_profiles(client, self.conn, self.settings)
        self.engine.run("schedule")
        self.assertEqual({p for _, p in self.writes()}, {"/api/v3/release"})
        self.assertIsNotNone(self.settings.get("profile_check"))


class FixWebTests(ServerCase):
    def setUp(self) -> None:
        self.fake = FakeSonarr().start()
        self.ENV = {"SONARR_URL": self.fake.url, "SONARR_API_KEY": "test"}
        super().setUp()
        self.admin = self.signed_in()
        self.admin.api("GET", "/api/series")
        self.admin.api("POST", "/api/series/1/watch", {"watched": True})

    def tearDown(self) -> None:
        super().tearDown()
        self.fake.stop()

    def test_preview_confirm_over_http(self) -> None:
        status, r = self.admin.api("GET", "/api/sonarr/profiles")
        self.assertEqual((status, r["profiles"][0]["ready"]), (200, False))
        status, out = self.admin.api("POST", "/api/sonarr/preview",
                                     {"action": "update_profile", "profile_ids": [1], "format_id": 1, "score": 200})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.admin.api("POST", "/api/sonarr/confirm", {})[0], 409)          # no token
        other = self.signed_in()
        self.assertEqual(other.api("POST", "/api/sonarr/confirm", {"confirm_token": out["confirm_token"]})[0], 403)
        status, res = self.admin.api("POST", "/api/sonarr/confirm", {"confirm_token": out["confirm_token"]})
        self.assertEqual((status, res["message"]), (200, "Updated 1 profile in Sonarr."))
        changes = self.admin.api("GET", "/api/sonarr/changes")[1]["changes"]
        self.assertEqual((changes[0]["user"], changes[0]["can_undo"]), ("admin", True))
        acts = [a["message"] for a in self.admin.api("GET", "/api/activity?kind=sonarr_change")[1]["activity"]]
        self.assertTrue(acts[0].startswith("admin: Changed profile"))

    def test_viewer_cannot(self) -> None:
        self.admin.api("POST", "/api/users", {"username": "v", "password": "temp-password-1", "role": "viewer"})
        v = self.client()
        v.login("v", "temp-password-1")
        for path in ("/api/sonarr/profiles", "/api/sonarr/changes"):
            self.assertEqual(v.api("GET", path)[0], 403)
        self.assertEqual(v.api("POST", "/api/sonarr/preview", {"action": "create_custom_format"})[0], 403)
        self.assertEqual(v.api("POST", "/api/sonarr/confirm", {"confirm_token": "x"})[0], 403)

    def test_dashboard_warning(self) -> None:
        self.admin.api("GET", "/api/sonarr/profiles")
        warnings = self.admin.api("GET", "/api/status")[1]["warnings"]
        self.assertTrue(any(w.get("action") == "fix_profile" for w in warnings))


if __name__ == "__main__":
    unittest.main()
