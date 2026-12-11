"""HTTP routes and handlers.

Phase 1 serves only ``/healthz``; the JSON API and UI arrive in later phases.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

log = logging.getLogger("dubarr.web")

# R-87: sent on every response.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: https:; "
        "object-src 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


class DubarrServer(ThreadingHTTPServer):
    """Threading HTTP server that carries the app context for handlers."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], context: Any) -> None:
        super().__init__(address, Handler)
        self.context = context


class Handler(BaseHTTPRequestHandler):
    """Request handler; routes by method and path."""

    server: DubarrServer
    server_version = "Dubarr"
    sys_version = ""

    # --- dispatch -------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        """Handle GET requests."""
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self.send_text(HTTPStatus.OK, "ok")
            return
        self.send_text(HTTPStatus.NOT_FOUND, "not found")

    def do_HEAD(self) -> None:  # noqa: N802
        """Handle HEAD like GET without a body."""
        self._head_only = True
        self.do_GET()

    def _not_allowed(self) -> None:
        self.send_text(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    do_POST = do_PUT = do_DELETE = _not_allowed  # noqa: N815

    # --- responses ------------------------------------------------------

    def send_text(self, status: int, text: str) -> None:
        """Send a plain-text response with the security headers."""
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(body)

    def end_headers(self) -> None:
        """Add the security headers to every response before ending them."""
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Route access logs to the logging module (debug level)."""
        log.debug("%s %s", self.address_string(), format % args)
