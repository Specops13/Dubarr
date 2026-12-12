"""A fake Sonarr v4 for tests and local development.

Serves the calls Dubarr uses from tests/fixtures/sonarr/state.json, checks
the X-Api-Key header, and records every write it receives in ``writes`` so
tests can assert exactly what changed. ``fail_next`` makes the next requests
fail with given status codes (or "drop" to close the connection), and
``delay`` slows every response.

Run on its own:  python3 tests/fakes/fake_sonarr.py --port 8989   (API key: test)
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

FIXTURE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "fixtures", "sonarr", "state.json")


class FakeSonarr:
    """Holds state and runs the HTTP server in a background thread."""

    def __init__(self, fixture: str = FIXTURE, host: str = "127.0.0.1", port: int = 0) -> None:
        with open(fixture, encoding="utf-8") as fh:
            self.state: dict[str, Any] = json.load(fh)
        self.writes: list[dict[str, Any]] = []
        self.grabbed: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str]] = []
        self.fail_next: list[int | str] = []
        self.delay = 0.0
        self.lock = threading.Lock()
        self._next_id = 1000
        fake = self

        class Handler(_Handler):
            sonarr = fake

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        """Base URL to give Dubarr."""
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def api_key(self) -> str:
        """The key the fake accepts."""
        return str(self.state["api_key"])

    def start(self) -> "FakeSonarr":
        """Start serving in the background."""
        self.thread.start()
        return self

    def stop(self) -> None:
        """Stop serving."""
        self.server.shutdown()
        self.server.server_close()

    def new_id(self) -> int:
        """A fresh id for created objects."""
        with self.lock:
            self._next_id += 1
            return self._next_id

    def snapshot(self, key: str) -> Any:
        """A deep copy of part of the state, for before/after comparisons."""
        return copy.deepcopy(self.state[key])


def _paged(records: list[dict[str, Any]], q: dict[str, str]) -> dict[str, Any]:
    size = int(q.get("pageSize", 10))
    return {"page": 1, "pageSize": size, "sortKey": q.get("sortKey", "date"),
            "sortDirection": q.get("sortDirection", "descending"),
            "totalRecords": len(records), "records": records[:size]}


class _Handler(BaseHTTPRequestHandler):
    sonarr: FakeSonarr
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: Any) -> None:
        pass

    def _send(self, status: int, obj: Any = None) -> None:
        body = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method: str) -> None:
        fake = self.sonarr
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        q = dict(urllib.parse.parse_qsl(parts.query))
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        fake.requests.append((method, self.path))
        if fake.delay:
            time.sleep(fake.delay)
        if fake.fail_next:
            what = fake.fail_next.pop(0)
            if what == "drop":
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            return self._send(int(what), {"message": f"injected {what}"})
        if self.headers.get("X-Api-Key") != fake.api_key:
            return self._send(401)
        body = json.loads(raw) if raw else None
        if method != "GET":
            fake.writes.append({"method": method, "path": path, "query": q, "body": body})
        if not path.startswith("/api/v3/"):
            return self._send(404, {"message": "NotFound"})
        route = path[len("/api/v3"):]
        try:
            result = self._route(method, route, q, body)
        except KeyError:
            return self._send(404, {"message": "NotFound"})
        if isinstance(result, tuple):
            return self._send(*result)
        self._send(200, result)

    def _route(self, method: str, route: str, q: dict[str, str], body: Any) -> Any:
        st = self.sonarr.state
        seg = route.strip("/").split("/")
        if method == "GET":
            if route == "/system/status":
                return st["system_status"]
            if route == "/health":
                return st["health"]
            if route == "/series":
                return st["series"]
            if route == "/episodefile":
                return st["episodefiles"].get(q["seriesId"], [])
            if route == "/episode":
                return st["episodes"].get(q["seriesId"], [])
            if route == "/release":
                if "episodeId" in q:
                    return st["releases"].get(f"episode:{q['episodeId']}", [])
                return st["releases"].get(f"season:{q['seriesId']}:{q['seasonNumber']}", [])
            if route == "/history":
                recs = [h for h in st["history"] if str(h.get("episodeId")) == q.get("episodeId", str(h.get("episodeId")))]
                return _paged(sorted(recs, key=lambda h: h["date"], reverse=True), q)
            if route == "/queue":
                ids = q.get("seriesIds")
                recs = [r for r in st["queue"] if ids is None or str(r.get("seriesId")) == ids]
                return _paged(recs, q)
            if route == "/qualityprofile":
                return st["qualityprofiles"]
            if seg[0] == "qualityprofile" and len(seg) == 2:
                return next(p for p in st["qualityprofiles"] if p["id"] == int(seg[1]))
            if route == "/customformat":
                return st["customformats"]
            if route == "/customformat/schema":
                return st["customformat_schema"]
            if route == "/language":
                return st["languages"]
            if route == "/tag":
                return st.get("tags", [])
            if route == "/manualimport":
                return st["manualimport"].get(q.get("downloadId", ""), [])
            if seg[0] == "command" and len(seg) == 2:
                return next(c for c in st["commands"] if c["id"] == int(seg[1]))
            raise KeyError(route)
        if method == "POST" and route == "/release":
            return self._grab(body)
        if method == "POST" and route == "/command":
            cmd = {"id": self.sonarr.new_id(), "name": body.get("name"), "commandName": body.get("name"),
                   "body": body, "status": "completed", "result": "successful",
                   "queued": "2026-12-11T00:00:00Z", "trigger": "manual"}
            st["commands"].append(cmd)
            return (201, cmd)
        if method == "POST" and route == "/customformat":
            created = dict(body, id=self.sonarr.new_id())
            st["customformats"].append(created)
            for profile in st["qualityprofiles"]:
                profile["formatItems"].append({"format": created["id"], "name": created["name"], "score": 0})
            return (201, created)
        if method == "PUT" and seg[0] == "qualityprofile" and len(seg) == 2:
            idx = next(i for i, p in enumerate(st["qualityprofiles"]) if p["id"] == int(seg[1]))
            st["qualityprofiles"][idx] = body
            return (202, body)
        if method == "DELETE" and seg[0] == "customformat" and len(seg) == 2:
            st["customformats"] = [c for c in st["customformats"] if c["id"] != int(seg[1])]
            return (200, None)
        raise KeyError(route)

    def _grab(self, body: dict[str, Any]) -> Any:
        st = self.sonarr.state
        for key, releases in st["releases"].items():
            for rel in releases:
                if rel["guid"] == body.get("guid") and rel["indexerId"] == body.get("indexerId"):
                    # Like Sonarr: a release whose title it couldn't match to a series can only
                    # be grabbed when the caller says which episode or series it is for.
                    if "Unknown Series" in (rel.get("rejections") or []) and not (
                            body.get("episodeId") or body.get("seriesId")):
                        return (404, {"message": "Unable to find matching series and episodes, "
                                                 "will need to be manually provided"})
                    download_id = f"DL{self.sonarr.new_id()}"
                    parts = key.split(":")
                    if parts[0] == "episode":
                        episode_ids = [int(parts[1])]
                    else:   # season pack: Sonarr records one grabbed event per episode
                        episode_ids = [e["id"] for e in st["episodes"].get(parts[1], [])
                                       if e["seasonNumber"] == int(parts[2])]
                    for eid in episode_ids:
                        st["history"].append({
                            "id": self.sonarr.new_id(), "episodeId": eid, "seriesId": 0,
                            "sourceTitle": rel["title"], "languages": rel["languages"],
                            "quality": rel["quality"], "date": "2026-12-11T12:00:00Z",
                            "downloadId": download_id, "eventType": "grabbed",
                            "data": {"indexer": rel["indexer"], "guid": rel["guid"]}})
                    self.sonarr.grabbed.append({"guid": rel["guid"], "downloadId": download_id,
                                                "episodeIds": episode_ids, "body": dict(body)})
                    return (200, rel)
        return (404, {"message": "Couldn't find requested release in cache, try searching again"})

    def _safe(self, method: str) -> None:
        try:
            self._handle(method)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True   # the client gave up (timeout tests)

    def do_GET(self) -> None:  # noqa: N802
        self._safe("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._safe("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._safe("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._safe("DELETE")


def main() -> None:
    """Run the fake on a fixed port for local development."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8989)
    args = parser.parse_args()
    fake = FakeSonarr(host=args.host, port=args.port)
    print(f"Fake Sonarr on {fake.url} (API key: {fake.api_key})", flush=True)
    try:
        fake.server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()


