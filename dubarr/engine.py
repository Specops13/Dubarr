"""Run logic: series refresh, finding files with no English audio, searching,
the approval worker that grabs approved finds, the grab tracker and the scheduler.

Sonarr writes made from here are only ``grab`` and ``rescan_series``; every
other Sonarr change goes through sonarr_fix with a confirmed preview.
"""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from dubarr import db, rules
from dubarr.sonarr import SonarrClient, SonarrError

log = logging.getLogger("dubarr.engine")

SERIES_REFRESH_EVERY = 300          # seconds (at most once per 5 minutes)
# Sonarr keeps search results for 30 minutes; search again a little before that so a
# grab never lands just after Sonarr has forgotten the release.
RESEARCH_AFTER = timedelta(minutes=25)
FAILED_RETRY_AFTER = timedelta(days=1)
TRACKER_GIVE_UP = timedelta(hours=48)
BACKOFF_AFTER_SEARCHES = 10
MAX_RETRY_DAYS = 60
TICK_SECONDS = 60
SEARCHABLE_STATES = ("candidate", "not_found", "failed")
ACTIVE_FIND_STATES = ("grabbed", "importing", "import_blocked")
SEARCH_NOW_STATES = ("candidate", "not_found", "failed", "unmonitored")
MAX_SAVED_RESULTS = 100

_refresh_lock = threading.Lock()

Notify = Callable[[str, dict[str, Any]], None]


def _noop_notify(_event: str, _data: dict[str, Any]) -> None:
    pass


# --------------------------------------------------------------------------
# Time helpers (UTC in the database)
# --------------------------------------------------------------------------

def iso(dt: datetime) -> str:
    """UTC ISO string, seconds precision."""
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse(ts: str | None) -> datetime | None:
    """Parse a stored or Sonarr timestamp (``Z`` allowed)."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# Sonarr client and the series list
# --------------------------------------------------------------------------

def make_client(settings: db.Settings, **kw: Any) -> SonarrClient:
    """A client from the saved Sonarr URL and API key; SonarrError if not set up."""
    url = settings.get("sonarr_url")
    key = settings.get("sonarr_api_key")
    if not url or not key:
        raise SonarrError("Sonarr isn't set up yet. Add its URL and API key in Settings.")
    return SonarrClient(url, key, **kw)


def poster_url(series: dict[str, Any]) -> str:
    """The poster to show: Sonarr's remote (TheTVDB) poster, https only."""
    url = series.get("remotePoster") or ""
    if not url:
        for img in series.get("images") or []:
            if img.get("coverType") == "poster" and img.get("remoteUrl"):
                url = img["remoteUrl"]
                break
    return url if url.startswith("https://") else ""


def _series_row(s: dict[str, Any]) -> tuple[Any, ...]:
    stats = s.get("statistics") or {}
    lang = s.get("originalLanguage") or {}
    return (int(s["id"]), str(s.get("title") or ""), str(s.get("sortTitle") or s.get("title") or ""),
            s.get("year"), str(s.get("seriesType") or "standard"), str(lang.get("name") or ""),
            poster_url(s), int(bool(s.get("monitored"))), int(stats.get("episodeFileCount") or 0),
            s.get("qualityProfileId"), json.dumps(sorted(int(t) for t in s.get("tags") or [] if isinstance(t, int))))


def refresh_series(conn: sqlite3.Connection, settings: db.Settings, client: SonarrClient,
                   force: bool = False, clock: Callable[[], float] = time.time) -> dict[str, int] | None:
    """Update the series table from Sonarr, at most once per 5 minutes unless forced.

    Keeps each series' watched flag and counts. Series gone from Sonarr are
    kept with ``removed_from_sonarr = 1``. Returns counts, or None when skipped.
    """
    with _refresh_lock:
        last = settings.get("series_refreshed_at") or 0
        if not force and clock() - float(last) < SERIES_REFRESH_EVERY:
            return None
        try:
            items = client.series()
        except SonarrError:
            settings.set_state("sonarr_reachable", False)
            raise
        settings.set_state("sonarr_reachable", True)
        rows = [_series_row(s) for s in items if isinstance(s, dict) and "id" in s]
        ids = {r[0] for r in rows}
        with db.transaction(conn):
            conn.executemany(
                "INSERT INTO series (sonarr_id, title, sort_title, year, series_type, "
                "original_language, poster_url, monitored, episode_file_count, quality_profile_id, "
                "tags_json, removed_from_sonarr) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0) "
                "ON CONFLICT(sonarr_id) DO UPDATE SET title = excluded.title, "
                "sort_title = excluded.sort_title, year = excluded.year, "
                "series_type = excluded.series_type, original_language = excluded.original_language, "
                "poster_url = excluded.poster_url, monitored = excluded.monitored, "
                "episode_file_count = excluded.episode_file_count, "
                "quality_profile_id = excluded.quality_profile_id, tags_json = excluded.tags_json, "
                "removed_from_sonarr = 0", rows)
            known = [r[0] for r in conn.execute(
                "SELECT sonarr_id FROM series WHERE removed_from_sonarr = 0")]
            gone = [sid for sid in known if sid not in ids]
            conn.executemany("UPDATE series SET removed_from_sonarr = 1 WHERE sonarr_id = ?",
                             [(sid,) for sid in gone])
        added = apply_auto_watch(conn, settings, client)
        settings.set_state("series_refreshed_at", clock())
        return {"series": len(rows), "removed": len(gone), "auto_watched": len(added)}


def apply_auto_watch(conn: sqlite3.Connection, settings: db.Settings, client: SonarrClient) -> list[str]:
    """Tick series matching the auto-watch rules; series you unticked by hand stay unticked.

    Returns the titles that were newly ticked.
    """
    want_anime = bool(settings.get("auto_watch_anime"))
    want_tags = {t.strip().lower() for t in settings.get("auto_watch_tags") or [] if t.strip()}
    if not want_anime and not want_tags:
        return []
    tag_ids: set[int] = set()
    if want_tags:
        tag_ids = {int(t["id"]) for t in client.tags()
                   if isinstance(t, dict) and str(t.get("label", "")).strip().lower() in want_tags}
    added = []
    rows = conn.execute("SELECT sonarr_id, title, series_type, original_language, tags_json FROM series "
                        "WHERE watched = 0 AND watch_locked = 0 AND removed_from_sonarr = 0").fetchall()
    for r in rows:
        reason = ""
        if want_anime and (r["series_type"] == "anime" or r["original_language"] == "Japanese"):
            reason = "all anime"
        elif tag_ids and tag_ids & set(json.loads(r["tags_json"] or "[]")):
            reason = "Sonarr tag"
        if reason:
            conn.execute("UPDATE series SET watched = 1, watched_at = ? WHERE sonarr_id = ?",
                         (db.utcnow(), r["sonarr_id"]))
            db.log_activity(conn, "settings", f"Auto-watch ({reason}): started watching {r['title']}",
                            series_id=r["sonarr_id"])
            added.append(r["title"])
    return added


