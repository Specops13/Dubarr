"""Dub detection and release picking. Pure functions: no I/O, no clock.

* ``classify_audio`` says whether an episode file has English audio.
* ``judge_release`` rejects a search result (with the reason) or scores it.
* ``pick_best`` returns the winning release and every rejection reason.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

ENGLISH_TOKENS = {"eng", "en", "english", "en-us", "en-gb"}
IGNORED_TOKENS = {"", "und", "unk", "mul", "unknown", "undetermined"}
SUB_ONLY_RE = re.compile(r"\b(eng(lish)?[ ._-]?sub(bed|s)?|subs?[ ._-]?only)\b", re.IGNORECASE)
DUAL_RE = re.compile(r"\b(dual|multi)[ ._-]?audio\b", re.IGNORECASE)

# Quality rank: resolution tier, then source. Used to compare a release with the current file.
_RES_TIER = [(2160, 6), (1080, 5), (720, 4), (576, 3), (540, 3), (480, 2), (360, 1)]
_SOURCE_RANK = {"unknown": 0, "television": 0, "televisionraw": 0, "dvd": 0,
                "webrip": 1, "web": 1, "bluray": 2, "blurayraw": 3}

AUDIO_CLASSES = ("english", "no_english", "unknown")


# --------------------------------------------------------------------------
# Classifying a file's audio
# --------------------------------------------------------------------------

def audio_tokens(raw: str | None) -> list[str]:
    """Split Sonarr's audioLanguages ("jpn/eng", "Japanese / English") into lower-case tokens."""
    return [t.strip().lower() for t in re.split(r"[/,|]", raw or "")]


def classify_audio(audio_languages_raw: str | None,
                   file_languages: Iterable[str] | None = None) -> str:
    """Return ``english``, ``no_english`` or ``unknown`` for one episode file.

    mediaInfo audio languages decide when present. Without them (or with only
    und/unk/mul), the release-name languages Sonarr parsed are the fallback:
    "English" there means english, anything else unknown.
    """
    tokens = [t for t in audio_tokens(audio_languages_raw) if t not in IGNORED_TOKENS]
    if any(t in ENGLISH_TOKENS for t in tokens):
        return "english"
    if tokens:
        return "no_english"
    names = [str(n).strip().lower() for n in (file_languages or [])]
    return "english" if "english" in names else "unknown"


def classify_file(episode_file: dict[str, Any]) -> str:
    """classify_audio for a Sonarr episodefile record."""
    media = episode_file.get("mediaInfo") or {}
    langs = [l.get("name", "") for l in episode_file.get("languages") or [] if isinstance(l, dict)]
    return classify_audio(media.get("audioLanguages"), langs)


# --------------------------------------------------------------------------
# Picking a release
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class RuleSettings:
    """The settings the rules use (built from db.Settings by the engine)."""

    dub_pattern: str
    prefer_dual_audio: bool = True
    allow_lower_quality: bool = False
    blocked_qualities: tuple[str, ...] = ("CAM", "TELESYNC", "Unknown")
    max_size_gb_per_episode: float = 8.0
    min_seeders: int = 1
    must_not_contain: tuple[str, ...] = ()

    @property
    def dub_re(self) -> re.Pattern[str]:
        """The dub pattern, compiled case-insensitively."""
        return _compile(self.dub_pattern)


_compiled: dict[str, re.Pattern[str]] = {}


def _compile(pattern: str) -> re.Pattern[str]:
    if pattern not in _compiled:
        _compiled[pattern] = re.compile(pattern, re.IGNORECASE)
    return _compiled[pattern]


@dataclass(frozen=True)
class Target:
    """The episode a release must replace, and its context."""

    season_number: int
    episode_number: int
    absolute_number: int | None = None
    current_quality: dict[str, Any] | None = None   # Sonarr quality.quality of the current file
    season_episode_count: int = 1                     # for per-episode size of season packs
    season_candidates: int = 1                        # candidates in this season this run
    episode_id: int | None = None                     # Sonarr episode id (matches Sonarr's own mapping)


@dataclass
class Verdict:
    """The outcome for one release: a score and reason, or a rejection reason."""

    release: dict[str, Any]
    ok: bool
    reason: str
    score: float = 0.0
    signals: list[str] = field(default_factory=list)

    @property
    def sort_key(self) -> tuple[float, int, str]:
        """Highest score, then more seeders, then newer publish date."""
        return (self.score, int(self.release.get("seeders") or 0),
                str(self.release.get("publishDate") or ""))


def quality_rank(quality: dict[str, Any] | None) -> int:
    """Small ordinal rank from resolution and source (higher is better)."""
    q = (quality or {}).get("quality", quality) or {}
    res = int(q.get("resolution") or 0)
    tier = next((t for r, t in _RES_TIER if res >= r), 0)
    src = _SOURCE_RANK.get(str(q.get("source") or "unknown").lower(), 0)
    return tier * 4 + src


def _languages(release: dict[str, Any]) -> list[str]:
    return [str(l.get("name", "")) for l in release.get("languages") or [] if isinstance(l, dict)]


def mapped_episode_ids(release: dict[str, Any]) -> set[int]:
    """Episode ids Sonarr itself matched the release to (Sonarr v4 sends these)."""
    ids: set[int] = set()
    for value in release.get("episodeIds") or []:
        if isinstance(value, int):
            ids.add(value)
    for info in release.get("mappedEpisodeInfo") or []:
        if isinstance(info, dict) and isinstance(info.get("id"), int):
            ids.add(info["id"])
    if isinstance(release.get("episodeId"), int) and release["episodeId"] > 0:
        ids.add(release["episodeId"])
    return ids


