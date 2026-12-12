"""Discord webhook alerts.

* Embeds only. ``allowed_mentions`` allows just the chosen mention, so text
  from a release title can never ping anyone; titles are escaped for markdown.
* Links point at ``PUBLIC_URL`` and are left out when it isn't set.
* Up to 3 retries: Discord's ``Retry-After`` on 429, a short backoff on 5xx
  or network errors, none on other 4xx. Failures go to Activity and never
  stop a run. The webhook URL never appears in logs or Activity.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

from dubarr import db

log = logging.getLogger("dubarr.notify")

EVENTS = {
    "new_finds": "notify_new_finds", "grab": "notify_grab", "imported": "notify_imported",
    "failed": "notify_failed", "sonarr_status": "notify_sonarr_status",
    "profile_warning": "notify_profile_warning", "run_summary": "notify_run_summary",
    "import_blocked": "notify_import_blocked", "sonarr_changed": "notify_sonarr_changed",
}
COLORS = {"green": 0x22C55E, "blue": 0x3B82F6, "amber": 0xF59E0B, "red": 0xEF4444, "grey": 0x64748B}
RETRIES = 3
BACKOFF = (2, 4, 8)
MAX_RETRY_AFTER = 60
_MD = re.compile(r"([\\*_~`|>\[\]()#])")


def escape(text: Any) -> str:
    """Escape Discord markdown so a release title shows as typed."""
    return _MD.sub(r"\\\1", str(text if text is not None else ""))


def allowed_mentions(mention: str) -> dict[str, Any]:
    """Allow exactly the chosen mention and nothing else."""
    if mention == "@here":
        return {"parse": ["everyone"]}
    m = re.fullmatch(r"<@&(\d+)>", mention or "")
    if m:
        return {"parse": [], "roles": [m.group(1)]}
    m = re.fullmatch(r"<@(\d+)>", mention or "")
    if m:
        return {"parse": [], "users": [m.group(1)]}
    return {"parse": []}


def _size(n: Any) -> str:
    try:
        return f"{float(n) / 1e9:.1f} GB"
    except (TypeError, ValueError):
        return ""


def build_embed(event: str, data: dict[str, Any], public_url: str = "") -> dict[str, Any]:
    """The embed for one event (pure; used by tests)."""
    link = {"new_finds": "/#pending", "import_blocked": "/#history", "failed": "/#history",
            "grab": "/#history", "imported": "/#history", "profile_warning": "/#settings",
            "sonarr_changed": "/#settings", "sonarr_status": "/#dashboard",
            "run_summary": "/#dashboard"}.get(event, "/")
    e: dict[str, Any] = {"footer": {"text": "Dubarr"},
                         "timestamp": datetime.now(timezone.utc).replace(microsecond=0).isoformat()}
    if event == "new_finds":
        n = int(data.get("count") or 0)
        lines = [f"**{escape(x.get('label'))}**: {escape(x.get('title'))} ({escape(x.get('quality') or '?')}"
                 + (f", {_size(x.get('size'))}" if x.get("size") else "") + ")" for x in data.get("lines") or []]
        more = n - len(lines)
        e.update(title=f"{n} dub{'s' if n != 1 else ''} waiting for approval", color=COLORS["blue"],
                 description="\n".join(lines) + (f"\n…and {more} more" if more > 0 else ""))
    elif event == "grab":
        e.update(title="Sent to Sonarr", color=COLORS["blue"],
                 description=f"**{escape(data.get('label'))}**\n{escape(data.get('title'))}"
                             + (f"\nIndexer: {escape(data.get('indexer'))}" if data.get("indexer") else ""))
    elif event == "imported":
        audio = data.get("audio")
        e.update(title="Dub imported", color=COLORS["green"],
                 description=f"**{escape(data.get('label'))}**\n{escape(data.get('title'))}"
                             + (f"\nAudio now: {escape(audio)}" if audio else ""))
    elif event == "failed":
        e.update(title="Grab or import failed", color=COLORS["red"],
                 description=f"**{escape(data.get('label'))}**\n{escape(data.get('error'))}")
    elif event == "import_blocked":
        e.update(title="Sonarr won't import a dub", color=COLORS["amber"],
                 description=f"**{escape(data.get('label'))}**\nSonarr says: {escape(data.get('error'))}\n"
                             "Fix the Sonarr profile, or use Import anyway on the History tab.")
    elif event == "sonarr_status":
        if data.get("up"):
            e.update(title="Sonarr is reachable again", color=COLORS["green"], description="Checks are running again.")
        else:
            e.update(title="Can't reach Sonarr", color=COLORS["red"], description=escape(data.get("error")))
    elif event == "profile_warning":
        e.update(title="Sonarr may refuse dubs", color=COLORS["amber"],
                 description=f"Quality profile **{escape(data.get('profile'))}** "
                             f"({data.get('series', 0)} watched series): {escape(data.get('reason'))}.\n"
                             "Settings > Sonarr profile can fix it, with a preview first.")
    elif event == "run_summary":
        e.update(title="Check finished", color=COLORS["grey"],
                 description=f"{data.get('files_checked', 0)} files checked, {data.get('candidates', 0)} without "
                             f"English, {data.get('searches', 0)} searches, {data.get('finds', 0)} found, "
                             f"{data.get('grabs', 0)} grabbed" + (f", {data['errors']} errors" if data.get("errors") else ""))
    elif event == "sonarr_changed":
        e.update(title="Dubarr changed Sonarr", color=COLORS["amber"],
                 description=f"{escape(data.get('summary'))}\nBy {escape(data.get('user'))}. "
                             "Undo is in Settings > Sonarr profile.")
    elif event == "test":
        e.update(title="Test from Dubarr", color=COLORS["green"], description="Discord alerts work.")
    else:
        e.update(title=escape(event), color=COLORS["grey"], description="")
    if public_url:
        e["url"] = public_url.rstrip("/") + link
    return e


def build_payload(event: str, data: dict[str, Any], mention: str, public_url: str = "") -> dict[str, Any]:
    """The full webhook body."""
    return {"username": "Dubarr", "content": mention or "",
            "embeds": [build_embed(event, data, public_url)],
            "allowed_mentions": allowed_mentions(mention)}


class Notifier:
    """Callable as ``notify(event, data)``; sends in the background unless ``sync``."""

    def __init__(self, database: db.Database, settings: db.Settings, public_url: str = "", *,
                 audio_lookup: Callable[[dict[str, Any]], str | None] | None = None,
                 url_rewrite: Callable[[str], str] | None = None,
                 sleep: Callable[[float], None] = time.sleep, sync: bool = False) -> None:
        self.database = database
        self.settings = settings
        self.public_url = public_url
        self.audio_lookup = audio_lookup
        self.url_rewrite = url_rewrite or (lambda u: u)
        self.sleep = sleep
        self.sync = sync

    def __call__(self, event: str, data: dict[str, Any]) -> None:
        key = EVENTS.get(event)
        if key is None or not self.settings.get(key) or not self.settings.get("discord_webhook_url"):
            return
        if self.sync:
            self._deliver(event, data)
        else:
            threading.Thread(target=self._deliver, args=(event, data), daemon=True,
                             name="dubarr-discord").start()

    def _deliver(self, event: str, data: dict[str, Any]) -> None:
        try:
            if event == "imported" and self.audio_lookup is not None and "audio" not in data:
                try:
                    data = dict(data, audio=self.audio_lookup(data))
                except Exception:  # noqa: BLE001 - the alert still goes out without it
                    pass
            url = self.settings.get("discord_webhook_url")
            payload = build_payload(event, data, self.settings.get("discord_mention"), self.public_url)
            error = self.send(url, payload)
            if error:
                db.log_activity(self.database.conn(), "fail", f"Discord alert '{event}' failed: {error}")
        except Exception:  # noqa: BLE001 - never let an alert break anything
            log.exception("Discord alert failed")

    def send(self, url: str, payload: dict[str, Any]) -> str | None:
        """POST with retries; returns None on success or a short error (never the URL)."""
        body = json.dumps(payload).encode()
        error = "not sent"
        for attempt in range(RETRIES + 1):
            req = urllib.request.Request(self.url_rewrite(url), data=body, method="POST", headers={
                "Content-Type": "application/json", "User-Agent": "Dubarr (self-hosted)"})
            wait: float | None = None
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    resp.read()
                return None
            except urllib.error.HTTPError as err:
                raw = err.read().decode("utf-8", "replace")
                if err.code == 429:
                    wait = _retry_after(err.headers.get("Retry-After"), raw)
                    error = "Discord rate limit"
                elif err.code >= 500:
                    error = f"Discord answered {err.code}"
                else:
                    msg = ""
                    try:
                        msg = str(json.loads(raw).get("message", ""))
                    except (ValueError, AttributeError):
                        pass
                    return f"Discord answered {err.code}" + (f": {msg[:200]}" if msg else "")
            except (urllib.error.URLError, OSError) as err:
                reason = getattr(err, "reason", err)
                if isinstance(reason, socket.gaierror):
                    error = "couldn't reach discord.com (DNS lookup failed in the Dubarr container)"
                elif isinstance(reason, (socket.timeout, TimeoutError)):
                    error = "couldn't reach discord.com (timed out)"
                else:
                    error = "couldn't reach discord.com from the Dubarr container"
            if attempt < RETRIES:
                self.sleep(min(wait if wait is not None else BACKOFF[attempt], MAX_RETRY_AFTER))
        return error


def _retry_after(header: str | None, body: str) -> float:
    for value in (header, _json_field(body, "retry_after")):
        try:
            if value is not None:
                return max(float(value), 0.0)
        except (TypeError, ValueError):
            continue
    return 1.0


def _json_field(body: str, key: str) -> Any:
    try:
        return json.loads(body).get(key)
    except (ValueError, AttributeError):
        return None