def set_watched(conn: sqlite3.Connection, series_id: int, watched: bool) -> sqlite3.Row | None:
    """Tick or untick a series by hand; returns the row, or None if unknown.

    Unticking by hand stops auto-watch from ticking it again; ticking clears that.
    """
    row = conn.execute("SELECT * FROM series WHERE sonarr_id = ?", (series_id,)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE series SET watched = ?, watched_at = ?, watch_locked = ? WHERE sonarr_id = ?",
                 (int(watched), db.utcnow() if watched else None, 0 if watched else 1, series_id))
    return row


# --------------------------------------------------------------------------
# Scheduling
# --------------------------------------------------------------------------

def next_run_time(now: datetime, last_run: datetime | None, interval_hours: int,
                  run_at_hour: int, tz: ZoneInfo) -> datetime:
    """When the next scheduled run is due (UTC).

    A daily (or every-N-days) interval runs at ``run_at_hour`` local time;
    other intervals run that many hours after the last run (or now).
    """
    if interval_hours % 24 == 0:
        days = interval_hours // 24
        local = now.astimezone(tz)
        candidate = local.replace(hour=run_at_hour, minute=0, second=0, microsecond=0)
        earliest = (last_run + timedelta(hours=interval_hours) - timedelta(hours=1)) if last_run else now
        while candidate <= now or candidate < earliest:
            candidate += timedelta(days=1)
        del days
        return candidate.astimezone(timezone.utc)
    base = last_run or now
    nxt = base + timedelta(hours=interval_hours)
    return nxt if nxt > now else now


# --------------------------------------------------------------------------
# Progress of the current run
# --------------------------------------------------------------------------

@dataclass
class Progress:
    """Live progress for the UI (polled every 2 s)."""

    run_id: int
    trigger: str
    started_at: str
    series_id: int | None = None
    phase: str = "starting"
    current: str = ""
    series_done: int = 0
    series_total: int = 0
    searches: int = 0
    max_searches: int = 0
    candidates: int = 0
    finds: int = 0
    grabs: int = 0
    errors: int = 0
    files_checked: int = 0
    episode_ids: list[int] | None = None


class RunBusy(Exception):
    """A run is already in progress."""


class SonarrDown(Exception):
    """Sonarr can't be reached; the run stops."""


# --------------------------------------------------------------------------
# The engine
# --------------------------------------------------------------------------

