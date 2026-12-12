"""HTTP routes and handlers: sign-in, account, static files and the JSON API.

Every page and ``/api/*`` route needs a signed-in session except ``/login``,
``/healthz``, the passkey sign-in endpoints and static assets. Every
state-changing request must come from the app's own origin.
"""

from __future__ import annotations

import base64
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import traceback
import urllib.parse
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import json as _json

from dubarr import auth, db, engine, qr, webauthn
from dubarr.engine import RunBusy
from dubarr.sonarr_fix import FixError
from dubarr.sonarr import SonarrClient, SonarrError
from dubarr.crypto import SecretBox

log = logging.getLogger("dubarr.web")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
    ".png": "image/png", ".ico": "image/x-icon",
}
MAX_BODY = 256_000

# Sent on every response. The CSP is the spec's plus a few stricter extras.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: https:; object-src 'none'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}

# Sign-in page messages, chosen by a short code in the URL (never free text).
LOGIN_MESSAGES = {
    "": "Sign in to continue.",
    "bad": "Wrong username or password.",
    "code": "That code didn't work. Wait for the next one and try again.",
    "expired": "That took too long. Sign in again.",
    "locked": "Too many attempts. Try again in {m} min.",
    "out": "You're signed out.",
    "2fa": "Enter the 6-digit code from your authenticator app.",
}


@dataclass
class WebContext:
    """Everything the handlers need, built once by app.create_app."""

    database: db.Database
    settings: db.Settings
    box: SecretBox
    login_enabled: bool = True
    trusted: list[auth.Network] = field(default_factory=list)
    public_url: str = ""
    limiter: auth.Limiter = field(default_factory=auth.Limiter)
    totp_setup: auth.PendingStore = field(default_factory=lambda: auth.PendingStore(600))
    challenges: auth.PendingStore = field(default_factory=lambda: auth.PendingStore(300))
    static_files: dict[str, bytes] = field(default_factory=dict)
    untrusted_proxy: tuple[str, float] | None = None   # (peer IP, when last seen)
    engine: Any = None                                  # engine.Engine (runs, approvals)
    fixer: Any = None                                   # sonarr_fix.Fixer (previews, confirmed writes)
    notifier: Any = None                                # notify.Notifier (Discord)

    def __post_init__(self) -> None:
        if not self.static_files:
            self.static_files = load_static(STATIC_DIR)


def load_static(folder: str) -> dict[str, bytes]:
    """Read every file in the static folder once at startup."""
    files: dict[str, bytes] = {}
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if os.path.isfile(path) and os.path.splitext(name)[1] in CONTENT_TYPES:
            with open(path, "rb") as fh:
                files[name] = fh.read()
    return files


class DubarrServer(ThreadingHTTPServer):
    """Threading HTTP server that carries the app context for handlers."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], context: Any) -> None:
        super().__init__(address, Handler)
        self.context = context


class HttpError(Exception):
    """Raise inside a handler to send a JSON error with a status code."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Session:
    """The signed-in user for this request."""

    id: int            # 0 when LOGIN_ENABLED is false
    user_id: int
    username: str
    role: str = "admin"

    @property
    def is_admin(self) -> bool:
        """True for admins."""
        return self.role == "admin"


Route = Callable[["Handler", re.Match[str], dict[str, Any]], Any]


