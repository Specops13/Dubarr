"""Discord alerts: embeds, mentions, escaping, retries, settings, and events from the engine."""

from __future__ import annotations

import os
import tempfile
import unittest

from dubarr import db, notify
from dubarr.notify import Notifier
from fakes.fake_discord import FakeDiscord
from test_web import ServerCase

HOOK = "https://discord.com/api/webhooks/123/abc-token"


class PayloadTests(unittest.TestCase):
    def test_mentions_are_limited(self) -> None:
        self.assertEqual(notify.allowed_mentions(""), {"parse": []})
        self.assertEqual(notify.allowed_mentions("@here"), {"parse": ["everyone"]})
        self.assertEqual(notify.allowed_mentions("<@&42>"), {"parse": [], "roles": ["42"]})
        self.assertEqual(notify.allowed_mentions("<@7>"), {"parse": [], "users": ["7"]})
        p = notify.build_payload("grab", {"label": "Show S01E01", "title": "@everyone <@&99> [x](http://evil)"}, "<@&42>")
        self.assertEqual((p["content"], p["allowed_mentions"]), ("<@&42>", {"parse": [], "roles": ["42"]}))
        desc = p["embeds"][0]["description"]
        self.assertIn(r"\[x\]\(http://evil\)", desc)          # markdown link neutralised
        self.assertNotIn("@everyone", p["content"])

    def test_escape(self) -> None:
        self.assertEqual(notify.escape("[Group] *Show* _01_ ~~x~~ `y` | > #"),
                         r"\[Group\] \*Show\* \_01\_ \~\~x\~\~ \`y\` \| \> \#")

    def test_new_finds_message_and_links(self) -> None:
        lines = [{"label": f"Show S01E{i:02d}", "title": f"Show {i} Dual Audio", "quality": "WEBDL-1080p",
                  "size": 1.4e9} for i in range(1, 11)]
        e = notify.build_embed("new_finds", {"count": 12, "lines": lines}, "https://dubarr.example.com/")
        self.assertEqual(e["title"], "12 dubs waiting for approval")
        self.assertIn("**Show S01E01**: Show 1 Dual Audio (WEBDL-1080p, 1.4 GB)", e["description"])
        self.assertTrue(e["description"].endswith("…and 2 more"))
        self.assertEqual(e["url"], "https://dubarr.example.com/#pending")
        self.assertNotIn("url", notify.build_embed("new_finds", {"count": 1, "lines": []}, ""))

    def test_every_event_has_a_message(self) -> None:
        for event in notify.EVENTS:
            e = notify.build_embed(event, {"label": "L", "title": "T", "error": "E", "up": False,
                                           "profile": "P", "reason": "R", "summary": "S", "user": "U"})
            self.assertTrue(e["title"], event)


class SendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.discord = FakeDiscord()
        self.tmp = tempfile.TemporaryDirectory()
        self.database = db.Database(os.path.join(self.tmp.name, "t.db"))
        db.migrate(self.database.conn())
        self.settings = db.Settings(self.database, encrypt=lambda v: "E" + v, decrypt=lambda v: v[1:])
        self.settings.set_many({"discord_webhook_url": HOOK, "discord_mention": "@here"})
        self.sleeps: list[float] = []
        self.n = Notifier(self.database, self.settings, "https://dubarr.example.com",
                          url_rewrite=self.discord.rewrite, sleep=self.sleeps.append, sync=True)

    def tearDown(self) -> None:
        self.discord.stop()
        self.database.close()
        self.tmp.cleanup()

    def activity(self) -> list[str]:
        return [r[0] for r in self.database.conn().execute("SELECT message FROM activity")]

    def test_sends_embed(self) -> None:
        self.n("grab", {"label": "Frieren S01E02", "title": "Frieren 02 [Dual Audio]", "indexer": "Nyaa"})
        post = self.discord.posts[0]
        self.assertEqual((post["path"], post["content_type"]), ("/api/webhooks/123/abc-token", "application/json"))
        body = post["json"]
        self.assertEqual((body["content"], body["allowed_mentions"], body["username"]), ("@here", {"parse": ["everyone"]}, "Dubarr"))
        self.assertEqual(body["embeds"][0]["title"], "Sent to Sonarr")
        self.assertIn(r"Frieren 02 \[Dual Audio\]", body["embeds"][0]["description"])

    def test_events_follow_settings(self) -> None:
        self.n("run_summary", {"files_checked": 3})            # off by default
        self.assertEqual(self.discord.posts, [])
        self.settings.set("notify_run_summary", True)
        self.n("run_summary", {"files_checked": 3})
        self.settings.set("notify_grab", False)
        self.n("grab", {"label": "x"})
        self.n("not-an-event", {})
        self.assertEqual(len(self.discord.posts), 1)
        self.settings.set_many({"discord_webhook_url": ""})
        self.n("failed", {"label": "x"})
        self.assertEqual(len(self.discord.posts), 1)

    def test_honours_retry_after(self) -> None:
        self.discord.responses = [(429, {"Retry-After": "1.5"}, {"retry_after": 1.5}),
                                  (429, {}, {"retry_after": 0.25})]
        self.n("grab", {"label": "x"})
        self.assertEqual(len(self.discord.posts), 3)
        self.assertEqual(self.sleeps, [1.5, 0.25])
        self.assertEqual(self.activity(), [])

    def test_gives_up_after_three_retries_and_logs(self) -> None:
        self.discord.responses = [(500, {}, None)] * 4
        self.n("failed", {"label": "x", "error": "y"})
        self.assertEqual((len(self.discord.posts), self.sleeps), (4, [2, 4, 8]))
        log = self.activity()
        self.assertEqual(len(log), 1)
        self.assertIn("Discord alert 'failed' failed: Discord answered 500", log[0])
        self.assertNotIn("abc-token", log[0])

    def test_no_retry_on_bad_webhook(self) -> None:
        self.discord.responses = [(404, {}, {"message": "Unknown Webhook", "code": 10015})]
        self.assertEqual(self.n.send(HOOK, notify.build_payload("test", {}, "")),
                         "Discord answered 404: Unknown Webhook")
        self.assertEqual(len(self.discord.posts), 1)

    def test_unreachable_never_raises(self) -> None:
        self.n.url_rewrite = lambda u: "http://127.0.0.1:9/x"
        self.n("failed", {"label": "x"})
        self.assertIn("couldn't reach discord.com", self.activity()[0])

    def test_imported_reads_audio_back(self) -> None:
        self.n.audio_lookup = lambda d: "jpn/eng"
        self.n("imported", {"label": "L", "title": "T", "series_id": 1, "episode_ids": [2]})
        self.assertIn("Audio now: jpn/eng", self.discord.posts[0]["json"]["embeds"][0]["description"])