def _season(release: dict[str, Any]) -> Any:
    season = release.get("mappedSeasonNumber")
    return release.get("seasonNumber") if season is None else season


def covers(release: dict[str, Any], target: Target) -> bool:
    """True when the release includes the target episode (or is its season's pack).

    Sonarr's own mapping (episode ids) decides when it's there; that handles
    anime absolute numbering and scene mappings. Otherwise season and episode
    numbers (mapped first), then absolute numbers.
    """
    ids = mapped_episode_ids(release)
    if ids and target.episode_id is not None:
        return target.episode_id in ids
    season = _season(release)
    if release.get("fullSeason"):
        return season == target.season_number
    eps = set(release.get("mappedEpisodeNumbers") or []) | set(release.get("episodeNumbers") or [])
    if season == target.season_number and target.episode_number in eps:
        return True
    if target.absolute_number is not None:
        abs_eps = (set(release.get("mappedAbsoluteEpisodeNumbers") or [])
                   | set(release.get("absoluteEpisodeNumbers") or []))
        if target.absolute_number in abs_eps:
            return True
    return False


def episodes_covered(release: dict[str, Any], target: Target) -> int:
    """How many episodes the release holds (for the per-episode size limit)."""
    ids = mapped_episode_ids(release)
    if ids:
        return len(ids)
    if release.get("fullSeason"):
        return max(target.season_episode_count, 1)
    eps = set(release.get("mappedEpisodeNumbers") or []) | set(release.get("episodeNumbers") or [])
    abs_eps = (set(release.get("mappedAbsoluteEpisodeNumbers") or [])
               | set(release.get("absoluteEpisodeNumbers") or []))
    return max(len(eps), len(abs_eps), 1)


def judge_release(release: dict[str, Any], target: Target, rules: RuleSettings) -> Verdict:
    """Reject a release with the reason, or score it (SPEC dub-picking rules)."""
    title = str(release.get("title") or "")
    langs = _languages(release)
    has_english = "English" in langs
    dub_match = bool(rules.dub_re.search(title))

    def no(reason: str) -> Verdict:
        return Verdict(release, False, reason)

    if SUB_ONLY_RE.search(title) and not dub_match:
        return no("title says English subtitles only")
    if not dub_match and not has_english:
        return no("no sign of English audio (title or languages)")
    if not covers(release, target):
        return no("doesn't include this episode")
    q_name = str(((release.get("quality") or {}).get("quality") or {}).get("name") or "Unknown")
    if q_name.lower() in {b.lower() for b in rules.blocked_qualities}:
        return no(f"quality {q_name} is blocked")
    rank = quality_rank(release.get("quality"))
    if (not rules.allow_lower_quality and target.current_quality is not None
            and rank < quality_rank(target.current_quality)):
        return no(f"quality {q_name} is lower than the current file")
    if str(release.get("protocol") or "").lower() == "torrent":
        seeders = int(release.get("seeders") or 0)
        if seeders < rules.min_seeders:
            return no(f"only {seeders} seeder{'s' if seeders != 1 else ''}")
    size_gb = float(release.get("size") or 0) / 1e9
    per_ep = size_gb / episodes_covered(release, target)
    if per_ep > rules.max_size_gb_per_episode:
        return no(f"{per_ep:.1f} GB per episode is over the {rules.max_size_gb_per_episode:g} GB limit")
    lowered = title.lower()
    for term in rules.must_not_contain:
        if term and term.lower() in lowered:
            return no(f"title contains '{term}'")

    score, signals = 0.0, []
    dual = DUAL_RE.search(title)
    if dual and rules.prefer_dual_audio:
        score += 100
        signals.append(f"title: {dual.group(0)}")
    if has_english:
        score += 60
        signals.append("languages: English")
    if dub_match and not dual:
        score += 40
        signals.append(f"title: {rules.dub_re.search(title).group(0)}")
    elif dub_match and dual and not rules.prefer_dual_audio:
        score += 40
        signals.append(f"title: {dual.group(0)}")
    score += rank * 5
    cf = int(release.get("customFormatScore") or 0)
    score += cf / 10
    if not release.get("rejected"):
        score += 10
    if release.get("fullSeason") and target.season_candidates <= 1:
        score -= 20
    return Verdict(release, True, "; ".join(signals), round(score, 1), signals)


def pick_best(releases: Iterable[dict[str, Any]], target: Target, rules: RuleSettings,
              skip_guids: Iterable[str] = ()) -> tuple[Verdict | None, list[Verdict]]:
    """The best acceptable release (or None) and every verdict, best first."""
    skip = set(skip_guids)
    verdicts = []
    for rel in releases:
        if not isinstance(rel, dict):
            continue
        if rel.get("guid") in skip:
            verdicts.append(Verdict(rel, False, "rejected or failed before"))
            continue
        verdicts.append(judge_release(rel, target, rules))
    good = sorted((v for v in verdicts if v.ok), key=lambda v: v.sort_key, reverse=True)
    bad = [v for v in verdicts if not v.ok]
    return (good[0] if good else None), good + bad


def rule_settings(values: dict[str, Any]) -> RuleSettings:
    """Build RuleSettings from a settings dict (as db.Settings.get returns them)."""
    return RuleSettings(
        dub_pattern=values["dub_pattern"],
        prefer_dual_audio=bool(values["prefer_dual_audio"]),
        allow_lower_quality=bool(values["allow_lower_quality"]),
        blocked_qualities=tuple(values["blocked_qualities"]),
        max_size_gb_per_episode=float(values["max_size_gb_per_episode"]),
        min_seeders=int(values["min_seeders"]),
        must_not_contain=tuple(values["must_not_contain"]))