class Handler(BaseHTTPRequestHandler):
    """Request handler; routes by method and path."""

    server: DubarrServer
    server_version = "Dubarr"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ================================================================ plumbing

    @property
    def ctx(self) -> WebContext:
        """The shared web context."""
        return self.server.context.web

    @property
    def conn(self) -> sqlite3.Connection:
        """This thread's database connection."""
        return self.ctx.database.conn()

    def client_ip(self) -> str:
        """Real client IP, honouring X-Forwarded-For only from trusted proxies."""
        return auth.client_ip(self.client_address[0], self.headers.get("X-Forwarded-For"),
                              self.ctx.trusted)

    def from_trusted_proxy(self) -> bool:
        """True when the direct peer is in TRUSTED_PROXIES."""
        return auth.is_trusted(self.client_address[0], self.ctx.trusted)

    def is_https(self) -> bool:
        """True when the browser reached us over HTTPS (through a trusted proxy)."""
        return (self.from_trusted_proxy()
                and self.headers.get("X-Forwarded-Proto", "").lower() == "https")

    def request_host(self) -> str:
        """The host the browser used, as Host or (from a trusted proxy) X-Forwarded-Host."""
        host = self.headers.get("Host", "")
        forwarded = self.headers.get("X-Forwarded-Host")
        if forwarded and self.from_trusted_proxy():
            host = forwarded.split(",")[0].strip()
        return host.lower()

    def cookie_name(self, pending: bool = False) -> str:
        """Cookie name; ``__Host-`` prefixed over HTTPS."""
        base = "dubarr_pending" if pending else "dubarr_session"
        return ("__Host-" + base) if self.is_https() else base

    def read_cookie(self, pending: bool = False) -> str:
        """Value of the session (or pending 2FA) cookie, or empty."""
        try:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        name = self.cookie_name(pending)
        return jar[name].value if name in jar else ""

    def make_cookie(self, token: str, max_age: int, pending: bool = False) -> str:
        """A Set-Cookie value: HttpOnly, SameSite=Strict, Secure over HTTPS."""
        value = (f"{self.cookie_name(pending)}={token}; Path=/; Max-Age={max_age}; "
                 "HttpOnly; SameSite=Strict")
        return value + ("; Secure" if self.is_https() else "")

    def same_origin(self) -> bool:
        """CSRF check: Origin (or Referer) must match the host the browser used."""
        source = self.headers.get("Origin") or self.headers.get("Referer")
        if not source or source == "null":
            return False
        netloc = urllib.parse.urlparse(source).netloc.lower()
        return bool(netloc) and netloc == self.request_host()

    def _load_body(self) -> None:
        """Read the whole body before routing, so an early reply never leaves
        unread bytes on a kept-alive connection. Oversized bodies close it."""
        self._body = b""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            raise HttpError(400, "Bad Content-Length") from None
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            raise HttpError(413, "Request too large")
        if length:
            self._body = self.rfile.read(length)

    def read_body(self) -> bytes:
        """The request body (already read by the dispatcher)."""
        return getattr(self, "_body", b"")

    def read_json(self) -> dict[str, Any]:
        """Parse a JSON object body; the Content-Type must be JSON."""
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise HttpError(415, "Send JSON (Content-Type: application/json)")
        raw = self.read_body()
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            raise HttpError(400, "Body is not valid JSON") from None
        if not isinstance(data, dict):
            raise HttpError(400, "Body must be a JSON object")
        return data

    def read_form(self) -> dict[str, str]:
        """Parse a urlencoded form body."""
        raw = self.read_body().decode("utf-8", errors="replace")
        return dict(urllib.parse.parse_qsl(raw, max_num_fields=20))

    def send(self, status: int, body: bytes, ctype: str,
             headers: dict[str, str | list[str]] | None = None) -> None:
        """Send a complete response with the security headers."""
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.is_https():
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for name, value in (headers or {}).items():
            for v in (value if isinstance(value, list) else [value]):
                self.send_header(name, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_text(self, status: int, text: str) -> None:
        """Send plain text."""
        self.send(status, text.encode("utf-8"), "text/plain; charset=utf-8")

    def send_json(self, status: int, obj: Any,
                  headers: dict[str, str | list[str]] | None = None) -> None:
        """Send a JSON value."""
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        self.send(status, body, "application/json", headers)

    def redirect(self, location: str, cookies: list[str] | None = None) -> None:
        """303 See Other, optionally setting cookies."""
        headers: dict[str, str | list[str]] = {"Location": location}
        if cookies:
            headers["Set-Cookie"] = cookies
        self.send(HTTPStatus.SEE_OTHER, b"", "text/plain; charset=utf-8", headers)

    def end_headers(self) -> None:
        """Add the security headers to every response before ending them."""
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Route access logs to the logging module (debug level), without query strings."""
        log.debug("%s %s", self.client_ip(), (format % args).split("?", 1)[0])

    def _note_proxy(self) -> None:
        """Remember a reverse proxy that sends forwarding headers but isn't trusted."""
        forwarded = any(self.headers.get(h) for h in
                        ("X-Forwarded-For", "X-Forwarded-Proto", "X-Real-IP", "Forwarded"))
        if forwarded and not self.from_trusted_proxy():
            self.ctx.untrusted_proxy = (self.client_address[0], time.time())

    def proxy_warning(self) -> str | None:
        """IP of an untrusted reverse proxy seen in the last 10 minutes, else None."""
        seen = self.ctx.untrusted_proxy
        if seen and time.time() - seen[1] < 600:
            ip = seen[0]
            return ip[7:] if ip.startswith("::ffff:") else ip
        return None

    def security(self, message: str) -> None:
        """Write a security event to Activity."""
        db.log_activity(self.conn, "security", message)

    # ================================================================ sessions

    def session(self) -> Session | None:
        """The signed-in session, or None. With login turned off, always the admin."""
        if not self.ctx.login_enabled:
            user = auth.first_user(self.conn)
            return Session(0, user["id"], user["username"], user["role"]) if user else None
        row = auth.get_session(self.conn, self.read_cookie())
        return Session(row["id"], row["user_id"], row["username"], row["role"]) if row else None

    def require_session(self) -> Session:
        """The session, or raise 401."""
        sess = self.session()
        if sess is None:
            raise HttpError(401, "Sign in required")
        return sess

    def start_session(self, user: sqlite3.Row, how: str) -> list[str]:
        """Finish a sign-in: new session, security log, cookies to set."""
        ip = self.client_ip()
        self.ctx.limiter.success(ip)
        auth.record_attempt(self.conn, ip, True)
        auth.prune_sessions(self.conn)
        token = auth.create_session(self.conn, user["id"], ip, self.headers.get("User-Agent", ""))
        self.security(f"{user['username']} signed in {how} from {ip}")
        max_age = int(auth.ABSOLUTE_LIMIT.total_seconds())
        return [self.make_cookie(token, max_age), self.make_cookie("", 0, pending=True)]

    def failed_sign_in(self, what: str) -> None:
        """Count a failure toward the lockout and log it (and any new lockout)."""
        ip = self.client_ip()
        locked = self.ctx.limiter.fail(ip)
        auth.record_attempt(self.conn, ip, False)
        self.security(f"Failed sign-in ({what}) from {ip}")
        if locked:
            self.security(f"Locked out {ip} for {int(locked // 60)} min after repeated failures")

    def brake(self) -> None:
        """Slow every attempt while the global brake is on."""
        if self.ctx.limiter.braking():
            time.sleep(self.ctx.limiter.brake_delay)

    # ================================================================ dispatch

    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        """Handle GET requests."""
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        """Handle HEAD like GET without a body."""
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        """Handle POST requests."""
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        """Handle PUT requests."""
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        """Handle DELETE requests."""
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        path = urllib.parse.urlsplit(self.path).path
        is_api = path.startswith("/api/")
        try:
            self._note_proxy()
            self._load_body()
            if method != "GET" and not self.same_origin():
                self.security(f"Blocked a cross-site {method} to {path[:60]} from {self.client_ip()}")
                raise HttpError(403, "Cross-site request blocked")
            for route_method, pattern, func, access in ROUTES:
                if route_method != method:
                    continue
                match = pattern.fullmatch(path)
                if match:
                    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
                    if access != PUBLIC:
                        sess = self.session()
                        if sess is None:
                            if is_api:
                                raise HttpError(401, "Sign in required")
                            return self.redirect("/login")
                        if access == ADMIN and not sess.is_admin:
                            raise HttpError(403, "Only admins can do that")
                    result = func(self, match, query)
                    if result is not None:
                        self.send_json(200, result)
                    return
            if any(p.fullmatch(path) for _, p, _, _ in ROUTES):
                raise HttpError(405, "Method not allowed")
            raise HttpError(404, "Not found")
        except HttpError as err:
            if is_api or method != "GET":
                self.send_json(err.status, {"error": err.message})
            else:
                self.send_text(err.status, err.message)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            log.error("error handling %s %s:\n%s", method, path, traceback.format_exc())
            self.send_json(500, {"error": "Internal error (details in the container log)"})

    # ================================================================ public pages

    def get_healthz(self, _m: re.Match[str], _q: dict[str, str]) -> None:
        """Liveness check: no login, no Sonarr call."""
        self.send_text(200, "ok")

    def get_static(self, m: re.Match[str], _q: dict[str, str]) -> None:
        """Serve a file from dubarr/static (only names read at startup)."""
        name = m.group(1)
        body = self.ctx.static_files.get(name)
        if body is None or name in ("index.html", "login.html"):
            raise HttpError(404, "Not found")
        self.send(200, body, CONTENT_TYPES[os.path.splitext(name)[1]])

    def get_favicon(self, _m: re.Match[str], _q: dict[str, str]) -> None:
        """The tab icon."""
        self.send(200, self.ctx.static_files["favicon.svg"], CONTENT_TYPES[".svg"])

    def login_page(self, step2: bool, code: str, minutes: int = 0) -> None:
        """Render the sign-in page (password step or 2FA code step)."""
        msg = LOGIN_MESSAGES.get(code, LOGIN_MESSAGES[""]).format(m=max(minutes, 1))
        if step2 and code == "":
            msg = LOGIN_MESSAGES["2fa"]
        page = self.ctx.static_files["login.html"].decode("utf-8")
        page = (page.replace("__MSG__", html.escape(msg))
                    .replace("__ERR__", "err" if code in ("bad", "code", "expired", "locked") else "")
                    .replace("__STEP1__", "hide" if step2 else "")
                    .replace("__STEP2__", "" if step2 else "hide"))
        self.send(200, page.encode("utf-8"), CONTENT_TYPES[".html"])

    def get_login(self, _m: re.Match[str], q: dict[str, str]) -> None:
        """Sign-in page; goes home when already signed in."""
        if self.session() is not None:
            return self.redirect("/")
        self.login_page(False, q.get("e", ""), _int(q.get("m")))

    def get_login_2fa(self, _m: re.Match[str], q: dict[str, str]) -> None:
        """The 2FA code step; needs the pending cookie from the password step."""
        if not auth.get_session(self.conn, self.read_cookie(pending=True),
                                step=auth.STEP_PENDING_2FA):
            return self.redirect("/login?e=expired")
        self.login_page(True, q.get("e", ""), _int(q.get("m")))

    def post_login(self, _m: re.Match[str], _q: dict[str, str]) -> None:
        """Password step of sign-in."""
        if not self.ctx.login_enabled:
            return self.redirect("/")
        form = self.read_form()
        ip = self.client_ip()
        wait = self.ctx.limiter.locked_for(ip)
        if wait:
            return self.redirect(f"/login?e=locked&m={int(wait // 60) + 1}")
        self.brake()
        name = form.get("username", "").strip()[:40]
        password = form.get("password", "")[:auth.MAX_PASSWORD_LEN]
        user = auth.get_user_by_name(self.conn, name) if name else None
        ok, rehash = auth.verify_password(password, user["pw_hash"] if user else None)
        if not user or not ok:
            self.failed_sign_in(f"password for '{name}'")
            return self.redirect("/login?e=bad")
        if rehash:
            auth.set_password_hash_only(self.conn, user["id"], password)
        if user["totp_secret_enc"]:
            token = auth.create_session(self.conn, user["id"], ip,
                                        self.headers.get("User-Agent", ""),
                                        step=auth.STEP_PENDING_2FA)
            max_age = int(auth.PENDING_LIMIT.total_seconds())
            return self.redirect("/login/2fa", [self.make_cookie(token, max_age, pending=True)])
        self.redirect("/", self.start_session(user, "with a password"))

    def post_login_2fa(self, _m: re.Match[str], _q: dict[str, str]) -> None:
        """2FA code step of sign-in."""
        form = self.read_form()
        ip = self.client_ip()
        wait = self.ctx.limiter.locked_for(ip)
        if wait:
            return self.redirect(f"/login/2fa?e=locked&m={int(wait // 60) + 1}")
        self.brake()
        pending_token = self.read_cookie(pending=True)
        pend = auth.get_session(self.conn, pending_token, step=auth.STEP_PENDING_2FA)
        if not pend:
            return self.redirect("/login?e=expired")
        user = auth.get_user(self.conn, pend["user_id"])
        secret = self._totp_secret(user)
        step = auth.totp_check(secret, form.get("code"), int(user["totp_last_step"] or 0))
        if not step:
            self.failed_sign_in(f"2FA code for '{user['username']}'")
            return self.redirect("/login/2fa?e=code")
        self.conn.execute("UPDATE users SET totp_last_step = ? WHERE id = ?", (step, user["id"]))
        auth.delete_session(self.conn, pending_token)
        self.redirect("/", self.start_session(user, "with a password and 2FA code"))

    def post_logout(self, _m: re.Match[str], _q: dict[str, str]) -> None:
        """Sign out this session."""
        sess = self.session()
        auth.delete_session(self.conn, self.read_cookie())
        if sess and sess.id:
            self.security(f"{sess.username} signed out from {self.client_ip()}")
        self.redirect("/login?e=out", [self.make_cookie("", 0)])

    # ================================================================ passkey sign-in

    def passkey_site(self) -> tuple[str, str]:
        """(origin, rp_id) for passkeys; raises a clear error where browsers refuse them."""
        if self.ctx.public_url:
            parts = urllib.parse.urlsplit(self.ctx.public_url)
            origin, host = f"{parts.scheme}://{parts.netloc}".lower(), (parts.hostname or "")
            scheme = parts.scheme
        else:
            # The browser's own Origin header says how the page was reached (https behind
            # Caddy or Nginx Proxy Manager), even when the proxy isn't in TRUSTED_PROXIES.
            # Every POST has already passed same_origin(), so its host matches this request.
            # A forged Origin can't help an attacker: passkeys sign only for the site they
            # were made on, and the stored rp_id is checked on every sign-in.
            browser_origin = (self.headers.get("Origin") or "").lower()
            parts = urllib.parse.urlsplit(browser_origin)
            if parts.scheme in ("http", "https") and parts.netloc == self.request_host():
                scheme, origin, host = parts.scheme, f"{parts.scheme}://{parts.netloc}", parts.hostname or ""
            else:
                scheme = "https" if self.is_https() else "http"
                netloc = self.request_host()
                origin, host = f"{scheme}://{netloc}", (urllib.parse.urlsplit("//" + netloc).hostname or "")
        if not host or _is_ip(host):
            raise HttpError(400, "Passkeys need a host name, not an IP address. Open Dubarr "
                                 "through its HTTPS name (your reverse proxy address).")
        if scheme != "https" and host != "localhost" and not host.endswith(".localhost"):
            raise HttpError(400, "Passkeys only work over HTTPS. Open Dubarr through its "
                                 "HTTPS address (your reverse proxy address).")
        return origin, host

    def post_passkey_login_options(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Start a username-less passkey sign-in."""
        if not self.ctx.login_enabled:
            raise HttpError(400, "Sign-in is turned off (LOGIN_ENABLED=false)")
        self.read_json()
        wait = self.ctx.limiter.locked_for(self.client_ip())
        if wait:
            raise HttpError(429, f"Too many attempts. Try again in {int(wait // 60) + 1} min.")
        origin, rp_id = self.passkey_site()
        challenge = webauthn.b64url(secrets.token_bytes(32))
        self.ctx.challenges.put(challenge, {"kind": "login", "origin": origin, "rp_id": rp_id})
        return {"publicKey": webauthn.authentication_options(rp_id, challenge)}

    def post_passkey_login(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Finish a passkey sign-in and start a session."""
        if not self.ctx.login_enabled:
            raise HttpError(400, "Sign-in is turned off (LOGIN_ENABLED=false)")
        data = self.read_json()
        ip = self.client_ip()
        wait = self.ctx.limiter.locked_for(ip)
        if wait:
            raise HttpError(429, f"Too many attempts. Try again in {int(wait // 60) + 1} min.")
        self.brake()
        cred = data.get("credential")
        try:
            challenge = webauthn.challenge_of(cred)
            pending = self.ctx.challenges.pop(challenge)
            if not isinstance(pending, dict) or pending.get("kind") != "login":
                raise webauthn.WebAuthnError("This sign-in request expired. Try again.")
            key = auth.get_passkey(self.conn, str(cred.get("id", ""))[:1400])
            if key is None:
                raise webauthn.WebAuthnError("Dubarr doesn't know this passkey. "
                                             "It may have been removed.")
            handle = cred["response"].get("userHandle")
            user = auth.get_user(self.conn, key["user_id"])
            owner = auth.user_by_handle(self.conn, webauthn.b64url_decode(handle)) if handle else user
            if owner is None or owner["id"] != user["id"]:
                raise webauthn.WebAuthnError("Passkey does not belong to this account")
            if key["rp_id"] != pending["rp_id"]:
                raise webauthn.WebAuthnError("This passkey was made for a different address")
            count = webauthn.verify_authentication(cred, challenge, pending["origin"],
                                                   pending["rp_id"], key["public_key"],
                                                   key["sign_count"])
        except webauthn.WebAuthnError as err:
            self.failed_sign_in(f"passkey: {err}")
            raise HttpError(400, str(err)) from None
        auth.touch_passkey(self.conn, key["id"], count)
        cookies = self.start_session(user, f"with passkey '{key['name']}'")
        self.send_json(200, {"ok": True, "redirect": "/"}, {"Set-Cookie": cookies})
        return None

    # ================================================================ app shell

    def get_index(self, _m: re.Match[str], _q: dict[str, str]) -> None:
        """The single-page app."""
        self.send(200, self.ctx.static_files["index.html"], CONTENT_TYPES[".html"])

    def get_me(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Who is signed in, and account flags for the UI."""
        sess = self.require_session()
        user = auth.get_user(self.conn, sess.user_id)
        return {
            "id": user["id"],
            "username": user["username"],
            "role": user["role"],
            "must_change_password": bool(user["must_change_pw"]),
            "totp_enabled": bool(user["totp_secret_enc"]),
            "passkeys": len(auth.list_passkeys(self.conn, user["id"])),
            "login_enabled": self.ctx.login_enabled,
            "untrusted_proxy": self.proxy_warning() if sess.is_admin else None,
        }

    # ================================================================ account

    def _current_user(self) -> tuple[Session, sqlite3.Row]:
        sess = self.require_session()
        return sess, auth.get_user(self.conn, sess.user_id)

    def _check_password(self, user: sqlite3.Row, password: object, what: str) -> None:
        ip = self.client_ip()
        wait = self.ctx.limiter.locked_for(ip)
        if wait:
            raise HttpError(429, f"Too many attempts. Try again in {int(wait // 60) + 1} min.")
        ok, _ = auth.verify_password(str(password or "")[:auth.MAX_PASSWORD_LEN], user["pw_hash"])
        if not ok:
            self.failed_sign_in(f"password check to {what}")
            raise HttpError(400, "Current password is wrong")

    def _totp_secret(self, user: sqlite3.Row) -> str:
        if not user["totp_secret_enc"]:
            return ""
        try:
            return self.ctx.box.decrypt(user["totp_secret_enc"])
        except ValueError:
            log.warning("could not decrypt the 2FA secret (did DUBARR_SECRET_KEY change?)")
            return ""

    def post_password(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Change the password; signs out every other session."""
        sess, user = self._current_user()
        data = self.read_json()
        current, new = str(data.get("current", "")), str(data.get("new", ""))
        self._check_password(user, current, "change the password")
        problem = auth.password_problem(new, current)
        if problem:
            raise HttpError(400, problem)
        auth.set_password(self.conn, user["id"], new)
        others = auth.revoke_other_sessions(self.conn, user["id"], sess.id)
        self.security(f"Password changed for {user['username']} from {self.client_ip()}; "
                      f"signed out {others} other session(s)")
        return {"message": "Password changed"}

    def post_totp_setup(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Start 2FA setup: returns a QR code and the secret to type by hand."""
        sess, user = self._current_user()
        data = self.read_json()
        if user["totp_secret_enc"]:
            raise HttpError(409, "Two-factor is already on")
        self._check_password(user, data.get("password"), "set up 2FA")
        secret = auth.new_totp_secret()
        self.ctx.totp_setup.put(f"{sess.id}:{user['id']}", secret)
        svg = qr.qr_svg(auth.otpauth_uri(secret, user["username"]))
        return {"secret": auth.group_secret(secret),
                "qr": "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()}

    def post_totp_enable(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Confirm 2FA setup with a code from the app."""
        sess, user = self._current_user()
        data = self.read_json()
        key = f"{sess.id}:{user['id']}"
        secret = self.ctx.totp_setup.peek(key)
        if not isinstance(secret, str):
            raise HttpError(400, "Setup expired. Start again.")
        step = auth.totp_check(secret, data.get("code"))
        if not step:
            raise HttpError(400, "That code doesn't match. Check the time on your phone "
                                 "and try the next code.")
        self.ctx.totp_setup.pop(key)
        self.conn.execute("UPDATE users SET totp_secret_enc = ?, totp_last_step = ? WHERE id = ?",
                          (self.ctx.box.encrypt(secret), step, user["id"]))
        self.security(f"Two-factor turned on for {user['username']} from {self.client_ip()}")
        return {"message": "Two-factor sign-in is on"}

    def post_totp_disable(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Turn 2FA off; needs the password and a current code."""
        _sess, user = self._current_user()
        data = self.read_json()
        if not user["totp_secret_enc"]:
            raise HttpError(409, "Two-factor is already off")
        self._check_password(user, data.get("password"), "turn off 2FA")
        step = auth.totp_check(self._totp_secret(user), data.get("code"),
                               int(user["totp_last_step"] or 0))
        if not step:
            self.failed_sign_in("2FA code to turn off 2FA")
            raise HttpError(400, "That code doesn't match")
        self.conn.execute("UPDATE users SET totp_secret_enc = NULL, totp_last_step = ? "
                          "WHERE id = ?", (step, user["id"]))
        self.security(f"Two-factor turned off for {user['username']} from {self.client_ip()}")
        return {"message": "Two-factor sign-in is off"}

    def get_sessions(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Signed-in sessions of this user."""
        sess, user = self._current_user()
        return {"sessions": [
            {"id": r["id"], "current": r["id"] == sess.id, "created_at": r["created_at"],
             "last_seen_at": r["last_seen_at"], "ip": r["ip"], "user_agent": r["user_agent"]}
            for r in auth.list_sessions(self.conn, user["id"])]}

    def post_revoke_others(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Sign out every other session."""
        sess, user = self._current_user()
        self.read_json()
        n = auth.revoke_other_sessions(self.conn, user["id"], sess.id)
        self.security(f"{user['username']} signed out {n} other session(s) from {self.client_ip()}")
        return {"message": f"Signed out {n} other session{'s' if n != 1 else ''}"}

    # ================================================================ passkey management

    def get_passkeys(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """This user's passkeys."""
        _sess, user = self._current_user()
        return {"passkeys": [
            {"id": r["id"], "name": r["name"], "created_at": r["created_at"],
             "last_used_at": r["last_used_at"], "synced": bool(r["backed_up"]),
             "site": r["rp_id"]}
            for r in auth.list_passkeys(self.conn, user["id"])]}

    def post_passkey_options(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Start adding a passkey; needs the current password."""
        sess, user = self._current_user()
        data = self.read_json()
        origin, rp_id = self.passkey_site()
        name = str(data.get("name", "")).strip()[:60] or "Passkey"
        existing = auth.list_passkeys(self.conn, user["id"])
        if len(existing) >= auth.MAX_PASSKEYS:
            raise HttpError(400, f"You already have {auth.MAX_PASSKEYS} passkeys. Remove one first.")
        self._check_password(user, data.get("password"), "add a passkey")
        challenge = webauthn.b64url(secrets.token_bytes(32))
        self.ctx.challenges.put(challenge, {"kind": "register", "origin": origin, "rp_id": rp_id,
                                            "user_id": user["id"], "session_id": sess.id,
                                            "name": name})
        handle = auth.user_handle(self.conn, user["id"])
        return {"publicKey": webauthn.registration_options(
            rp_id, handle, user["username"], challenge,
            [r["credential_id"] for r in existing])}

    def post_passkey_register(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Finish adding a passkey."""
        sess, user = self._current_user()
        data = self.read_json()
        cred = data.get("credential")
        try:
            challenge = webauthn.challenge_of(cred)
            pending = self.ctx.challenges.pop(challenge)
            if (not isinstance(pending, dict) or pending.get("kind") != "register"
                    or pending.get("user_id") != user["id"]
                    or pending.get("session_id") != sess.id):
                raise webauthn.WebAuthnError("This request expired. Start again.")
            new = webauthn.verify_registration(cred, challenge, pending["origin"], pending["rp_id"])
        except webauthn.WebAuthnError as err:
            raise HttpError(400, str(err)) from None
        if auth.get_passkey(self.conn, new.credential_id):
            raise HttpError(409, "That passkey is already registered")
        auth.add_passkey(self.conn, user["id"], pending["name"], pending["rp_id"],
                         new.credential_id, new.public_key, new.alg, new.sign_count,
                         new.transports, new.backed_up)
        self.security(f"Passkey '{pending['name']}' added for {user['username']} "
                      f"from {self.client_ip()}")
        return {"message": f"Passkey '{pending['name']}' added"}

    def post_passkey_delete(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Remove one passkey."""
        _sess, user = self._current_user()
        self.read_json()
        row = auth.delete_passkey(self.conn, user["id"], int(m.group(1)))
        if row is None:
            raise HttpError(404, "No such passkey")
        self.security(f"Passkey '{row['name']}' removed for {user['username']} "
                      f"from {self.client_ip()}")
        return {"message": f"Passkey '{row['name']}' removed"}

    # ================================================================ users

    def post_username(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Change your own username; needs your password."""
        _sess, user = self._current_user()
        data = self.read_json()
        new = str(data.get("username", "")).strip()
        self._check_password(user, data.get("password"), "change the username")
        try:
            old = auth.rename_user(self.conn, user["id"], new)
        except auth.UserError as err:
            raise HttpError(400, str(err)) from None
        self.security(f"{old} renamed themselves to {new} from {self.client_ip()}")
        return {"message": f"Username changed to {new}"}

    def get_users(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """All users (admins only)."""
        me = self.require_session()
        return {"users": [
            {"id": r["id"], "username": r["username"], "role": r["role"],
             "created_at": r["created_at"], "must_change_password": bool(r["must_change_pw"]),
             "totp_enabled": bool(r["totp_enabled"]), "passkeys": r["passkeys"],
             "last_seen": r["last_seen"], "you": r["id"] == me.user_id}
            for r in auth.list_users(self.conn)]}

    def post_user_create(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Add a user with a temporary password (admins only)."""
        me = self.require_session()
        data = self.read_json()
        name = str(data.get("username", "")).strip()
        role = str(data.get("role", "viewer"))
        try:
            auth.create_user(self.conn, name, str(data.get("password", "")), role)
        except auth.UserError as err:
            raise HttpError(400, str(err)) from None
        self.security(f"{me.username} added {role} '{name}' from {self.client_ip()}")
        return {"message": f"Added {name}. They'll be asked to pick their own password "
                           "when they first sign in."}

    def _target(self, m: re.Match[str]) -> sqlite3.Row:
        user = auth.get_user(self.conn, int(m.group(1)))
        if user is None:
            raise HttpError(404, "No such user")
        return user

    def post_user_update(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Rename a user and/or change their role (admins only)."""
        me = self.require_session()
        target = self._target(m)
        data = self.read_json()
        changes = []
        try:
            if "username" in data and str(data["username"]).strip() != target["username"]:
                new = str(data["username"]).strip()
                auth.rename_user(self.conn, target["id"], new)
                changes.append(f"renamed '{target['username']}' to '{new}'")
            if "role" in data and data["role"] != target["role"]:
                auth.set_role(self.conn, target["id"], str(data["role"]))
                changes.append(f"made '{data.get('username', target['username'])}' {data['role']}")
        except auth.UserError as err:
            raise HttpError(400, str(err)) from None
        if not changes:
            return {"message": "Nothing to change"}
        self.security(f"{me.username} {' and '.join(changes)} from {self.client_ip()}")
        return {"message": "Saved"}

    def post_user_reset(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """New temporary password, 2FA off, passkeys removed, signed out (admins only)."""
        me = self.require_session()
        target = self._target(m)
        data = self.read_json()
        try:
            keys, sessions = auth.reset_sign_in(self.conn, target["id"], str(data.get("password", "")))
        except auth.UserError as err:
            raise HttpError(400, str(err)) from None
        self.security(f"{me.username} reset sign-in for '{target['username']}' from "
                      f"{self.client_ip()}: new temporary password, two-factor off, "
                      f"{keys} passkey(s) removed, {sessions} session(s) ended")
        return {"message": f"Reset {target['username']}. Give them the temporary password; "
                           "they'll choose a new one when they sign in."}

    def post_user_delete(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Remove a user (admins only; not yourself)."""
        me = self.require_session()
        target = self._target(m)
        self.read_json()
        if target["id"] == me.user_id:
            raise HttpError(400, "You can't remove yourself. Ask another admin.")
        try:
            auth.delete_user(self.conn, target["id"])
        except auth.UserError as err:
            raise HttpError(400, str(err)) from None
        self.security(f"{me.username} removed user '{target['username']}' from {self.client_ip()}")
        return {"message": f"Removed {target['username']}"}

    # ================================================================ settings

    def get_settings(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Every setting; secrets only say whether they are set (admins only)."""
        return {"settings": self.ctx.settings.public(),
                "sonarr_reachable": self.ctx.settings.get("sonarr_reachable")}

    def put_settings(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Save some settings (admins only).

        A secret is replaced only by a non-empty value; list it in ``clear`` to remove it.
        """
        me = self.require_session()
        data = self.read_json()
        values = data.get("settings") or {}
        clear = data.get("clear") or []
        reset = data.get("reset") or []
        if not isinstance(reset, list) or any(k not in db.SETTINGS or db.SETTINGS[k].secret for k in reset):
            raise HttpError(400, "reset takes a list of setting names")

        if not isinstance(values, dict) or not isinstance(clear, list):
            raise HttpError(400, "Send {\"settings\": {...}}")
        changes: dict[str, Any] = {}
        for key, value in values.items():
            spec = db.SETTINGS.get(key)
            if spec is None:
                raise HttpError(400, f"{key}: unknown setting")
            if spec.secret and (value is None or value == ""):
                continue
            changes[key] = value
        for key in clear:
            if key not in db.SETTINGS or not db.SETTINGS[key].secret:
                raise HttpError(400, f"{key}: only secrets can be cleared")
            changes[key] = ""
        if "sonarr_url" in changes and changes["sonarr_url"]:
            changes["sonarr_url"] = str(changes["sonarr_url"]).strip().rstrip("/")
        try:
            saved = self.ctx.settings.set_many(changes)
        except db.SettingError as err:
            raise HttpError(400, str(err)) from None
        # Resets happen only after every other value was accepted.
        for key in reset:
            self.ctx.settings.clear(key)
        if reset:
            db.log_activity(self.conn, "settings", f"{me.username} reset to default: {', '.join(sorted(reset))}")
        if saved:
            shown = ", ".join(sorted(saved))
            db.log_activity(self.conn, "settings", f"{me.username} changed settings: {shown}")
        if {"sonarr_url", "sonarr_api_key", "auto_watch_anime", "auto_watch_tags"} & set(saved):
            self.ctx.settings.set_state("series_refreshed_at", 0)   # next series refresh applies them
        if {"check_interval_hours", "run_at_hour"} & set(saved) and self.ctx.engine is not None:
            self.ctx.engine.reschedule()
        return {"message": "Saved" if saved or reset else "Nothing to change",
                "settings": self.ctx.settings.public()}

    def post_test_sonarr(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Try the Sonarr connection, with unsaved values if given (admins only)."""
        data = self.read_json()
        url = str(data.get("sonarr_url") or self.ctx.settings.get("sonarr_url") or "")
        key = str(data.get("sonarr_api_key") or self.ctx.settings.get("sonarr_api_key") or "")
        if not url:
            raise HttpError(400, "Enter the Sonarr URL first")
        if not key:
            raise HttpError(400, "Enter the Sonarr API key first (Sonarr > Settings > General)")
        try:
            client = SonarrClient(url, key, timeout=10, retry_delays=())
            status = client.system_status()
        except SonarrError as err:
            if not data.get("sonarr_url") and not data.get("sonarr_api_key"):
                self.ctx.settings.set_state("sonarr_reachable", False)
            # A failed test is a normal answer, not a failed request.
            return {"ok": False, "error": err.message}
        if not data.get("sonarr_url") and not data.get("sonarr_api_key"):
            self.ctx.settings.set_state("sonarr_reachable", True)
        name = f" ({status.instance_name})" if status.instance_name and status.instance_name != "Sonarr" else ""
        return {"ok": True, "version": status.version,
                "message": f"Connected to Sonarr {status.version}{name}"}

    def post_test_discord(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Send a test alert, to an unsaved webhook URL if given (admins only)."""
        from dubarr import notify
        data = self.read_json()
        url = str(data.get("discord_webhook_url") or "").strip()
        mention = data.get("discord_mention")
        try:
            if url:
                url = db.validate_setting("discord_webhook_url", url)
            if mention is not None:
                mention = db.validate_setting("discord_mention", mention)
        except db.SettingError as err:
            raise HttpError(400, str(err)) from None
        url = url or self.ctx.settings.get("discord_webhook_url")
        if not url:
            raise HttpError(400, "Paste a Discord webhook URL first")
        mention = self.ctx.settings.get("discord_mention") if mention is None else mention
        sender = self.ctx.notifier or notify.Notifier(self.ctx.database, self.ctx.settings)
        error = sender.send(url, notify.build_payload("test", {}, mention, self.ctx.public_url))
        if error:
            return {"ok": False, "error": f"Discord didn't accept it: {error}"}
        return {"ok": True, "message": "Sent. Check your Discord channel."}

    # ================================================================ series

    def get_series(self, _m: re.Match[str], q: dict[str, str]) -> Any:
        """Series from Sonarr (refreshed at most every 5 minutes)."""
        warning = None
        try:
            engine.refresh_series(self.conn, self.ctx.settings, engine.make_client(self.ctx.settings),
                                  force=q.get("refresh") == "1" and self.require_session().is_admin)
        except SonarrError as err:
            warning = err.message
        base = ("SELECT sonarr_id, title, year, series_type, original_language, poster_url, watch_locked, "
                "monitored, episode_file_count, watched, last_checked_at, english_files, "
                "missing_english_files, unknown_files FROM series WHERE removed_from_sonarr = 0")
        args: list[Any] = []
        filters = ""
        if q.get("watched") == "1":
            filters += " AND watched = 1"
        if q.get("q"):
            filters += " AND title LIKE ? ESCAPE '\\'"
            needle = q["q"][:100].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            args.append(f"%{needle}%")
        # Anime: Sonarr's series type, or Japanese as the original language (many anime are
        # left as "Standard" in Sonarr). Series you watch always show.
        anime = " AND (series_type = 'anime' OR original_language = 'Japanese' OR watched = 1)"
        order = " ORDER BY sort_title COLLATE NOCASE"
        sql = base + filters + (anime if q.get("anime") == "1" else "")
        rows = self.conn.execute(sql + order, args).fetchall()
        hidden = 0
        if q.get("anime") == "1":
            hidden = self.conn.execute(
                f"SELECT COUNT(*) FROM ({base + filters}) WHERE NOT (series_type = 'anime' "
                "OR original_language = 'Japanese' OR watched = 1)", args).fetchone()[0]
        return {"series": [dict(r) for r in rows], "warning": warning, "hidden_by_anime_filter": hidden}

    def post_series_watch(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Watch or stop watching a series (admins only)."""
        me = self.require_session()
        data = self.read_json()
        watched = data.get("watched")
        if not isinstance(watched, bool):
            raise HttpError(400, "Send {\"watched\": true} or false")
        row = engine.set_watched(self.conn, int(m.group(1)), watched)
        if row is None:
            raise HttpError(404, "No such series")
        verb = "started watching" if watched else "stopped watching"
        db.log_activity(self.conn, "settings", f"{me.username} {verb} {row['title']}",
                        series_id=row["sonarr_id"])
        return {"message": f"{'Watching' if watched else 'Stopped watching'} {row['title']}"}

    # ================================================================ dashboard and runs

    def get_status(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Counts, last and next run, and warnings for the dashboard."""
        c = self.conn
        one = lambda sql, *a: c.execute(sql, a).fetchone()[0]  # noqa: E731
        last = c.execute("SELECT * FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        warnings = []
        reachable = self.ctx.settings.get("sonarr_reachable")
        if not self.ctx.settings.get("sonarr_url") or not self.ctx.settings.get("sonarr_api_key"):
            warnings.append({"kind": "setup", "message": "Sonarr isn't set up yet. Add its URL and API key in Settings."})
        elif reachable is False:
            warnings.append({"kind": "sonarr", "message": "Dubarr couldn't reach Sonarr last time it tried. "
                                                          "Check Settings > Test connection."})
        for h in (self.ctx.settings.get("sonarr_health") or {}).get("items", []):
            warnings.append({"kind": "health", "level": h["type"], "message": f"Sonarr {h['type']}: {h['message']}",
                             "wiki": h["wiki"] if h["wiki"].startswith("https://") else ""})
        check = self.ctx.settings.get("profile_check") or {}
        bad = [r for r in check.get("rows", []) if not r.get("ready")]
        if bad:
            names = ", ".join(f"'{r['name']}' ({r['reason']})" for r in bad[:3])
            warnings.append({"kind": "profile", "message": f"Sonarr may refuse dubs as \"not an upgrade\": {names}.",
                             "action": "fix_profile"})
        if one("SELECT COUNT(*) FROM series WHERE watched = 1 AND removed_from_sonarr = 0") == 0:
            warnings.append({"kind": "watch", "message": "No series are being watched yet. Tick some on the Series tab."})
        eng = self.ctx.engine
        return {
            "watched_series": one("SELECT COUNT(*) FROM series WHERE watched = 1 AND removed_from_sonarr = 0"),
            "english_files": one("SELECT COUNT(*) FROM episodes e JOIN series s ON s.sonarr_id = e.series_id "
                                 "WHERE s.watched = 1 AND e.audio_class = 'english'"),
            "missing_english": one("SELECT COUNT(*) FROM episodes e JOIN series s ON s.sonarr_id = e.series_id "
                                   "WHERE s.watched = 1 AND e.audio_class = 'no_english' "
                                   "AND e.state NOT IN ('skipped', 'unmonitored')"),
            "unknown_files": one("SELECT COUNT(*) FROM episodes e JOIN series s ON s.sonarr_id = e.series_id "
                                 "WHERE s.watched = 1 AND e.audio_class = 'unknown'"),
            "pending": one("SELECT COUNT(*) FROM finds WHERE status = 'pending'"),
            "in_progress": one("SELECT COUNT(*) FROM finds WHERE status IN ('approved', 'grabbed', 'importing')"),
            "import_blocked": one("SELECT COUNT(*) FROM finds WHERE status = 'import_blocked'"),
            "imported": one("SELECT COUNT(*) FROM finds WHERE status = 'imported'"),
            "last_run": dict(last) if last else None,
            "next_run_at": self.ctx.settings.get("next_run_at"),
            "running": bool(eng and eng.is_running()),
            "require_approval": self.ctx.settings.get("require_approval"),
            "sonarr_reachable": reachable,
            "warnings": warnings,
        }

    def post_run(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Check now: start a run (one series or all watched). 409 while one runs."""
        me = self.require_session()
        data = self.read_json()
        series_id = data.get("series_id")
        if series_id is not None and not isinstance(series_id, int):
            raise HttpError(400, "series_id must be a number or null")
        try:
            run_id = self.ctx.engine.start_run("manual", series_id)
        except RunBusy:
            raise HttpError(409, "A check is already running") from None
        db.log_activity(self.conn, "run", f"{me.username} pressed Check now", series_id)
        self.send_json(202, {"run_id": run_id})
        return None

    def get_run_current(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Live progress of the running check, or the last one."""
        eng = self.ctx.engine
        p = eng.progress if eng else None
        if p is not None:
            return {"running": True, "progress": p.__dict__}
        last = eng.last_progress if eng else None
        return {"running": False, "progress": last.__dict__ if last else None}

    def get_runs(self, _m: re.Match[str], q: dict[str, str]) -> Any:
        """Recent runs."""
        limit = min(max(_int(q.get("limit"), 20), 1), 200)
        rows = self.conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return {"runs": [dict(r) for r in rows]}

    # ================================================================ finds

    def _find_rows(self, where: str, args: tuple[Any, ...], limit: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT f.*, s.title AS series_title, s.poster_url FROM finds f "
            f"JOIN series s ON s.sonarr_id = f.series_id WHERE {where} ORDER BY f.id DESC LIMIT ?",
            (*args, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            ids = _json.loads(d.pop("episode_ids_json") or "[]") or [d["episode_id"]]
            eps = self.conn.execute(
                f"SELECT sonarr_episode_id, season_number, episode_number, title, file_quality, "
                f"audio_languages_raw, file_relative_path FROM episodes WHERE sonarr_episode_id IN "
                f"({','.join('?' * len(ids))}) ORDER BY season_number, episode_number", ids).fetchall()
            d["episodes"] = [{"id": e[0], "season": e[1], "episode": e[2], "title": e[3],
                              "quality": (_json.loads(e[4] or "{}") or {}).get("name"),
                              "audio": e[5], "file": e[6]} for e in eps]
            d["languages"] = _json.loads(d.pop("languages_json") or "[]")
            d["sonarr_rejections"] = _json.loads(d.pop("sonarr_rejections_json") or "[]")
            d["label"] = self.ctx.engine.find_label(d["id"]) if self.ctx.engine else d["series_title"]
            d.pop("guid", None)
            out.append(d)
        return out

    def get_finds(self, _m: re.Match[str], q: dict[str, str]) -> Any:
        """Pending finds (status=pending) or history (status=history), newest first."""
        status = q.get("status", "pending")
        limit = min(max(_int(q.get("limit"), 200), 1), 500)
        if status == "pending":
            return {"finds": self._find_rows("f.status = 'pending'", (), limit)}
        if status == "history":
            return {"finds": self._find_rows("f.status != 'pending'", (), limit)}
        if status in db.FIND_STATUSES:
            return {"finds": self._find_rows("f.status = ?", (status,), limit)}
        raise HttpError(400, "Unknown status")

    def _approve(self, find_id: int, user: str) -> None:
        row = self.conn.execute("SELECT status, sonarr_rejections_json FROM finds WHERE id = ?",
                                (find_id,)).fetchone()
        if row is None:
            raise HttpError(404, "No such find")
        if row["status"] != "pending":
            raise HttpError(409, "That find isn't waiting for approval any more")
        if _json.loads(row["sonarr_rejections_json"] or "[]"):
            raise HttpError(409, "Sonarr rejects this release, so it needs Grab anyway (with a preview)")
        self.ctx.engine.approve(find_id, user)

    def post_find_approve(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Approve one find; the worker grabs it shortly."""
        me = self.require_session()
        self.read_json()
        self._approve(int(m.group(1)), me.username)
        return {"message": "Approved. Dubarr will send it to Sonarr in a moment."}

    def post_find_reject(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Reject one find; that release is never offered again for the episode."""
        me = self.require_session()
        self.read_json()
        try:
            self.ctx.engine.reject(int(m.group(1)), me.username)
        except ValueError as err:
            raise HttpError(409, str(err)) from None
        return {"message": "Rejected. Dubarr won't offer that release again."}

    def post_finds_bulk(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Approve or reject many: by ids, by series, or all pending."""
        me = self.require_session()
        data = self.read_json()
        action = data.get("action")
        if action not in ("approve", "reject"):
            raise HttpError(400, "action must be approve or reject")
        if data.get("all"):
            ids = [r[0] for r in self.conn.execute("SELECT id FROM finds WHERE status = 'pending'")]
        elif data.get("series_id") is not None:
            ids = [r[0] for r in self.conn.execute(
                "SELECT id FROM finds WHERE status = 'pending' AND series_id = ?", (_int(data["series_id"]),))]
        else:
            ids = [_int(i) for i in data.get("ids") or []]
        done, skipped = 0, []
        for fid in ids:
            try:
                if action == "approve":
                    self._approve(fid, me.username)
                else:
                    self.ctx.engine.reject(fid, me.username)
                done += 1
            except (HttpError, ValueError) as err:
                skipped.append({"id": fid, "reason": getattr(err, "message", str(err))})
        verb = "Approved" if action == "approve" else "Rejected"
        msg = f"{verb} {done}" + (f"; {len(skipped)} skipped (Sonarr rejects them or they changed)" if skipped else "")
        return {"message": msg, "done": done, "skipped": skipped}

    # ================================================================ series detail and episodes

    def get_series_detail(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """One series with every tracked episode."""
        sid = int(m.group(1))
        s = self.conn.execute("SELECT * FROM series WHERE sonarr_id = ?", (sid,)).fetchone()
        if s is None:
            raise HttpError(404, "No such series")
        eps = self.conn.execute(
            "SELECT sonarr_episode_id AS id, season_number, episode_number, title, audio_languages_raw, "
            "audio_class, state, file_quality, last_searched_at, next_search_after, search_count, last_error, "
            "EXISTS (SELECT 1 FROM search_results r WHERE r.episode_id = episodes.sonarr_episode_id) AS has_results "
            "FROM episodes WHERE series_id = ? ORDER BY season_number, episode_number", (sid,)).fetchall()
        episodes = []
        for e in eps:
            d = dict(e)
            d["quality"] = (_json.loads(d.pop("file_quality") or "{}") or {}).get("name")
            episodes.append(d)
        return {"series": dict(s), "episodes": episodes}

    def post_episode_action(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Skip, unskip or retry one episode."""
        me = self.require_session()
        self.read_json()
        eid, action = int(m.group(1)), m.group(2)
        if action == "retry":
            if not self.ctx.engine.retry_episode(eid):
                raise HttpError(409, "Only episodes waiting for a dub can be retried")
            return {"message": "It'll be searched on the next check"}
        n = self.ctx.engine.skip_episodes([eid], me.username, skip=action == "skip")
        if not n:
            raise HttpError(404, "No such episode" if action == "skip" else "That episode isn't skipped")
        return {"message": "Skipped" if action == "skip" else "Unskipped"}

    def post_episode_search(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Search now: search one episode straight away, ignoring its wait and the per-check limit."""
        me = self.require_session()
        self.read_json()
        eid = int(m.group(1))
        ep = self.conn.execute("SELECT series_id, state FROM episodes WHERE sonarr_episode_id = ?", (eid,)).fetchone()
        if ep is None:
            raise HttpError(404, "No such episode (check the series first)")
        if ep["state"] not in engine.SEARCH_NOW_STATES:
            reasons = {"pending": "it already has a find waiting for approval",
                       "grabbed": "a grab is already on its way", "importing": "a grab is already on its way",
                       "import_blocked": "a grab is waiting for Import anyway", "skipped": "it's skipped",
                       "ok": "it already has English audio (or unknown audio, which isn't searched)",
                       "upgraded": "it already has English audio"}
            raise HttpError(409, "Can't search this episode now: " + reasons.get(ep["state"], ep["state"]))
        try:
            run_id = self.ctx.engine.start_run("manual", int(ep["series_id"]), [eid])
        except RunBusy:
            raise HttpError(409, "A check is already running; try again when it finishes") from None
        db.log_activity(self.conn, "run", f"{me.username} pressed Search now", ep["series_id"], eid)
        self.send_json(202, {"run_id": run_id})
        return None

    def get_episode_results(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Every result of the episode's latest search, with Dubarr's verdict."""
        row = self.conn.execute("SELECT * FROM search_results WHERE episode_id = ?", (int(m.group(1)),)).fetchone()
        if row is None:
            return {"searched": False, "results": []}
        return {"searched": True, "ts": row["ts"], "kind": row["kind"], "total": row["total"],
                "results": _json.loads(row["results_json"])}

    def post_series_skip_season(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Skip or unskip a whole season."""
        me = self.require_session()
        data = self.read_json()
        season = data.get("season")
        if not isinstance(season, int):
            raise HttpError(400, "season must be a number")
        ids = [r[0] for r in self.conn.execute(
            "SELECT sonarr_episode_id FROM episodes WHERE series_id = ? AND season_number = ?",
            (int(m.group(1)), season))]
        n = self.ctx.engine.skip_episodes(ids, me.username, skip=bool(data.get("skip", True)))
        return {"message": f"{'Skipped' if data.get('skip', True) else 'Unskipped'} {n} episodes"}

    def post_series_rescan(self, m: re.Match[str], _q: dict[str, str]) -> Any:
        """Ask Sonarr to re-read this series' files (an allowed automatic write)."""
        me = self.require_session()
        self.read_json()
        sid = int(m.group(1))
        try:
            engine.make_client(self.ctx.settings).rescan_series(sid)
        except SonarrError as err:
            raise HttpError(502, err.message) from None
        db.log_activity(self.conn, "run", f"{me.username} asked Sonarr to rescan a series", sid)
        return {"message": "Sonarr is rescanning. Check again in a minute to see new audio info."}

    # ================================================================ Sonarr fixes (preview, confirm, undo)

    def get_sonarr_profiles(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Profile check table and dub formats (admins only)."""
        try:
            return self.ctx.fixer.profiles_view()
        except FixError as err:
            # Not set up or unreachable is a normal state for this page, not a failed request.
            return {"error": err.message, "profiles": [], "dub_formats": [],
                    "format_name": self.ctx.settings.get("dub_format_name"),
                    "min_score": int(self.ctx.settings.get("dub_format_score"))}

    def get_sonarr_changes(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Every confirmed Sonarr change, with Undo where possible (admins only)."""
        return {"changes": self.ctx.fixer.changes()}

    def post_sonarr_preview(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Build the exact change and a one-time confirm token (admins only)."""
        sess = self.require_session()
        data = self.read_json()
        try:
            return self.ctx.fixer.preview(str(data.get("action", "")), data, sess.user_id, sess.id)
        except FixError as err:
            raise HttpError(err.status, err.message) from None

    def post_sonarr_confirm(self, _m: re.Match[str], _q: dict[str, str]) -> Any:
        """Make a previewed change (admins only; the token works once, for 10 minutes)."""
        sess = self.require_session()
        data = self.read_json()
        try:
            return self.ctx.fixer.confirm(str(data.get("confirm_token", "")), sess.user_id, sess.id, sess.username)
        except FixError as err:
            raise HttpError(err.status, err.message) from None

    # ================================================================ activity

    def get_activity(self, _m: re.Match[str], q: dict[str, str]) -> Any:
        """Recent Activity rows, optionally of one kind."""
        sess = self.require_session()
        limit = min(max(_int(q.get("limit"), 100), 1), 500)
        kind = q.get("kind", "")
        if kind and kind not in db.ACTIVITY_KINDS:
            raise HttpError(400, "Unknown activity kind")
        if kind == "security" and not sess.is_admin:
            raise HttpError(403, "Only admins can see the security log")
        sql = "SELECT id, ts, kind, message, series_id, episode_id FROM activity"
        args: list[Any] = []
        if kind:
            sql += " WHERE kind = ?"
            args.append(kind)
        elif not sess.is_admin:
            sql += " WHERE kind != 'security'"
        rows = self.conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        return {"activity": [dict(r) for r in rows]}


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _int(value: object, default: int = 0) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _r(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)


PUBLIC, USER, ADMIN = "public", "user", "admin"

# (method, path regex, handler, who may call it)
ROUTES: list[tuple[str, re.Pattern[str], Route, str]] = [
    ("GET", _r(r"/healthz"), Handler.get_healthz, PUBLIC),
    ("GET", _r(r"/favicon\.(?:svg|ico)"), Handler.get_favicon, PUBLIC),
    ("GET", _r(r"/static/([A-Za-z0-9_.-]+)"), Handler.get_static, PUBLIC),
    ("GET", _r(r"/login"), Handler.get_login, PUBLIC),
    ("POST", _r(r"/login"), Handler.post_login, PUBLIC),
    ("GET", _r(r"/login/2fa"), Handler.get_login_2fa, PUBLIC),
    ("POST", _r(r"/login/2fa"), Handler.post_login_2fa, PUBLIC),
    ("POST", _r(r"/logout"), Handler.post_logout, PUBLIC),
    ("POST", _r(r"/api/passkey/login/options"), Handler.post_passkey_login_options, PUBLIC),
    ("POST", _r(r"/api/passkey/login"), Handler.post_passkey_login, PUBLIC),
    ("GET", _r(r"/"), Handler.get_index, USER),
    ("GET", _r(r"/api/me"), Handler.get_me, USER),
    ("POST", _r(r"/api/account/password"), Handler.post_password, USER),
    ("POST", _r(r"/api/account/username"), Handler.post_username, USER),
    ("POST", _r(r"/api/account/totp/setup"), Handler.post_totp_setup, USER),
    ("POST", _r(r"/api/account/totp/enable"), Handler.post_totp_enable, USER),
    ("POST", _r(r"/api/account/totp/disable"), Handler.post_totp_disable, USER),
    ("GET", _r(r"/api/account/sessions"), Handler.get_sessions, USER),
    ("POST", _r(r"/api/account/sessions/revoke-others"), Handler.post_revoke_others, USER),
    ("GET", _r(r"/api/account/passkeys"), Handler.get_passkeys, USER),
    ("POST", _r(r"/api/account/passkeys/options"), Handler.post_passkey_options, USER),
    ("POST", _r(r"/api/account/passkeys"), Handler.post_passkey_register, USER),
    ("POST", _r(r"/api/account/passkeys/(\d+)/delete"), Handler.post_passkey_delete, USER),
    ("GET", _r(r"/api/users"), Handler.get_users, ADMIN),
    ("POST", _r(r"/api/users"), Handler.post_user_create, ADMIN),
    ("POST", _r(r"/api/users/(\d+)"), Handler.post_user_update, ADMIN),
    ("POST", _r(r"/api/users/(\d+)/reset"), Handler.post_user_reset, ADMIN),
    ("POST", _r(r"/api/users/(\d+)/delete"), Handler.post_user_delete, ADMIN),
    ("GET", _r(r"/api/settings"), Handler.get_settings, ADMIN),
    ("PUT", _r(r"/api/settings"), Handler.put_settings, ADMIN),
    ("POST", _r(r"/api/settings/test-sonarr"), Handler.post_test_sonarr, ADMIN),
    ("POST", _r(r"/api/settings/test-discord"), Handler.post_test_discord, ADMIN),
    ("GET", _r(r"/api/series"), Handler.get_series, USER),
    ("POST", _r(r"/api/series/(\d+)/watch"), Handler.post_series_watch, ADMIN),
    ("GET", _r(r"/api/status"), Handler.get_status, USER),
    ("POST", _r(r"/api/runs"), Handler.post_run, ADMIN),
    ("GET", _r(r"/api/runs/current"), Handler.get_run_current, USER),
    ("GET", _r(r"/api/runs"), Handler.get_runs, USER),
    ("GET", _r(r"/api/finds"), Handler.get_finds, USER),
    ("POST", _r(r"/api/finds/(\d+)/approve"), Handler.post_find_approve, ADMIN),
    ("POST", _r(r"/api/finds/(\d+)/reject"), Handler.post_find_reject, ADMIN),
    ("POST", _r(r"/api/finds/bulk"), Handler.post_finds_bulk, ADMIN),
    ("GET", _r(r"/api/series/(\d+)"), Handler.get_series_detail, USER),
    ("POST", _r(r"/api/series/(\d+)/skip-season"), Handler.post_series_skip_season, ADMIN),
    ("POST", _r(r"/api/series/(\d+)/rescan"), Handler.post_series_rescan, ADMIN),
    ("POST", _r(r"/api/episodes/(\d+)/(skip|unskip|retry)"), Handler.post_episode_action, ADMIN),
    ("POST", _r(r"/api/episodes/(\d+)/search"), Handler.post_episode_search, ADMIN),
    ("GET", _r(r"/api/episodes/(\d+)/results"), Handler.get_episode_results, USER),
    ("GET", _r(r"/api/sonarr/profiles"), Handler.get_sonarr_profiles, ADMIN),
    ("GET", _r(r"/api/sonarr/changes"), Handler.get_sonarr_changes, ADMIN),
    ("POST", _r(r"/api/sonarr/preview"), Handler.post_sonarr_preview, ADMIN),
    ("POST", _r(r"/api/sonarr/confirm"), Handler.post_sonarr_confirm, ADMIN),
    ("GET", _r(r"/api/activity"), Handler.get_activity, USER),
]