class EngineEventTests(unittest.TestCase):
    """Every engine event reaches Discord with the expected embed."""

    def test_run_sends_finds_and_grabs(self) -> None:
        from test_engine import EngineCase
        case = EngineCase("run")
        case.setUp()
        discord = FakeDiscord()
        try:
            case.settings.set_many({"discord_webhook_url": HOOK, "require_approval": True})
            case.engine.notify = Notifier(case.database, case.settings, url_rewrite=discord.rewrite,
                                          sleep=lambda s: None, sync=True)
            case.watch(1, 4)
            case.run_now()
            titles = [p["json"]["embeds"][0]["title"] for p in discord.posts]
            self.assertEqual(titles, ["2 dubs waiting for approval"])
            f = case.finds()[0]
            case.engine.approve(f["id"], "admin")
            case.engine.process_approval(f["id"], case.client())
            self.assertEqual(discord.posts[-1]["json"]["embeds"][0]["title"], "Sent to Sonarr")
        finally:
            discord.stop()
            case.tearDown()


class DiscordWebTests(ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.discord = FakeDiscord()
        self.ctx.web.notifier.url_rewrite = self.discord.rewrite
        self.ctx.web.notifier.sleep = lambda s: None
        self.admin = self.signed_in()

    def tearDown(self) -> None:
        self.discord.stop()
        super().tearDown()

    def test_settings_and_send_test(self) -> None:
        self.assertEqual(self.admin.api("POST", "/api/settings/test-discord", {})[0], 400)
        status, r = self.admin.api("POST", "/api/settings/test-discord", {"discord_webhook_url": "https://evil.example/hook"})
        self.assertEqual(status, 400)
        status, r = self.admin.api("POST", "/api/settings/test-discord",
                                   {"discord_webhook_url": HOOK, "discord_mention": "<@&5>"})
        self.assertEqual((status, r["ok"]), (200, True))
        body = self.discord.posts[0]["json"]
        self.assertEqual((body["embeds"][0]["title"], body["allowed_mentions"]), ("Test from Dubarr", {"parse": [], "roles": ["5"]}))
        self.assertFalse(self.ctx.settings.is_set("discord_webhook_url"))        # testing never saves
        self.assertEqual(self.admin.api("PUT", "/api/settings", {"settings": {"discord_webhook_url": HOOK}})[0], 200)
        s = self.admin.api("GET", "/api/settings")[1]["settings"]
        self.assertEqual(s["discord_webhook_url"], {"set": True})
        self.assertNotIn(b"abc-token", self.admin.request("GET", "/api/settings")[2])
        self.discord.responses = [(404, {}, {"message": "Unknown Webhook"})]
        r = self.admin.api("POST", "/api/settings/test-discord", {})[1]
        self.assertEqual((r["ok"], r["error"]), (False, "Discord didn't accept it: Discord answered 404: Unknown Webhook"))


if __name__ == "__main__":
    unittest.main()
