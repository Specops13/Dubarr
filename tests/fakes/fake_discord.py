"""A fake Discord webhook endpoint: records every post; can answer 429 or errors on demand."""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeDiscord:
    """``responses`` is a queue of (status, headers, body) to answer with; empty means 204."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.responses: list[tuple[int, dict[str, str], dict[str, Any] | None]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.posts.append({"path": self.path, "json": json.loads(raw or b"null"),
                                   "content_type": self.headers.get("Content-Type")})
                status, headers, body = fake.responses.pop(0) if fake.responses else (204, {}, None)
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base(self) -> str:
        """http://127.0.0.1:<port>"""
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def rewrite(self, url: str) -> str:
        """Point a real-looking discord.com webhook URL at this fake."""
        return self.base + urllib.parse.urlsplit(url).path

    def stop(self) -> None:
        """Shut down."""
        self.server.shutdown()
        self.server.server_close()
