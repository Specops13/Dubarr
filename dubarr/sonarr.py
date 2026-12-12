"""Sonarr v3 API client (works with Sonarr v3 and v4).

* One client for every call, with a timeout (30 s, or 120 s for indexer
  searches), 3 retries on 5xx or connection errors (2 s, 8 s, 30 s) and no
  retry on 4xx.
* Only the calls listed in SPEC.md section 4 exist here.
* Writes are split in two:
  - automatic writes (grab a release, rescan a series) are plain methods;
  - every other write (custom formats, quality profiles, manual import)
    needs a ``ConfirmedWrite`` from sonarr_fix, which issues one only after
    a signed-in admin confirms a preview. Anything else raises.
* The API key goes only in the ``X-Api-Key`` header and never into logs,
  errors or exceptions.
"""

from __future__ import annotations

import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

log = logging.getLogger("dubarr.sonarr")

DEFAULT_TIMEOUT = 30
SEARCH_TIMEOUT = 120
RETRY_DELAYS = (2, 8, 30)
USER_AGENT = "Dubarr"

# Sonarr is on the local network: never route it through HTTP(S)_PROXY settings.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class SonarrError(Exception):
    """A Sonarr call failed; ``message`` is safe to show (never holds the key)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class ConfirmedWrite:
    """Permission for one confirmed, non-automatic Sonarr write.

    Only ``sonarr_fix`` creates these, after a signed-in admin presses
    Confirm on a preview. The scheduler never has one.
    """

    __slots__ = ("action", "user_id")
    _issuer_key = object()

    def __init__(self, action: str, user_id: int, _key: object = None) -> None:
        if _key is not ConfirmedWrite._issuer_key:
            raise PermissionError("ConfirmedWrite can only be issued by sonarr_fix")
        self.action = action
        self.user_id = user_id


def _issue_confirmed_write(action: str, user_id: int) -> ConfirmedWrite:
    """For sonarr_fix only: make the permission object for a confirmed change."""
    return ConfirmedWrite(action, user_id, _key=ConfirmedWrite._issuer_key)


def normalize_url(url: str) -> str:
    """Trim and drop a trailing slash; refuse anything that isn't http(s)://host."""
    url = (url or "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise SonarrError("Sonarr URL must look like http://<host>:8989")
    if parts.query or parts.fragment:
        raise SonarrError("Sonarr URL must not contain ? or #")
    return url


@dataclass
class Status:
    """What Test connection shows."""

    app_name: str
    version: str
    instance_name: str


class SonarrClient:
    """Talks to one Sonarr instance."""

    def __init__(self, base_url: str, api_key: str, *,
                 timeout: float = DEFAULT_TIMEOUT,
                 retry_delays: tuple[float, ...] = RETRY_DELAYS,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not api_key:
            raise SonarrError("Sonarr API key is not set")
        self.base_url = normalize_url(base_url)
        self._api_key = api_key
        self.timeout = timeout
        self.retry_delays = retry_delays
        self.sleep = sleep

    def __repr__(self) -> str:
        return f"SonarrClient({self.base_url!r})"

    # ------------------------------------------------------------ transport

    def _url(self, path: str, params: dict[str, Any] | None) -> str:
        url = f"{self.base_url}/api/v3{path}"
        if params:
            pairs = []
            for key, value in params.items():
                if value is None:
                    continue
                for v in (value if isinstance(value, (list, tuple)) else [value]):
                    pairs.append((key, str(v).lower() if isinstance(v, bool) else str(v)))
            url += "?" + urllib.parse.urlencode(pairs)
        return url

    def request(self, method: str, path: str, params: dict[str, Any] | None = None,
                body: Any = None, timeout: float | None = None) -> Any:
        """Send one call with retries; returns the parsed JSON (or None)."""
        url = self._url(path, params)
        data = None if body is None else json.dumps(body).encode()
        attempts = len(self.retry_delays) + 1
        for attempt in range(attempts):
            try:
                return self._once(method, url, data, timeout or self.timeout)
            except SonarrError as err:
                retryable = err.status is None or err.status >= 500
                if not retryable or attempt == attempts - 1:
                    raise
                delay = self.retry_delays[attempt]
                log.warning("Sonarr %s %s failed (%s); retrying in %ss",
                            method, path, err.message, delay)
                self.sleep(delay)
        raise AssertionError("unreachable")

    def _once(self, method: str, url: str, data: bytes | None, timeout: float) -> Any:
        req = urllib.request.Request(url, data=data, method=method, headers={
            "X-Api-Key": self._api_key, "Accept": "application/json",
            "User-Agent": USER_AGENT,
            **({"Content-Type": "application/json"} if data is not None else {})})
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as err:
            raise SonarrError(self._http_message(err), err.code) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as err:
            raise SonarrError(self._net_message(err)) from None
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise SonarrError(f"Sonarr at {self.base_url} sent something that isn't JSON. "
                              "Is this the Sonarr address?") from None

    def _http_message(self, err: urllib.error.HTTPError) -> str:
        if err.code == 401:
            return "Sonarr refused the API key (401). Copy it again from Sonarr > Settings > General."
        detail = ""
        try:
            body = json.loads(err.read().decode("utf-8", "replace") or "null")
            if isinstance(body, dict):
                detail = str(body.get("message") or body.get("error") or "")
            elif isinstance(body, list) and body and isinstance(body[0], dict):
                detail = "; ".join(str(b.get("errorMessage", "")) for b in body if b.get("errorMessage"))
        except (ValueError, OSError):
            pass
        if err.code == 404 and detail.replace(" ", "").lower() in ("", "notfound"):
            # No Sonarr message: most likely the wrong address or URL base, not Sonarr itself.
            return (f"Sonarr at {self.base_url} answered 404. Check the URL, including any "
                    "URL base you set in Sonarr (for example http://host:8989/sonarr).")
        text = f"Sonarr answered {err.code}"
        return f"{text}: {detail[:300]}" if detail else text

    def _net_message(self, err: BaseException) -> str:
        reason = getattr(err, "reason", err)
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason):
            return f"Sonarr at {self.base_url} didn't answer in time"
        if isinstance(reason, ConnectionRefusedError) or "refused" in str(reason).lower():
            return f"Can't reach Sonarr at {self.base_url}: connection refused (is it running, right port?)"
        if isinstance(reason, socket.gaierror):
            return f"Can't reach Sonarr at {self.base_url}: unknown host name"
        return f"Can't reach Sonarr at {self.base_url}: {str(reason)[:200]}"

    def _get(self, path: str, params: dict[str, Any] | None = None,
             timeout: float | None = None) -> Any:
        return self.request("GET", path, params, timeout=timeout)

    def _confirmed(self, confirmed: ConfirmedWrite | None, action: str) -> None:
        if not isinstance(confirmed, ConfirmedWrite) or confirmed.action != action:
            raise PermissionError(f"Sonarr write '{action}' needs a confirmed preview")

    # ------------------------------------------------------------ reads

    def system_status(self) -> Status:
        """GET /system/status, for Test connection."""
        data = self._get("/system/status")
        if not isinstance(data, dict) or "version" not in data:
            raise SonarrError("That address answered, but it doesn't look like Sonarr")
        name = str(data.get("appName") or "")
        if name and name.lower() != "sonarr":
            raise SonarrError(f"That address is {name}, not Sonarr")
        return Status(name or "Sonarr", str(data.get("version", "")),
                      str(data.get("instanceName") or ""))

    def health(self) -> list[dict[str, Any]]:
        """GET /health."""
        return self._get("/health") or []

    def series(self) -> list[dict[str, Any]]:
        """GET /series: every series."""
        return self._get("/series") or []

    def episode_files(self, series_id: int) -> list[dict[str, Any]]:
        """GET /episodefile?seriesId=."""
        return self._get("/episodefile", {"seriesId": series_id}) or []

    def episodes(self, series_id: int) -> list[dict[str, Any]]:
        """GET /episode?seriesId=."""
        return self._get("/episode", {"seriesId": series_id}) or []

    def episode_releases(self, episode_id: int) -> list[dict[str, Any]]:
        """GET /release?episodeId=: a live indexer search inside Sonarr (slow)."""
        return self._get("/release", {"episodeId": episode_id}, timeout=SEARCH_TIMEOUT) or []

    def season_releases(self, series_id: int, season: int) -> list[dict[str, Any]]:
        """GET /release?seriesId=&seasonNumber=: a live season search (slow)."""
        return self._get("/release", {"seriesId": series_id, "seasonNumber": season},
                         timeout=SEARCH_TIMEOUT) or []

    def history(self, episode_id: int, page_size: int = 50) -> list[dict[str, Any]]:
        """GET /history for one episode, newest first."""
        data = self._get("/history", {"episodeId": episode_id, "sortKey": "date",
                                      "sortDirection": "descending", "pageSize": page_size})
        return (data or {}).get("records", []) if isinstance(data, dict) else (data or [])

    def queue(self, series_id: int, page_size: int = 200) -> list[dict[str, Any]]:
        """GET /queue for one series, with episode details."""
        data = self._get("/queue", {"seriesIds": series_id, "includeEpisode": True,
                                    "pageSize": page_size})
        return (data or {}).get("records", []) if isinstance(data, dict) else (data or [])

    def quality_profiles(self) -> list[dict[str, Any]]:
        """GET /qualityprofile."""
        return self._get("/qualityprofile") or []

    def quality_profile(self, profile_id: int) -> dict[str, Any]:
        """GET /qualityprofile/{id}."""
        return self._get(f"/qualityprofile/{int(profile_id)}")

    def custom_formats(self) -> list[dict[str, Any]]:
        """GET /customformat."""
        return self._get("/customformat") or []

    def custom_format_schema(self) -> list[dict[str, Any]]:
        """GET /customformat/schema: templates for specifications."""
        return self._get("/customformat/schema") or []

    def tags(self) -> list[dict[str, Any]]:
        """GET /tag: tag ids and labels (for auto-watch by tag)."""
        return self._get("/tag") or []

    def languages(self) -> list[dict[str, Any]]:
        """GET /language."""
        return self._get("/language") or []

    def manual_import_candidates(self, download_id: str) -> list[dict[str, Any]]:
        """GET /manualimport?downloadId=: files waiting in a finished download."""
        return self._get("/manualimport", {"downloadId": download_id}) or []

    def command_status(self, command_id: int) -> dict[str, Any]:
        """GET /command/{id}."""
        return self._get(f"/command/{int(command_id)}")

    # ------------------------------------------------------------ automatic writes

    def grab(self, guid: str, indexer_id: int, series_id: int | None = None,
             episode_id: int | None = None) -> Any:
        """POST /release: tell Sonarr to download a release from its recent search.

        ``series_id``/``episode_id`` tell Sonarr which show the release is for when it
        couldn't match the release title itself ("Unknown Series"); Sonarr ignores them
        when it did match. ``episode_id`` is only sent for single-episode releases.
        """
        body: dict[str, Any] = {"guid": guid, "indexerId": int(indexer_id)}
        if series_id is not None:
            body["seriesId"] = int(series_id)
        if episode_id is not None:
            body["episodeId"] = int(episode_id)
        return self.request("POST", "/release", body=body)

    def rescan_series(self, series_id: int) -> dict[str, Any]:
        """POST /command RescanSeries: re-read files (and audio info) for a series."""
        return self.request("POST", "/command", body={"name": "RescanSeries",
                                                      "seriesId": int(series_id)})

    # ------------------------------------------------------------ confirmed writes only

    def create_custom_format(self, body: dict[str, Any], *,
                             confirmed: ConfirmedWrite | None = None) -> dict[str, Any]:
        """POST /customformat (needs a confirmed preview)."""
        self._confirmed(confirmed, "create_custom_format")
        return self.request("POST", "/customformat", body=body)

    def delete_custom_format(self, format_id: int, *,
                             confirmed: ConfirmedWrite | None = None) -> None:
        """DELETE /customformat/{id} (Undo of a format Dubarr created)."""
        self._confirmed(confirmed, "undo")
        self.request("DELETE", f"/customformat/{int(format_id)}")

    def update_quality_profile(self, profile: dict[str, Any], *,
                               confirmed: ConfirmedWrite | None = None,
                               action: str = "update_profile") -> dict[str, Any]:
        """PUT /qualityprofile/{id} with the full profile (needs a confirmed preview)."""
        self._confirmed(confirmed, action)
        return self.request("PUT", f"/qualityprofile/{int(profile['id'])}", body=profile)

    def manual_import(self, files: list[dict[str, Any]], *,
                      confirmed: ConfirmedWrite | None = None) -> dict[str, Any]:
        """POST /command ManualImport (Import anyway; needs a confirmed preview)."""
        self._confirmed(confirmed, "manual_import")
        return self.request("POST", "/command", body={"name": "ManualImport",
                                                      "importMode": "auto", "files": files})

    def grab_anyway(self, guid: str, indexer_id: int, series_id: int | None = None,
                    episode_id: int | None = None, *,
                    confirmed: ConfirmedWrite | None = None) -> Any:
        """POST /release for a release Sonarr marked rejected (needs a confirmed preview)."""
        self._confirmed(confirmed, "grab_anyway")
        return self.grab(guid, indexer_id, series_id, episode_id)
