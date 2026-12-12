"""Rules tests: audio classification and release picking (pure functions)."""

from __future__ import annotations

import unittest

from dubarr import db, rules
from dubarr.rules import RuleSettings, Target, classify_audio, judge_release, pick_best

R = RuleSettings(dub_pattern=db.DEFAULT_DUB_PATTERN)
BD1080 = {"quality": {"id": 7, "name": "Bluray-1080p", "source": "bluray", "resolution": 1080}}
WEB1080 = {"quality": {"id": 3, "name": "WEBDL-1080p", "source": "web", "resolution": 1080}}
WEB720 = {"quality": {"id": 5, "name": "WEBDL-720p", "source": "web", "resolution": 720}}
UNKNOWN = {"quality": {"id": 0, "name": "Unknown", "source": "unknown", "resolution": 0}}
EP5 = Target(season_number=1, episode_number=5, absolute_number=5, current_quality=WEB1080)


def rel(title: str, quality: dict | None = None, langs: tuple[str, ...] = ("Japanese",), eps=(5,),
        season: int = 1, full: bool = False, proto: str = "torrent", seeders: int = 20,
        size: float = 1.5e9, cf: int = 0, rejected: bool = False, guid: str = "", date: str = "2026-12-01") -> dict:
    return {"guid": guid or title, "indexerId": 1, "title": title, "quality": quality or BD1080,
            "languages": [{"id": 0, "name": n} for n in langs], "episodeNumbers": [] if full else list(eps),
            "seasonNumber": season, "fullSeason": full, "protocol": proto, "seeders": seeders,
            "size": size, "customFormatScore": cf, "rejected": rejected, "publishDate": date}


class ClassifyTests(unittest.TestCase):
    def test_required_cases(self) -> None:
        cases = [
            ("jpn", [], "no_english"),
            ("jpn/eng", [], "english"),
            ("Japanese/English", [], "english"),
            ("English", [], "english"),
            ("und", ["Japanese"], "unknown"),
            ("", [], "unknown"),
            ("jpn/eng/spa", [], "english"),
        ]
        for raw, langs, want in cases:
            with self.subTest(raw=raw):
                self.assertEqual(classify_audio(raw, langs), want)

    def test_more_cases(self) -> None:
        self.assertEqual(classify_audio(None, ["English"]), "english")     # no mediaInfo: release name
        self.assertEqual(classify_audio("und / mul", ["English", "Japanese"]), "english")
        self.assertEqual(classify_audio(" jpn | ger ", []), "no_english")
        self.assertEqual(classify_audio("en-US", []), "english")
        self.assertEqual(classify_audio("Japanese, Spanish", ["English"]), "no_english")  # media info wins
        self.assertEqual(classify_audio("unk", []), "unknown")

    def test_classify_file_record(self) -> None:
        self.assertEqual(rules.classify_file({"mediaInfo": None, "languages": [{"name": "Japanese"}]}), "unknown")
        self.assertEqual(rules.classify_file({"mediaInfo": {"audioLanguages": "jpn"}, "languages": []}), "no_english")