def finish_download(fake: FakeSonarr, download_id: str, event: str = "downloadFolderImported",
                    message: str = "") -> None:
    """Test helper: add the history event Sonarr writes when a download ends."""
    grab = next(g for g in fake.grabbed if g["downloadId"] == download_id)
    for eid in grab["episodeIds"]:
        fake.state["history"].append({"id": fake.new_id(), "episodeId": eid, "seriesId": 0,
                                      "sourceTitle": "", "date": "2026-12-11T13:00:00Z",
                                      "downloadId": download_id, "eventType": event,
                                      "data": {"message": message} if message else {}})


def queue_item(fake: FakeSonarr, download_id: str, series_id: int, state: str = "downloading",
               status: str = "ok", messages: tuple[str, ...] = ()) -> None:
    """Test helper: put a download in Sonarr's queue."""
    fake.state["queue"] = [q for q in fake.state["queue"] if q["downloadId"] != download_id]
    fake.state["queue"].append({"id": fake.new_id(), "seriesId": series_id, "downloadId": download_id,
                                "status": "completed" if state != "downloading" else "downloading",
                                "trackedDownloadState": state, "trackedDownloadStatus": status,
                                "statusMessages": [{"title": "file.mkv", "messages": list(messages)}]
                                if messages else [], "title": "release"})
