"""Run logic. For now: building the Sonarr client and keeping the series list fresh.

Runs, candidate search and the grab tracker arrive with the scheduler.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from typing import Any, Callable

from dubarr import db
from dubarr.sonarr import SonarrClient, SonarrError

log = logging.getLogger("dubarr.engine")

SERIES_REFRESH_EVERY = 300  # seconds (at most once per 5 minutes)
_refresh_lock = threading.Lock()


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


def _row(s: dict[str, Any]) -> tuple[Any, ...]:
    stats = s.get("statistics") or {}
    lang = s.get("originalLanguage") or {}
    return (int(s["id"]), str(s.get("title") or ""), str(s.get("sortTitle") or s.get("title") or ""),
            s.get("year"), str(s.get("seriesType") or "standard"), str(lang.get("name") or ""),
            poster_url(s), int(bool(s.get("monitored"))), int(stats.get("episodeFileCount") or 0))


def refresh_series(conn: sqlite3.Connection, settings: db.Settings, client: SonarrClient,
                   force: bool = False, clock: Callable[[], float] = time.time) -> dict[str, int] | None:
    """Update the series table from Sonarr, at most once per 5 minutes unless forced.

    Keeps each series' watched flag and counts. Series gone from Sonarr are
    kept with ``removed_from_sonarr = 1``. Returns counts, or None when skipped.
    Raises SonarrError when Sonarr can't be read.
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
        rows = [_row(s) for s in items if isinstance(s, dict) and "id" in s]
        ids = {r[0] for r in rows}
        with db.transaction(conn):
            conn.executemany(
                "INSERT INTO series (sonarr_id, title, sort_title, year, series_type, "
                "original_language, poster_url, monitored, episode_file_count, removed_from_sonarr) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0) "
                "ON CONFLICT(sonarr_id) DO UPDATE SET title = excluded.title, "
                "sort_title = excluded.sort_title, year = excluded.year, "
                "series_type = excluded.series_type, original_language = excluded.original_language, "
                "poster_url = excluded.poster_url, monitored = excluded.monitored, "
                "episode_file_count = excluded.episode_file_count, removed_from_sonarr = 0", rows)
            known = [r[0] for r in conn.execute(
                "SELECT sonarr_id FROM series WHERE removed_from_sonarr = 0")]
            gone = [sid for sid in known if sid not in ids]
            conn.executemany("UPDATE series SET removed_from_sonarr = 1 WHERE sonarr_id = ?",
                             [(sid,) for sid in gone])
        settings.set_state("series_refreshed_at", clock())
        if gone:
            log.info("%d series no longer in Sonarr", len(gone))
        return {"series": len(rows), "removed": len(gone)}


def set_watched(conn: sqlite3.Connection, series_id: int, watched: bool) -> sqlite3.Row | None:
    """Tick or untick a series; returns the row, or None if unknown."""
    row = conn.execute("SELECT * FROM series WHERE sonarr_id = ?", (series_id,)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE series SET watched = ?, watched_at = ? WHERE sonarr_id = ?",
                 (int(watched), db.utcnow() if watched else None, series_id))
    return row