class Engine:
    """Owns runs, the approval worker, the grab tracker and the scheduler thread."""

    def __init__(self, database: db.Database, settings: db.Settings, *, tz: str = "America/New_York",
                 client_factory: Callable[[], SonarrClient] | None = None,
                 notify: Notify = _noop_notify,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 sleep: Callable[[float], bool] | None = None,
                 after_run: Callable[[SonarrClient], None] | None = None) -> None:
        self.database = database
        self.settings = settings
        self.tz = ZoneInfo(tz)
        self.client_factory = client_factory or (lambda: make_client(settings))
        self.notify = notify
        self.clock = clock
        self.stop = threading.Event()
        # sleep(seconds) -> False when stopping; tests pass a no-op.
        self.sleep = sleep or (lambda s: not self.stop.wait(s))
        self._run_lock = threading.Lock()
        self.progress: Progress | None = None
        self.last_progress: Progress | None = None
        self._approvals: "queue.Queue[int]" = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._sonarr_was_down = False
        self.after_run = after_run   # read-only checks (the Sonarr profile check)

    @property
    def conn(self) -> sqlite3.Connection:
        """This thread's database connection."""
        return self.database.conn()

    def now(self) -> datetime:
        """Current UTC time (injectable for tests)."""
        return self.clock()

    def log(self, kind: str, message: str, series_id: int | None = None,
            episode_id: int | None = None) -> None:
        """Write one Activity row."""
        db.log_activity(self.conn, kind, message, series_id, episode_id)

    def rule_settings(self) -> rules.RuleSettings:
        """Current rule settings."""
        return rules.rule_settings({k: self.settings.get(k) for k in db.SETTINGS})

    # ------------------------------------------------------------ threads

    def start(self) -> None:
        """Start the scheduler and approval worker threads."""
        for target, name in ((self._scheduler_loop, "scheduler"), (self._approval_loop, "approvals")):
            t = threading.Thread(target=target, name=f"dubarr-{name}", daemon=True)
            t.start()
            self._threads.append(t)
        for row in self.conn.execute("SELECT id FROM finds WHERE status = 'approved' ORDER BY decided_at"):
            self._approvals.put(int(row["id"]))

    def shutdown(self) -> None:
        """Ask the threads to stop."""
        self.stop.set()
        self._approvals.put(-1)

    def _scheduler_loop(self) -> None:
        self.reschedule(keep_if_set=True)
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - never let the scheduler die
                log.exception("scheduler tick failed")
            self.stop.wait(TICK_SECONDS)

    def tick(self) -> None:
        """One scheduler pass: expire old finds, track grabs, read Sonarr health, start a due run."""
        self.expire_pending()
        self.track()
        self.refresh_health()
        due = parse(self.settings.get("next_run_at"))
        if due is not None and self.now() >= due and not self._run_lock.locked():
            try:
                self.run("schedule")
            except RunBusy:
                pass

    def refresh_health(self, client: SonarrClient | None = None, force: bool = False) -> list[dict[str, Any]] | None:
        """Read Sonarr's own health warnings and errors, at most every 5 minutes."""
        state = self.settings.get("sonarr_health") or {}
        if not force and self.now().timestamp() - float(state.get("at") or 0) < SERIES_REFRESH_EVERY:
            return None
        try:
            client = client or self.client_factory()
            items = client.health()
        except SonarrError:
            return None
        keep = [{"type": str(h.get("type", "")).lower(), "source": str(h.get("source") or ""),
                 "message": str(h.get("message") or "")[:300], "wiki": str(h.get("wikiUrl") or "")}
                for h in items if isinstance(h, dict) and str(h.get("type", "")).lower() in ("warning", "error")]
        self.settings.set_state("sonarr_health", {"at": self.now().timestamp(), "items": keep})
        return keep

    def reschedule(self, keep_if_set: bool = False) -> datetime:
        """Work out and store the next scheduled run."""
        current = parse(self.settings.get("next_run_at"))
        if keep_if_set and current is not None:
            return current
        nxt = next_run_time(self.now(), parse(self.settings.get("last_run_at")),
                            int(self.settings.get("check_interval_hours")),
                            int(self.settings.get("run_at_hour")), self.tz)
        self.settings.set_state("next_run_at", iso(nxt))
        return nxt

    # ------------------------------------------------------------ runs

    def is_running(self) -> bool:
        """True while a run is in progress."""
        return self._run_lock.locked()

    def start_run(self, trigger: str = "manual", series_id: int | None = None,
                  episode_ids: list[int] | None = None) -> int:
        """Start a run in a background thread; returns its id. RunBusy if one is running.

        With ``episode_ids`` (Search now) only those episodes are searched, ignoring
        cooldowns and the per-run limit.
        """
        if not self._run_lock.acquire(blocking=False):
            raise RunBusy()
        try:
            run_id = self._new_run(trigger, series_id, episode_ids)
        except BaseException:
            self._run_lock.release()
            raise
        threading.Thread(target=self._run_body, args=(run_id, trigger, series_id, True),
                         name="dubarr-run", daemon=True).start()
        return run_id

    def run(self, trigger: str = "manual", series_id: int | None = None,
            episode_ids: list[int] | None = None) -> int:
        """Run now in this thread (scheduler and tests). RunBusy if one is running."""
        if not self._run_lock.acquire(blocking=False):
            raise RunBusy()
        try:
            run_id = self._new_run(trigger, series_id, episode_ids)
        except BaseException:
            self._run_lock.release()
            raise
        self._run_body(run_id, trigger, series_id, True)
        return run_id

    def _new_run(self, trigger: str, series_id: int | None, episode_ids: list[int] | None = None) -> int:
        cur = self.conn.execute("INSERT INTO runs (started_at, trigger, series_id) VALUES (?, ?, ?)",
                                (iso(self.now()), trigger, series_id))
        run_id = int(cur.lastrowid)
        self.progress = Progress(run_id, trigger, iso(self.now()), series_id,
                                 max_searches=int(self.settings.get("max_searches_per_run")),
                                 episode_ids=list(episode_ids) if episode_ids else None)
        return run_id

    def _run_body(self, run_id: int, trigger: str, series_id: int | None, release: bool) -> None:
        p = self.progress
        assert p is not None
        summary = ""
        try:
            self.log("run", f"Run started ({'Check now' if trigger == 'manual' else 'scheduled'})"
                     + (" for one episode" if p.episode_ids else " for one series" if series_id else ""),
                     series_id)
            summary = self._do_run(p, series_id)
            if self._sonarr_was_down:
                self._sonarr_was_down = False
                self.notify("sonarr_status", {"up": True})
        except SonarrDown as err:
            summary = f"Stopped: {err}"
            p.errors += 1
            self.log("fail", f"Run stopped: {err}")
            if not self._sonarr_was_down:
                self._sonarr_was_down = True
                self.notify("sonarr_status", {"up": False, "error": str(err)})
        except Exception as err:  # noqa: BLE001
            log.exception("run %s failed", run_id)
            summary = f"Stopped by an internal error: {err}"
            p.errors += 1
            self.log("fail", f"Run stopped by an internal error (details in the container log)")
        finally:
            self.conn.execute(
                "UPDATE runs SET finished_at = ?, series_checked = ?, files_checked = ?, candidates = ?, "
                "searches = ?, finds = ?, grabs = ?, errors = ?, summary = ? WHERE id = ?",
                (iso(self.now()), p.series_done, p.files_checked, p.candidates, p.searches, p.finds,
                 p.grabs, p.errors, summary, run_id))
            self.log("run", f"Run finished: {summary}")
            self.last_progress, self.progress = p, None
            if trigger == "schedule" or series_id is None:
                self.settings.set_state("last_run_at", iso(self.now()))
            if trigger == "schedule":
                self.reschedule()
            if release:
                self._run_lock.release()

    def _do_run(self, p: Progress, series_id: int | None) -> str:
        try:
            client = self.client_factory()
        except SonarrError as err:
            raise SonarrDown(err.message) from None
        p.phase = "refreshing series"
        try:
            refresh_series(self.conn, self.settings, client,
                           clock=lambda: self.now().timestamp())
        except SonarrError as err:
            raise SonarrDown(err.message) from None
        self.expire_pending()
        sql = "SELECT * FROM series WHERE watched = 1 AND removed_from_sonarr = 0"
        args: tuple[Any, ...] = ()
        if series_id is not None:
            sql, args = "SELECT * FROM series WHERE sonarr_id = ? AND removed_from_sonarr = 0", (series_id,)
        series = self.conn.execute(sql + " ORDER BY sort_title COLLATE NOCASE", args).fetchall()
        p.series_total = len(series)
        p.phase = "checking files"
        for s in series:
            p.current = s["title"]
            try:
                p.files_checked += self.sync_series(client, s)
            except SonarrError as err:
                if err.status is None:
                    raise SonarrDown(err.message) from None
                p.errors += 1
                self.log("fail", f"Couldn't read {s['title']} from Sonarr: {err.message}", s["sonarr_id"])
            p.series_done += 1
        p.phase = "searching"
        ids = [s["sonarr_id"] for s in series]
        self.search_candidates(client, p, ids, only=p.episode_ids)
        self.refresh_health(client, force=True)
        if self.after_run is not None:
            p.phase = "checking Sonarr profiles"
            try:
                self.after_run(client)
            except SonarrError as err:
                log.info("profile check skipped: %s", err.message)
        p.phase = "done"
        p.current = ""
        if p.finds and self.settings.get("require_approval"):
            self._notify_new_finds()
        self.notify("run_summary", asdict(p))
        return (f"{p.series_done} series, {p.files_checked} files checked, {p.candidates} without English, "
                f"{p.searches} searches, {p.finds} found, {p.grabs} grabbed"
                + (f", {p.errors} errors" if p.errors else ""))

    # ------------------------------------------------------------ files

    def sync_series(self, client: SonarrClient, s: sqlite3.Row) -> int:
        """Read a series' episodes and files from Sonarr and classify their audio.

        Returns how many files were checked.
        """
        sid = int(s["sonarr_id"])
        files = {int(f["id"]): f for f in client.episode_files(sid) if isinstance(f, dict)}
        episodes = [e for e in client.episodes(sid) if isinstance(e, dict)]
        search_unknown = bool(self.settings.get("search_unknown"))
        skip_unmonitored = bool(self.settings.get("skip_unmonitored"))
        series_monitored = bool(s["monitored"])
        counts = {"english": 0, "no_english": 0, "unknown": 0}
        now = iso(self.now())
        with db.transaction(self.conn):
            for ep in episodes:
                fid = int(ep.get("episodeFileId") or 0)
                f = files.get(fid) if ep.get("hasFile", bool(fid)) else None
                if f is None:
                    continue
                audio_class = rules.classify_file(f)
                counts[audio_class] += 1
                media = f.get("mediaInfo") or {}
                quality = json.dumps((f.get("quality") or {}).get("quality") or {})
                old = self.conn.execute("SELECT * FROM episodes WHERE sonarr_episode_id = ?",
                                        (int(ep["id"]),)).fetchone()
                needs_dub = audio_class == "no_english" or (audio_class == "unknown" and search_unknown)
                unmonitored = skip_unmonitored and not (series_monitored and ep.get("monitored", True))
                state = self._next_state(old, needs_dub, fid, unmonitored)
                self.conn.execute(
                    "INSERT INTO episodes (sonarr_episode_id, series_id, season_number, episode_number, "
                    "absolute_episode_number, title, episode_file_id, file_relative_path, file_size, "
                    "file_quality, audio_languages_raw, audio_class, state) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(sonarr_episode_id) DO UPDATE SET season_number = excluded.season_number, "
                    "episode_number = excluded.episode_number, "
                    "absolute_episode_number = excluded.absolute_episode_number, title = excluded.title, "
                    "episode_file_id = excluded.episode_file_id, "
                    "file_relative_path = excluded.file_relative_path, file_size = excluded.file_size, "
                    "file_quality = excluded.file_quality, audio_languages_raw = excluded.audio_languages_raw, "
                    "audio_class = excluded.audio_class, state = excluded.state",
                    (int(ep["id"]), sid, ep.get("seasonNumber"), ep.get("episodeNumber"),
                     ep.get("absoluteEpisodeNumber"), ep.get("title"), fid, f.get("relativePath"),
                     f.get("size"), quality, media.get("audioLanguages"), audio_class, state))
                if old is not None and old["state"] == "pending" and state != "pending":
                    why = "the file has English audio now" if not needs_dub else "not monitored in Sonarr"
                    self._expire_finds_for(int(ep["id"]), why)
            self.conn.execute(
                "UPDATE series SET last_checked_at = ?, english_files = ?, missing_english_files = ?, "
                "unknown_files = ? WHERE sonarr_id = ?",
                (now, counts["english"], counts["no_english"], counts["unknown"], sid))
        return sum(counts.values())

    @staticmethod
    def _next_state(old: sqlite3.Row | None, needs_dub: bool, file_id: int,
                    unmonitored: bool = False) -> str:
        """Episode state after reading its file again.

        Grabs already under way are left to the tracker; an episode Sonarr doesn't
        monitor is set aside (``unmonitored``) instead of searched.
        """
        state = old["state"] if old is not None else None
        if state == "skipped":
            return "skipped"
        if not needs_dub:
            return "upgraded" if state in ("grabbed", "importing", "import_blocked", "upgraded") else "ok"
        if state in ("grabbed", "importing", "import_blocked"):
            return state
        if unmonitored:
            return "unmonitored"
        if state in (None, "ok", "upgraded", "unmonitored"):
            return "candidate"
        return state

    def _expire_finds_for(self, episode_id: int, why: str) -> None:
        """Expire pending finds that include this episode; the pack's other episodes go back to searching."""
        now = iso(self.now())
        for f in self.conn.execute("SELECT * FROM finds WHERE status = 'pending'").fetchall():
            ids = self._episode_ids(f)
            if episode_id not in ids:
                continue
            self.conn.execute("UPDATE finds SET status = 'expired', resolved_at = ?, error = ? WHERE id = ?",
                              (now, why, f["id"]))
            others = [i for i in ids if i != episode_id]
            if others:
                marks = ",".join("?" * len(others))
                self.conn.execute(f"UPDATE episodes SET state = 'candidate' WHERE state = 'pending' "
                                  f"AND sonarr_episode_id IN ({marks})", others)

    # ------------------------------------------------------------ searching

    def due_candidates(self, series_ids: list[int]) -> list[sqlite3.Row]:
        """Episodes to search now: not in cooldown, not pending, grabbed or skipped."""
        if not series_ids:
            return []
        marks = ",".join("?" * len(series_ids))
        return self.conn.execute(
            f"SELECT e.*, s.title AS series_title FROM episodes e JOIN series s "
            f"ON s.sonarr_id = e.series_id WHERE e.series_id IN ({marks}) "
            f"AND e.state IN ('candidate', 'not_found', 'failed') "
            f"AND (e.next_search_after IS NULL OR e.next_search_after <= ?) "
            f"ORDER BY e.last_searched_at IS NOT NULL, e.last_searched_at, e.series_id, "
            f"e.season_number, e.episode_number",
            (*series_ids, iso(self.now()))).fetchall()

    def skip_guids(self, episode_ids: list[int]) -> set[str]:
        """GUIDs never to offer again for these episodes (rejected or failed)."""
        if not episode_ids:
            return set()
        marks = ",".join("?" * len(episode_ids))
        rows = self.conn.execute(
            f"SELECT guid FROM finds WHERE status IN ('rejected', 'failed') AND episode_id IN ({marks})",
            episode_ids).fetchall()
        return {r["guid"] for r in rows}

    def _target(self, ep: sqlite3.Row, season_count: int, season_candidates: int) -> rules.Target:
        quality = json.loads(ep["file_quality"] or "null")
        return rules.Target(season_number=int(ep["season_number"] or 0),
                            episode_number=int(ep["episode_number"] or 0),
                            absolute_number=ep["absolute_episode_number"],
                            current_quality=quality or None,
                            season_episode_count=season_count, season_candidates=season_candidates,
                            episode_id=int(ep["sonarr_episode_id"]))

    def save_results(self, episode_ids: list[int], kind: str, total: int, verdicts: list[rules.Verdict],
                     best: rules.Verdict | None) -> None:
        """Keep every result of the latest search for these episodes, with Dubarr's verdict."""
        rows = []
        for v in verdicts[:MAX_SAVED_RESULTS]:
            r = v.release
            rows.append({
                "title": r.get("title"), "indexer": r.get("indexer"), "protocol": r.get("protocol"),
                "quality": ((r.get("quality") or {}).get("quality") or {}).get("name"),
                "size": r.get("size"), "seeders": r.get("seeders"),
                "languages": [l.get("name") for l in r.get("languages") or [] if isinstance(l, dict)],
                "ok": v.ok, "picked": best is not None and v is best, "score": v.score if v.ok else None,
                "reason": v.reason, "sonarr_rejections": list(r.get("rejections") or []),
                "full_season": bool(r.get("fullSeason"))})
        data = json.dumps(rows)
        now = iso(self.now())
        self.conn.executemany(
            "INSERT INTO search_results (episode_id, ts, kind, total, results_json) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(episode_id) DO UPDATE SET ts = excluded.ts, kind = excluded.kind, "
            "total = excluded.total, results_json = excluded.results_json",
            [(int(eid), now, kind, int(total), data) for eid in episode_ids])

    def search_candidates(self, client: SonarrClient, p: Progress, series_ids: list[int],
                          only: list[int] | None = None) -> None:
        """Search for due candidates, within the per-run limit and delay.

        ``only`` (Search now) searches just those episodes, one by one, ignoring
        cooldowns and the limit.
        """
        if only:
            marks = ",".join("?" * len(only))
            due = self.conn.execute(
                f"SELECT e.*, s.title AS series_title FROM episodes e JOIN series s ON s.sonarr_id = e.series_id "
                f"WHERE e.sonarr_episode_id IN ({marks}) AND e.state IN {SEARCH_NOW_STATES}", only).fetchall()
        else:
            due = self.due_candidates(series_ids)
        p.candidates = len(due)
        limit = len(due) if only else int(self.settings.get("max_searches_per_run"))
        delay = int(self.settings.get("search_delay_seconds"))
        threshold = int(self.settings.get("season_pack_threshold"))
        rule = self.rule_settings()
        groups: dict[tuple[int, int], list[sqlite3.Row]] = {}
        for ep in due:
            groups.setdefault((ep["series_id"], ep["season_number"]), []).append(ep)
        season_sizes = {key: self._season_size(*key) for key in groups}
        done: set[int] = set()

        def can_search() -> bool:
            return p.searches < limit and not self.stop.is_set()

        def pause() -> bool:
            if p.searches and delay:
                return self.sleep(delay)
            return not self.stop.is_set()

        # Season packs first, where enough episodes of one season need a dub.
        for (sid, season), eps in groups.items():
            if only or len(eps) < threshold or not season or not can_search():
                continue
            if not pause():
                return
            p.current = f"{eps[0]['series_title']} season {season}"
            p.searches += 1
            try:
                releases = client.season_releases(sid, season)
            except SonarrError as err:
                self._search_error(p, eps, err)
                continue
            packs = [r for r in releases if isinstance(r, dict) and r.get("fullSeason")]
            best_q = max(eps, key=lambda e: rules.quality_rank(json.loads(e["file_quality"] or "null")))
            target = self._target(best_q, season_sizes[(sid, season)], len(eps))
            best, pack_verdicts = rules.pick_best(packs, target, rule,
                                                  self.skip_guids([e["sonarr_episode_id"] for e in eps]))
            if best is not None:
                self.save_results([e["sonarr_episode_id"] for e in eps], "season", len(releases), pack_verdicts, best)
                self._record_find(client, p, eps, best, season)
                done.update(e["sonarr_episode_id"] for e in eps)
        # Then single episodes.
        for ep in due:
            if ep["sonarr_episode_id"] in done:
                continue
            if not can_search():
                break
            if not pause():
                return
            key = (ep["series_id"], ep["season_number"])
            p.current = f"{ep['series_title']} S{int(ep['season_number'] or 0):02d}E{int(ep['episode_number'] or 0):02d}"
            p.searches += 1
            try:
                releases = client.episode_releases(int(ep["sonarr_episode_id"]))
            except SonarrError as err:
                self._search_error(p, [ep], err)
                continue
            target = self._target(ep, season_sizes.get(key, 1), len(groups.get(key, [ep])))
            best, verdicts = rules.pick_best(releases, target, rule, self.skip_guids([ep["sonarr_episode_id"]]))
            self.save_results([ep["sonarr_episode_id"]], "episode", len(releases), verdicts, best)
            if best is None:
                self._not_found(ep, len(releases), verdicts)
            else:
                self._record_find(client, p, [ep], best, None)

    def _season_size(self, series_id: int, season: int) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM episodes WHERE series_id = ? AND season_number = ?",
                                (series_id, season)).fetchone()
        return max(int(row[0]), 1)

    def _search_error(self, p: Progress, eps: list[sqlite3.Row], err: SonarrError) -> None:
        if err.status is None:
            raise SonarrDown(err.message)
        p.errors += 1
        for ep in eps:
            self.conn.execute("UPDATE episodes SET last_error = ?, last_searched_at = ? "
                              "WHERE sonarr_episode_id = ?", (err.message, iso(self.now()), ep["sonarr_episode_id"]))
        self.log("fail", f"Search failed for {eps[0]['series_title']}: {err.message}", eps[0]["series_id"])

    def _not_found(self, ep: sqlite3.Row, n_results: int, verdicts: list[rules.Verdict]) -> None:
        count = int(ep["search_count"] or 0) + 1
        days = int(self.settings.get("retry_days"))
        if count > BACKOFF_AFTER_SEARCHES:
            days = min(days * 2 ** (count - BACKOFF_AFTER_SEARCHES), MAX_RETRY_DAYS)
        why = f"{n_results} results, none usable"
        if verdicts:
            reasons = sorted({v.reason for v in verdicts if not v.ok})
            why += " (" + "; ".join(reasons[:3]) + ")"
        self.conn.execute(
            "UPDATE episodes SET state = 'not_found', search_count = ?, last_searched_at = ?, "
            "next_search_after = ?, last_error = ? WHERE sonarr_episode_id = ?",
            (count, iso(self.now()), iso(self.now() + timedelta(days=days)),
             why if n_results else "no results", ep["sonarr_episode_id"]))

    def _record_find(self, client: SonarrClient, p: Progress, eps: list[sqlite3.Row],
                     verdict: rules.Verdict, season: int | None) -> int:
        rel = verdict.release
        now = iso(self.now())
        ep_ids = [int(e["sonarr_episode_id"]) for e in eps]
        quality = ((rel.get("quality") or {}).get("quality") or {}).get("name")
        cur = self.conn.execute(
            "INSERT INTO finds (episode_id, series_id, created_at, release_title, guid, indexer_id, indexer, "
            "protocol, size, quality_name, languages_json, custom_format_score, seeders, score, reason, "
            "status, episode_ids_json, season_number, full_season, sonarr_rejections_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (ep_ids[0], eps[0]["series_id"], now, rel.get("title"), rel.get("guid"), rel.get("indexerId"),
             rel.get("indexer"), rel.get("protocol"), rel.get("size"), quality,
             json.dumps([l.get("name") for l in rel.get("languages") or [] if isinstance(l, dict)]),
             rel.get("customFormatScore"), rel.get("seeders"), verdict.score, verdict.reason,
             json.dumps(ep_ids), season if season is not None else eps[0]["season_number"],
             int(bool(rel.get("fullSeason"))), json.dumps(rel.get("rejections") or [])))
        find_id = int(cur.lastrowid)
        marks = ",".join("?" * len(ep_ids))
        self.conn.execute(
            f"UPDATE episodes SET state = 'pending', last_searched_at = ?, search_count = search_count + 1, "
            f"last_error = NULL WHERE sonarr_episode_id IN ({marks})", (now, *ep_ids))
        p.finds += 1
        label = self.find_label(find_id)
        self.log("find", f"Found {rel.get('title')} for {label} ({verdict.reason})",
                 eps[0]["series_id"], ep_ids[0])
        if not self.settings.get("require_approval"):
            if rel.get("rejected"):
                self.log("find", f"Waiting for approval: Sonarr rejects {rel.get('title')} "
                                 f"({'; '.join(rel.get('rejections') or [])})", eps[0]["series_id"], ep_ids[0])
            elif self.grab(client, find_id):
                p.grabs += 1
        return find_id

    def find_label(self, find_id: int) -> str:
        """'Series S01E05' or 'Series season 1 (4 episodes)'."""
        f = self.conn.execute(
            "SELECT f.*, s.title AS series_title FROM finds f JOIN series s ON s.sonarr_id = f.series_id "
            "WHERE f.id = ?", (find_id,)).fetchone()
        ids = json.loads(f["episode_ids_json"] or "[]") or [f["episode_id"]]
        if len(ids) > 1 or f["full_season"]:
            return f"{f['series_title']} season {f['season_number']} ({len(ids)} episodes)"
        ep = self.conn.execute("SELECT season_number, episode_number FROM episodes WHERE sonarr_episode_id = ?",
                               (ids[0],)).fetchone()
        if ep is None:
            return f["series_title"]
        return f"{f['series_title']} S{int(ep[0] or 0):02d}E{int(ep[1] or 0):02d}"

    def _notify_new_finds(self) -> None:
        rows = self.conn.execute(
            "SELECT id, release_title, quality_name, size FROM finds WHERE status = 'pending' "
            "ORDER BY created_at DESC").fetchall()
        lines = [{"label": self.find_label(r["id"]), "title": r["release_title"],
                  "quality": r["quality_name"], "size": r["size"]} for r in rows[:10]]
        self.notify("new_finds", {"count": len(rows), "lines": lines})

    # ------------------------------------------------------------ grabbing

    def _episode_ids(self, f: sqlite3.Row) -> list[int]:
        return json.loads(f["episode_ids_json"] or "[]") or [int(f["episode_id"])]

    def _set_episodes(self, f: sqlite3.Row, state: str, **extra: Any) -> None:
        ids = self._episode_ids(f)
        marks = ",".join("?" * len(ids))
        sets = ", ".join(["state = ?"] + [f"{k} = ?" for k in extra])
        self.conn.execute(f"UPDATE episodes SET {sets} WHERE sonarr_episode_id IN ({marks})",
                          (state, *extra.values(), *ids))

    def grab(self, client: SonarrClient, find_id: int,
             send: Callable[..., Any] | None = None) -> bool:
        """Send a grab to Sonarr for a find; True when Sonarr accepted it.

        ``send`` replaces the plain grab (sonarr_fix passes its confirmed Grab anyway).
        """
        f = self.conn.execute("SELECT * FROM finds WHERE id = ?", (find_id,)).fetchone()
        now = iso(self.now())
        try:
            ids = json.loads(f["episode_ids_json"] or "[]") or [f["episode_id"]]
            single = None if (len(ids) > 1 or f["full_season"]) else int(ids[0])
            (send or client.grab)(f["guid"], int(f["indexer_id"]), int(f["series_id"]), single)
        except SonarrError as err:
            self.conn.execute("UPDATE finds SET status = 'failed', error = ?, resolved_at = ? WHERE id = ?",
                              (err.message, now, find_id))
            self._set_episodes(f, "candidate", last_error=err.message)
            self.log("fail", f"Grab failed for {self.find_label(find_id)}: {err.message}",
                     f["series_id"], f["episode_id"])
            self.notify("failed", {"label": self.find_label(find_id), "error": err.message})
            if err.status is None:
                raise SonarrDown(err.message) from None
            return False
        self.conn.execute("UPDATE finds SET status = 'grabbed', grabbed_at = ?, error = NULL WHERE id = ?",
                          (now, find_id))
        self._set_episodes(f, "grabbed")
        label = self.find_label(find_id)
        self.log("grab", f"Sent {f['release_title']} to Sonarr for {label}", f["series_id"], f["episode_id"])
        self.notify("grab", {"label": label, "title": f["release_title"], "indexer": f["indexer"]})
        return True

    # ------------------------------------------------------------ approvals

    def approve(self, find_id: int, user: str) -> None:
        """Queue a pending find for grabbing (the worker grabs it shortly)."""
        n = self.conn.execute("UPDATE finds SET status = 'approved', decided_at = ? "
                              "WHERE id = ? AND status = 'pending'", (iso(self.now()), find_id)).rowcount
        if not n:
            raise ValueError("That find isn't waiting for approval any more")
        self.log("find", f"{user} approved {self.find_label(find_id)}")
        self._approvals.put(find_id)

    def reject(self, find_id: int, user: str) -> None:
        """Never offer this release for this episode again; the episode is searched again later."""
        f = self.conn.execute("SELECT * FROM finds WHERE id = ? AND status = 'pending'", (find_id,)).fetchone()
        if f is None:
            raise ValueError("That find isn't waiting for approval any more")
        now = iso(self.now())
        self.conn.execute("UPDATE finds SET status = 'rejected', decided_at = ?, resolved_at = ? WHERE id = ?",
                          (now, now, find_id))
        self._set_episodes(f, "candidate")
        self.log("find", f"{user} rejected {f['release_title']} for {self.find_label(find_id)}")

    def skip_episodes(self, episode_ids: list[int], user: str, skip: bool = True) -> int:
        """Skip (never search) or unskip episodes; pending finds for them expire."""
        if not episode_ids:
            return 0
        marks = ",".join("?" * len(episode_ids))
        now = iso(self.now())
        if skip:
            n = self.conn.execute(f"UPDATE episodes SET state = 'skipped' WHERE sonarr_episode_id IN ({marks})",
                                  episode_ids).rowcount
            for f in self.conn.execute("SELECT * FROM finds WHERE status = 'pending'").fetchall():
                if set(self._episode_ids(f)) & set(episode_ids):
                    self.conn.execute("UPDATE finds SET status = 'expired', resolved_at = ?, error = ? "
                                      "WHERE id = ?", (now, "episode skipped", f["id"]))
                    others = [i for i in self._episode_ids(f) if i not in episode_ids]
                    if others:
                        om = ",".join("?" * len(others))
                        self.conn.execute(f"UPDATE episodes SET state = 'candidate' WHERE sonarr_episode_id IN ({om}) "
                                          "AND state = 'pending'", others)
        else:
            n = self.conn.execute(
                f"UPDATE episodes SET state = CASE WHEN audio_class = 'english' THEN 'ok' ELSE 'candidate' END, "
                f"next_search_after = NULL WHERE state = 'skipped' AND sonarr_episode_id IN ({marks})",
                episode_ids).rowcount
        self.log("find", f"{user} {'skipped' if skip else 'unskipped'} {n} episode{'s' if n != 1 else ''}")
        return n

    def retry_episode(self, episode_id: int) -> bool:
        """Search this episode on the next run, ignoring its cooldown."""
        return bool(self.conn.execute(
            "UPDATE episodes SET state = 'candidate', next_search_after = NULL "
            "WHERE sonarr_episode_id = ? AND state IN ('not_found', 'failed', 'candidate')",
            (episode_id,)).rowcount)

    def _approval_loop(self) -> None:
        while not self.stop.is_set():
            find_id = self._approvals.get()
            if find_id < 0 or self.stop.is_set():
                return
            try:
                self.process_approval(find_id)
            except Exception:  # noqa: BLE001
                log.exception("approval of find %s failed", find_id)

    def process_approval(self, find_id: int, client: SonarrClient | None = None) -> str:
        """Grab one approved find, searching again first if it is older than 30 minutes.

        Returns the find's new status.
        """
        f = self.conn.execute("SELECT * FROM finds WHERE id = ?", (find_id,)).fetchone()
        if f is None or f["status"] != "approved":
            return f["status"] if f else "missing"
        try:
            client = client or self.client_factory()
        except SonarrError as err:
            self.conn.execute("UPDATE finds SET status = 'pending', error = ? WHERE id = ?", (err.message, find_id))
            return "pending"
        fresh = self.refresh_release(client, find_id)
        if fresh != "ok":
            return fresh
        try:
            ok = self.grab(client, find_id)
        except SonarrDown:
            return "failed"
        return "grabbed" if ok else "failed"

    def refresh_release(self, client: SonarrClient, find_id: int) -> str:
        """Search again if the find is older than 30 minutes, so Sonarr has it in its cache.

        Returns "ok", "expired" (the release is gone; the episode is searched again later)
        or "pending" (the search failed; the find waits).
        """
        f = self.conn.execute("SELECT * FROM finds WHERE id = ?", (find_id,)).fetchone()
        created = parse(f["created_at"]) or self.now()
        if self.now() - created <= RESEARCH_AFTER:
            return "ok"
        try:
            if f["full_season"]:
                releases = client.season_releases(int(f["series_id"]), int(f["season_number"]))
            else:
                releases = client.episode_releases(int(f["episode_id"]))
        except SonarrError as err:
            self.conn.execute("UPDATE finds SET status = 'pending', error = ? WHERE id = ?",
                              (f"Couldn't search again: {err.message}", find_id))
            return "pending"
        same = next((r for r in releases if isinstance(r, dict) and r.get("title") == f["release_title"]), None)
        if same is None:
            now = iso(self.now())
            self.conn.execute("UPDATE finds SET status = 'expired', resolved_at = ?, error = ? WHERE id = ?",
                              (now, "the release is no longer offered by the indexer", find_id))
            self._set_episodes(f, "candidate", next_search_after=None)
            self.log("find", f"{f['release_title']} is no longer offered; {self.find_label(find_id)} "
                             "will be searched again", f["series_id"], f["episode_id"])
            return "expired"
        self.conn.execute("UPDATE finds SET guid = ?, indexer_id = ?, created_at = ?, "
                          "sonarr_rejections_json = ? WHERE id = ?",
                          (same.get("guid"), same.get("indexerId"), iso(self.now()),
                           json.dumps(same.get("rejections") or []), find_id))
        delay = int(self.settings.get("search_delay_seconds"))
        if delay:
            self.sleep(min(delay, 5))
        return "ok"

    def expire_pending(self) -> int:
        """Pending finds older than pending_expiry_days expire; episodes go back to candidate."""
        days = int(self.settings.get("pending_expiry_days"))
        cutoff = iso(self.now() - timedelta(days=days))
        rows = self.conn.execute("SELECT * FROM finds WHERE status = 'pending' AND created_at < ?",
                                 (cutoff,)).fetchall()
        for f in rows:
            self.conn.execute("UPDATE finds SET status = 'expired', resolved_at = ?, error = ? WHERE id = ?",
                              (iso(self.now()), f"not approved within {days} days", f["id"]))
            self._set_episodes(f, "candidate")
        if rows:
            self.log("find", f"{len(rows)} pending find{'s' if len(rows) != 1 else ''} expired after {days} days")
        return len(rows)

    # ------------------------------------------------------------ tracking grabs

    def track(self, client: SonarrClient | None = None) -> int:
        """Follow grabbed finds through Sonarr history and queue. Returns how many changed."""
        active = self.conn.execute(
            f"SELECT * FROM finds WHERE status IN {ACTIVE_FIND_STATES} ORDER BY grabbed_at").fetchall()
        if not active:
            return 0
        try:
            client = client or self.client_factory()
        except SonarrError:
            return 0
        changed = 0
        queues: dict[int, list[dict[str, Any]]] = {}
        for f in active:
            try:
                changed += self._track_one(client, f, queues)
            except SonarrError as err:
                log.info("tracker: Sonarr unavailable (%s)", err.message)
                return changed
        return changed

    def _track_one(self, client: SonarrClient, f: sqlite3.Row, queues: dict[int, list[dict[str, Any]]]) -> int:
        now = self.now()
        grabbed_at = parse(f["grabbed_at"]) or now
        download_id = f["download_id"]
        history = client.history(int(f["episode_id"]))
        if not download_id:
            for h in history:
                data = h.get("data") or {}
                if h.get("eventType") == "grabbed" and (h.get("sourceTitle") == f["release_title"]
                                                       or data.get("guid") == f["guid"]):
                    download_id = h.get("downloadId")
                    break
            if download_id:
                self.conn.execute("UPDATE finds SET download_id = ? WHERE id = ?", (download_id, f["id"]))
        events = [h for h in history if download_id and h.get("downloadId") == download_id]
        kinds = {h.get("eventType") for h in events}
        if "downloadFolderImported" in kinds:
            return self._resolve(f, "imported", "upgraded", None)
        if "downloadFailed" in kinds or "downloadIgnored" in kinds:
            msg = next((str((h.get("data") or {}).get("message") or "") for h in events
                        if h.get("eventType") in ("downloadFailed", "downloadIgnored")), "")
            return self._resolve(f, "failed", "failed", msg or "Sonarr reported the download failed")
        if download_id:
            sid = int(f["series_id"])
            if sid not in queues:
                queues[sid] = client.queue(sid)
            item = next((q for q in queues[sid] if q.get("downloadId") == download_id), None)
            if item is not None:
                state = str(item.get("trackedDownloadState") or "")
                messages = "; ".join(m for sm in item.get("statusMessages") or []
                                     for m in ([sm.get("title")] + list(sm.get("messages") or [])) if m)
                if state in ("importBlocked", "importPending") and item.get("trackedDownloadStatus") in ("warning", "error"):
                    if f["status"] != "import_blocked":
                        self.conn.execute("UPDATE finds SET status = 'import_blocked', error = ? WHERE id = ?",
                                          (messages or "Sonarr won't import it", f["id"]))
                        self._set_episodes(f, "import_blocked")
                        label = self.find_label(f["id"])
                        self.log("fail", f"Sonarr won't import {f['release_title']} for {label}: {messages}",
                                 f["series_id"], f["episode_id"])
                        self.notify("import_blocked", {"label": label, "error": messages, "find_id": f["id"]})
                        return 1
                    return 0
                if state in ("failed", "failedPending"):
                    return self._resolve(f, "failed", "failed", messages or item.get("errorMessage") or "download failed")
                if f["status"] == "grabbed":
                    self.conn.execute("UPDATE finds SET status = 'importing' WHERE id = ?", (f["id"],))
                    self._set_episodes(f, "importing")
                    return 1
                return 0
        if f["status"] != "import_blocked" and now - grabbed_at > TRACKER_GIVE_UP:
            return self._resolve(f, "failed", "failed", "no import within 48 h")
        return 0

    def _resolve(self, f: sqlite3.Row, status: str, episode_state: str, error: str | None) -> int:
        now = self.now()
        self.conn.execute("UPDATE finds SET status = ?, resolved_at = ?, error = ? WHERE id = ?",
                          (status, iso(now), error, f["id"]))
        label = self.find_label(f["id"])
        if status == "imported":
            self._set_episodes(f, episode_state)
            self.log("import", f"Sonarr imported {f['release_title']} for {label}", f["series_id"], f["episode_id"])
            self.notify("imported", {"label": label, "title": f["release_title"], "series_id": f["series_id"],
                                     "episode_ids": self._episode_ids(f)})
        else:
            self._set_episodes(f, episode_state, next_search_after=iso(now + FAILED_RETRY_AFTER),
                               last_error=error)
            self.log("fail", f"{f['release_title']} for {label} failed: {error}", f["series_id"], f["episode_id"])
            self.notify("failed", {"label": label, "error": error})
        return 1


def imported_audio(client: SonarrClient, series_id: int, episode_ids: list[int]) -> str | None:
    """Audio languages Sonarr now reports for these episodes' files, e.g. "jpn/eng"."""
    wanted = {int(e["episodeFileId"]) for e in client.episodes(int(series_id))
              if int(e.get("id", 0)) in set(episode_ids) and e.get("episodeFileId")}
    langs = sorted({(f.get("mediaInfo") or {}).get("audioLanguages") or "unknown"
                    for f in client.episode_files(int(series_id)) if int(f.get("id", 0)) in wanted})
    return ", ".join(langs) or None