class PickTests(unittest.TestCase):
    def best(self, releases: list[dict], target: Target = EP5, settings: RuleSettings = R) -> str | None:
        v, _ = pick_best(releases, target, settings)
        return v.release["title"] if v else None

    def test_dual_audio_beats_english_only_at_equal_quality(self) -> None:
        dual = rel("[G] Show - 05 (BD 1080p) [Dual Audio]", langs=("Japanese", "English"))
        eng = rel("Show S01E05 1080p BluRay English Dub", langs=("English",))
        self.assertEqual(self.best([eng, dual]), dual["title"])
        v = judge_release(dual, EP5, R)
        self.assertIn("title: Dual Audio", v.reason)
        self.assertIn("languages: English", v.reason)

    def test_sub_only_rejected(self) -> None:
        for title in ("[Subs] Show - 05 1080p [Eng Sub]", "Show S01E05 English Subbed", "Show 05 subs only"):
            with self.subTest(title):
                v = judge_release(rel(title, langs=("English",)), EP5, R)   # Sonarr often says English here
                self.assertFalse(v.ok)
                self.assertIn("subtitles", v.reason)
        both = rel("Show - 05 [Dual Audio] [Eng Subs]", langs=("Japanese", "English"))
        self.assertTrue(judge_release(both, EP5, R).ok)

    def test_no_english_sign_rejected(self) -> None:
        v = judge_release(rel("[Raw] Show - 05 (BD 1080p)"), EP5, R)
        self.assertFalse(v.ok)
        self.assertTrue(judge_release(rel("Show 05 1080p", langs=("English",)), EP5, R).ok)

    def test_lower_quality_rejected_by_default(self) -> None:
        low = rel("Show S01E05 720p WEB Dual Audio", quality=WEB720)
        self.assertIn("lower than the current file", judge_release(low, EP5, R).reason)
        allow = RuleSettings(dub_pattern=db.DEFAULT_DUB_PATTERN, allow_lower_quality=True)
        self.assertTrue(judge_release(low, EP5, allow).ok)
        same = rel("Show S01E05 1080p WEB Dual Audio", quality=WEB1080)
        self.assertTrue(judge_release(same, EP5, R).ok)
        better = judge_release(rel("Show S01E05 1080p BD Dual Audio"), EP5, R)
        self.assertGreater(better.score, judge_release(same, EP5, R).score)

    def test_blocked_quality(self) -> None:
        t = Target(1, 5, current_quality=None)
        self.assertIn("blocked", judge_release(rel("Show 05 Dual Audio", quality=UNKNOWN), t, R).reason)

    def test_season_pack_preference_above_threshold(self) -> None:
        pack = rel("Show S01 1080p BD Dual Audio", full=True, size=12e9)
        single = rel("Show S01E05 1080p BD Dual Audio")
        alone = Target(1, 5, current_quality=WEB1080, season_episode_count=12, season_candidates=1)
        many = Target(1, 5, current_quality=WEB1080, season_episode_count=12, season_candidates=4)
        self.assertEqual(self.best([pack, single], alone), single["title"])   # pack -20 when alone
        self.assertEqual(judge_release(pack, many, R).score, judge_release(single, many, R).score)
        self.assertFalse(judge_release(rel("Show S02 Dual Audio", full=True, season=2), many, R).ok)

    def test_must_not_contain(self) -> None:
        s = RuleSettings(dub_pattern=db.DEFAULT_DUB_PATTERN, must_not_contain=("HEVC", "Hi10"))
        v = judge_release(rel("Show 05 1080p HEVC Dual Audio"), EP5, s)
        self.assertEqual((v.ok, v.reason), (False, "title contains 'HEVC'"))
        self.assertTrue(judge_release(rel("Show 05 1080p x264 Dual Audio"), EP5, s).ok)

    def test_coverage(self) -> None:
        self.assertIn("doesn't include", judge_release(rel("Show 06 Dual Audio", eps=(6,)), EP5, R).reason)
        absolute = rel("Show - 05 Dual Audio", eps=())
        absolute["absoluteEpisodeNumbers"] = [5]
        self.assertTrue(judge_release(absolute, EP5, R).ok)
        mapped = rel("Show - 105 Dual Audio", eps=(105,), season=3)
        mapped.update({"mappedSeasonNumber": 1, "mappedEpisodeNumbers": [5]})
        self.assertTrue(judge_release(mapped, EP5, R).ok)

    def test_seeders_and_size(self) -> None:
        self.assertIn("seeders", judge_release(rel("Show 05 Dual Audio", seeders=0), EP5, R).reason)
        self.assertTrue(judge_release(rel("Show 05 Dual Audio", proto="usenet", seeders=0), EP5, R).ok)
        self.assertIn("GB per episode", judge_release(rel("Show 05 Dual Audio", size=9e9), EP5, R).reason)
        pack_ok = Target(1, 5, current_quality=WEB1080, season_episode_count=12)
        self.assertTrue(judge_release(rel("Show S01 Dual Audio", full=True, size=60e9), pack_ok, R).ok)

    def test_scoring_signals(self) -> None:
        base = judge_release(rel("Show 05 Dual Audio", quality=WEB1080), EP5, R)
        cf = judge_release(rel("Show 05 Dual Audio", quality=WEB1080, cf=500), EP5, R)
        self.assertEqual(cf.score - base.score, 50)
        rejected = judge_release(rel("Show 05 Dual Audio", quality=WEB1080, rejected=True), EP5, R)
        self.assertEqual(base.score - rejected.score, 10)
        no_pref = RuleSettings(dub_pattern=db.DEFAULT_DUB_PATTERN, prefer_dual_audio=False)
        self.assertEqual(judge_release(rel("Show 05 Dual Audio", quality=WEB1080), EP5, no_pref).score,
                         base.score - 60)

    def test_tiebreakers_and_skips(self) -> None:
        a = rel("Show 05 Dual Audio A", seeders=5, guid="a")
        b = rel("Show 05 Dual Audio B", seeders=50, guid="b")
        c = rel("Show 05 Dual Audio C", seeders=50, guid="c", date="2026-12-05")
        self.assertEqual(self.best([a, b, c]), c["title"])
        best, verdicts = pick_best([a, b, c], EP5, R, skip_guids=["c"])
        self.assertEqual(best.release["guid"], "b")
        self.assertEqual([v.reason for v in verdicts if not v.ok], ["rejected or failed before"])
        self.assertEqual(pick_best([], EP5, R), (None, []))

    def test_custom_pattern(self) -> None:
        s = RuleSettings(dub_pattern=r"\b(dubbed|ENG)\b")
        self.assertTrue(judge_release(rel("Show 05 1080p ENG"), EP5, s).ok)
        self.assertFalse(judge_release(rel("Show 05 1080p Dual Audio"), EP5, s).ok)

    def test_settings_builder(self) -> None:
        values = {k: d.default for k, d in db.SETTINGS.items()}
        r = rules.rule_settings(values)
        self.assertEqual((r.min_seeders, r.blocked_qualities), (1, ("CAM", "TELESYNC", "Unknown")))

    def test_quality_rank_order(self) -> None:
        order = [UNKNOWN, WEB720, WEB1080, BD1080,
                 {"quality": {"source": "blurayRaw", "resolution": 1080}},
                 {"quality": {"source": "web", "resolution": 2160}}]
        ranks = [rules.quality_rank(q) for q in order]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual(len(set(ranks)), len(ranks))


if __name__ == "__main__":
    unittest.main()
