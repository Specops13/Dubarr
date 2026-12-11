"""End-to-end sign-in and account tests against the real server.

Covers the login page, sessions, lockouts, cross-site blocking, security
headers, password change, the default-password banner, two-factor codes,
passkeys (through a pretend HTTPS proxy) and the security log.
"""

from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.cookies import SimpleCookie

import app
from dubarr import auth
from dubarr.webauthn import b64url
from fakes.fake_authenticator import FakeAuthenticator

PUBLIC_HOST = "dubarr.example.com"


class Client:
    """A tiny browser: keeps cookies and sends Origin like a real one."""

    def __init__(self, port: int, host: str | None = None, https: bool = False,
                 ip: str = "") -> None:
        self.port = port
        self.host = host or f"127.0.0.1:{port}"
        self.https = https
        self.ip = ip
        self.cookies: dict[str, str] = {}

    @property
    def origin(self) -> str:
        return ("https://" if self.https else "http://") + self.host

    def request(self, method: str, path: str, json_body: object = None,
                form: dict[str, str] | None = None, headers: dict[str, str] | None = None,
                origin: str | None = "auto") -> tuple[int, http.client.HTTPMessage, bytes]:
        h = {"Host": self.host, "User-Agent": "Mozilla/5.0 (X11; Linux) Firefox/130.0"}
        if origin == "auto" and method != "GET":
            h["Origin"] = self.origin
        elif origin not in (None, "auto"):
            h["Origin"] = origin
        if self.https:
            h["X-Forwarded-Proto"] = "https"
        if self.ip:
            h["X-Forwarded-For"] = self.ip
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode()
            h["Content-Type"] = "application/json"
        elif form is not None:
            body = urllib.parse.urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        h.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=h)
        resp = conn.getresponse()
        data = resp.read()
        for raw in resp.headers.get_all("Set-Cookie") or []:
            jar = SimpleCookie(raw)
            for name, morsel in jar.items():
                if morsel["max-age"] == "0" or not morsel.value:
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = morsel.value
        conn.close()
        return resp.status, resp.headers, data

    def api(self, method: str, path: str, body: object = None) -> tuple[int, dict]:
        status, _, data = self.request(method, path, json_body={} if body is None and method != "GET" else body)
        return status, (json.loads(data) if data else {})

    def login(self, username: str = "admin", password: str = "changeme") -> tuple[int, str]:
        status, headers, _ = self.request("POST", "/login",
                                          form={"username": username, "password": password})
        return status, headers.get("Location", "")


class ServerCase(unittest.TestCase):
    """Starts Dubarr on a free port with a temp data dir."""

    ENV: dict[str, str] = {}

    def setUp(self) -> None:
        self._it = auth.PBKDF2_ITERATIONS
        auth.PBKDF2_ITERATIONS = 1000   # keep tests fast; strength is tested elsewhere
        self.tmp = tempfile.TemporaryDirectory()
        env = {"DATA_DIR": os.path.join(self.tmp.name, "data"), "HOST": "127.0.0.1",
               "TRUSTED_PROXIES": "127.0.0.1", "SONARR_API_KEY": "sonarr-key-abc123", **self.ENV}
        cfg = app.load_config(env)
        cfg = app.Config(**{**cfg.__dict__, "port": 0})
        self.server, self.ctx = app.create_app(cfg)
        self.ctx.web.limiter.brake_delay = 0
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.ctx.database.close()
        self.tmp.cleanup()
        auth.PBKDF2_ITERATIONS = self._it

    def client(self, **kw: object) -> Client:
        return Client(self.port, **kw)

    def signed_in(self, **kw: object) -> Client:
        c = self.client(**kw)
        self.assertEqual(c.login(), (303, "/"))
        return c

    def security_log(self) -> list[str]:
        rows = self.ctx.conn.execute(
            "SELECT message FROM activity WHERE kind = 'security' ORDER BY id").fetchall()
        return [r[0] for r in rows]


class PublicAndHeaderTests(ServerCase):
    def test_healthz_needs_no_login(self) -> None:
        status, headers, body = self.client().request("GET", "/healthz")
        self.assertEqual((status, body), (200, b"ok"))
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "same-origin")

    def test_everything_else_needs_a_session(self) -> None:
        c = self.client()
        status, headers, _ = c.request("GET", "/")
        self.assertEqual((status, headers["Location"]), (303, "/login"))
        for path in ("/api/me", "/api/account/sessions", "/api/account/passkeys", "/api/activity"):
            self.assertEqual(c.request("GET", path)[0], 401, path)
        self.assertEqual(c.api("POST", "/api/account/password", {})[0], 401)
        self.assertEqual(c.request("GET", "/static/app.css")[0], 200)
        self.assertEqual(c.request("GET", "/static/index.html")[0], 404)
        self.assertEqual(c.request("GET", "/static/../app.py")[0], 404)
        self.assertEqual(c.request("GET", "/login")[0], 200)

    def test_login_page_has_no_inline_code(self) -> None:
        _, _, body = self.client().request("GET", "/login")
        page = body.decode()
        self.assertNotIn("<style", page)
        self.assertNotIn("style=", page)
        self.assertNotIn("onclick", page)
        for tag in page.split("<script")[1:]:
            self.assertIn("src=", tag.split(">")[0])

    def test_message_comes_from_a_fixed_list(self) -> None:
        _, _, body = self.client().request("GET", "/login?e=<script>alert(1)</script>")
        self.assertNotIn(b"<script>alert", body)
        self.assertIn(b"Sign in to continue.", body)

    def test_unknown_routes(self) -> None:
        c = self.signed_in()
        self.assertEqual(c.request("GET", "/api/nope")[0], 404)
        self.assertEqual(c.request("DELETE", "/api/me", origin="auto")[0], 405)


class LoginTests(ServerCase):
    def test_sign_in_cookie_and_banner(self) -> None:
        c = self.client()
        status, headers, _ = c.request("POST", "/login", form={"username": "admin", "password": "changeme"})
        self.assertEqual((status, headers["Location"]), (303, "/"))
        cookie = headers.get_all("Set-Cookie")[0]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie)
        status, me = c.api("GET", "/api/me")
        self.assertEqual((status, me["username"], me["must_change_password"]), (200, "admin", True))
        self.assertEqual(c.request("GET", "/login")[1]["Location"], "/")
        # Only the hash of the token is stored.
        token = c.cookies["dubarr_session"]
        hashes = [r[0] for r in self.ctx.conn.execute("SELECT token_hash FROM sessions")]
        self.assertEqual(hashes, [auth.token_hash(token)])

    def test_secure_host_cookie_behind_https_proxy(self) -> None:
        c = self.client(host=PUBLIC_HOST, https=True)
        _, headers, _ = c.request("POST", "/login", form={"username": "admin", "password": "changeme"})
        cookie = headers.get_all("Set-Cookie")[0]
        self.assertTrue(cookie.startswith("__Host-dubarr_session="))
        self.assertIn("; Secure", cookie)
        self.assertEqual(c.api("GET", "/api/me")[0], 200)
        _, h, _ = c.request("GET", "/healthz")
        self.assertIn("max-age", h["Strict-Transport-Security"])

    def test_wrong_password_and_lockout(self) -> None:
        c = self.client(ip="198.51.100.20")
        for _ in range(5):
            self.assertEqual(c.login(password="wrong"), (303, "/login?e=bad"))
        status, location = c.login()  # right password, but locked now
        self.assertEqual(status, 303)
        self.assertTrue(location.startswith("/login?e=locked&m=5"), location)
        self.assertNotIn("dubarr_session", c.cookies)
        # Another address is not affected.
        self.assertEqual(self.client(ip="198.51.100.21").login(), (303, "/"))
        log = self.security_log()
        self.assertTrue(any("Locked out 198.51.100.20 for 5 min" in m for m in log))
        self.assertEqual(sum("Failed sign-in" in m for m in log), 5)
        self.assertEqual(self.ctx.conn.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE ok = 0").fetchone()[0], 5)

    def test_unknown_user_is_a_failure(self) -> None:
        self.assertEqual(self.client().login(username="root"), (303, "/login?e=bad"))

    def test_logout(self) -> None:
        c = self.signed_in()
        status, headers, _ = c.request("POST", "/logout", form={})
        self.assertEqual((status, headers["Location"]), (303, "/login?e=out"))
        self.assertEqual(c.api("GET", "/api/me")[0], 401)
        self.assertEqual(self.ctx.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)


class CrossSiteTests(ServerCase):
    def test_state_changes_need_our_origin(self) -> None:
        c = self.client()
        form = {"username": "admin", "password": "changeme"}
        self.assertEqual(c.request("POST", "/login", form=form, origin=None)[0], 403)
        self.assertEqual(c.request("POST", "/login", form=form, origin="https://evil.example")[0], 403)
        self.assertEqual(c.request("POST", "/login", form=form, origin="null")[0], 403)
        # A Referer from our own host is accepted when Origin is missing.
        status, _, _ = c.request("POST", "/login", form=form, origin=None,
                                 headers={"Referer": f"http://{c.host}/login"})
        self.assertEqual(status, 303)
        status, _, body = c.request("POST", "/api/account/password",
                                    json_body={"current": "changeme", "new": "a-new-password-1"},
                                    origin="https://evil.example")
        self.assertEqual(status, 403)
        self.assertTrue(any("Blocked a cross-site" in m for m in self.security_log()))

    def test_api_needs_json(self) -> None:
        c = self.signed_in()
        status, _, _ = c.request("POST", "/api/account/sessions/revoke-others",
                                 headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)


class AccountTests(ServerCase):
    def test_change_password(self) -> None:
        c, other = self.signed_in(), self.signed_in()
        self.assertEqual(c.api("POST", "/api/account/password",
                               {"current": "nope", "new": "a-new-password-1"})[0], 400)
        status, r = c.api("POST", "/api/account/password", {"current": "changeme", "new": "short"})
        self.assertEqual(status, 400)
        self.assertIn("10 characters", r["error"])
        status, r = c.api("POST", "/api/account/password",
                          {"current": "changeme", "new": "a-new-password-1"})
        self.assertEqual((status, r["message"]), (200, "Password changed"))
        self.assertFalse(c.api("GET", "/api/me")[1]["must_change_password"])
        self.assertEqual(other.api("GET", "/api/me")[0], 401)   # other device signed out
        self.assertEqual(self.client().login(password="changeme")[1], "/login?e=bad")
        self.assertEqual(self.client().login(password="a-new-password-1")[1], "/")

    def test_sessions_list_and_revoke(self) -> None:
        c = self.signed_in()
        self.signed_in()
        self.signed_in()
        status, r = c.api("GET", "/api/account/sessions")
        self.assertEqual(len(r["sessions"]), 3)
        self.assertEqual(sum(s["current"] for s in r["sessions"]), 1)
        self.assertEqual(c.api("POST", "/api/account/sessions/revoke-others")[1]["message"],
                         "Signed out 2 other sessions")
        self.assertEqual(len(c.api("GET", "/api/account/sessions")[1]["sessions"]), 1)

    def test_secrets_encrypted_and_never_sent(self) -> None:
        row = self.ctx.conn.execute(
            "SELECT value, encrypted FROM settings WHERE key = 'sonarr_api_key'").fetchone()
        self.assertEqual(row[1], 1)
        self.assertNotIn("sonarr-key-abc123", row[0])
        self.assertEqual(self.ctx.settings.get("sonarr_api_key"), "sonarr-key-abc123")
        c = self.signed_in()
        for path in ("/api/me", "/api/activity", "/api/account/sessions"):
            self.assertNotIn(b"sonarr-key-abc123", c.request("GET", path)[2])

    def test_security_log_api(self) -> None:
        self.client().login(password="bad")
        c = self.signed_in()
        status, r = c.api("GET", "/api/activity?kind=security")
        messages = [a["message"] for a in r["activity"]]
        self.assertTrue(any("signed in with a password" in m for m in messages))
        self.assertTrue(any("Failed sign-in" in m for m in messages))
        self.assertEqual(c.api("GET", "/api/activity?kind=bogus")[0], 400)


class TwoFactorTests(ServerCase):
    def test_full_flow(self) -> None:
        c = self.signed_in()
        self.assertEqual(c.api("POST", "/api/account/totp/setup", {"password": "x"})[0], 400)
        status, r = c.api("POST", "/api/account/totp/setup", {"password": "changeme"})
        self.assertEqual(status, 200)
        self.assertTrue(r["qr"].startswith("data:image/svg+xml;base64,"))
        secret = r["secret"].replace(" ", "")
        self.assertEqual(c.api("POST", "/api/account/totp/enable", {"code": "000000"})[0], 400)
        step = int(time.time() // 30)
        status, r = c.api("POST", "/api/account/totp/enable", {"code": auth.totp_at(secret, step)})
        self.assertEqual((status, r["message"]), (200, "Two-factor sign-in is on"))
        enc = self.ctx.conn.execute("SELECT totp_secret_enc FROM users").fetchone()[0]
        self.assertTrue(enc.startswith("v1:"))
        self.assertNotIn(secret, enc)
        self.assertTrue(c.api("GET", "/api/me")[1]["totp_enabled"])

        # Password step leads to the code step, which is not a session yet.
        d = self.client()
        self.assertEqual(d.login(), (303, "/login/2fa"))
        self.assertIn("dubarr_pending", d.cookies)
        self.assertEqual(d.api("GET", "/api/me")[0], 401)
        self.assertEqual(d.request("GET", "/login/2fa")[0], 200)
        # The code already used to turn 2FA on can't be replayed.
        status, headers, _ = d.request("POST", "/login/2fa", form={"code": auth.totp_at(secret, step)})
        self.assertEqual(headers["Location"], "/login/2fa?e=code")
        status, headers, _ = d.request("POST", "/login/2fa", form={"code": auth.totp_at(secret, step + 1)})
        self.assertEqual(headers["Location"], "/")
        self.assertNotIn("dubarr_pending", d.cookies)
        self.assertEqual(d.api("GET", "/api/me")[0], 200)

        # Code step without the pending cookie is refused.
        e = self.client()
        self.assertEqual(e.request("POST", "/login/2fa", form={"code": "123456"})[1]["Location"],
                         "/login?e=expired")

        # Turning it off needs both the password and a fresh code.
        self.assertEqual(c.api("POST", "/api/account/totp/disable",
                               {"password": "changeme", "code": "000000"})[0], 400)
        self.assertEqual(c.api("POST", "/api/account/totp/disable",
                               {"password": "wrong", "code": auth.totp_at(secret, step - 1)})[0], 400)
        # step+1 was used to sign in, so only a later step would work; simulate the next window.
        self.ctx.conn.execute("UPDATE users SET totp_last_step = ?", (step - 2,))
        status, r = c.api("POST", "/api/account/totp/disable",
                          {"password": "changeme", "code": auth.totp_at(secret, step)})
        self.assertEqual((status, r["message"]), (200, "Two-factor sign-in is off"))
        self.assertEqual(self.client().login(), (303, "/"))
        log = self.security_log()
        self.assertTrue(any("Two-factor turned on" in m for m in log))
        self.assertTrue(any("Two-factor turned off" in m for m in log))


class PasskeyTests(ServerCase):
    def https_client(self) -> Client:
        return self.client(host=PUBLIC_HOST, https=True)

    def register(self, c: Client, dev: FakeAuthenticator, name: str = "Pixel") -> dict:
        status, opts = c.api("POST", "/api/account/passkeys/options",
                             {"name": name, "password": "changeme"})
        self.assertEqual(status, 200, opts)
        return c.api("POST", "/api/account/passkeys", {"credential": dev.create(opts, c.origin)})[1]

    def passkey_login(self, c: Client, dev: FakeAuthenticator, origin: str | None = None,
                      **kw: object) -> tuple[int, dict]:
        status, opts = c.api("POST", "/api/passkey/login/options")
        self.assertEqual(status, 200, opts)
        return c.api("POST", "/api/passkey/login", {"credential": dev.get(opts, origin or c.origin, **kw)})

    def test_register_sign_in_remove(self) -> None:
        c = self.signed_in(host=PUBLIC_HOST, https=True)
        dev = FakeAuthenticator()
        self.assertEqual(c.api("POST", "/api/account/passkeys/options",
                               {"name": "x", "password": "wrong"})[0], 400)
        self.assertEqual(self.register(c, dev)["message"], "Passkey 'Pixel' added")
        keys = c.api("GET", "/api/account/passkeys")[1]["passkeys"]
        self.assertEqual([(k["name"], k["site"]) for k in keys], [("Pixel", PUBLIC_HOST)])
        # The same device can't be added twice (browser gets it in excludeCredentials).
        status, opts = c.api("POST", "/api/account/passkeys/options", {"name": "again", "password": "changeme"})
        self.assertEqual([x["id"] for x in opts["publicKey"]["excludeCredentials"]],
                         [b64url(dev.credential_id)])

        # Sign in with the passkey alone: no password, no 2FA code.
        d = self.https_client()
        status, r = self.passkey_login(d, dev)
        self.assertEqual((status, r), (200, {"ok": True, "redirect": "/"}))
        self.assertIn("__Host-dubarr_session", d.cookies)
        self.assertEqual(d.api("GET", "/api/me")[0], 200)
        row = self.ctx.conn.execute("SELECT sign_count, last_used_at FROM passkeys").fetchone()
        self.assertEqual(row[0], 1)
        self.assertIsNotNone(row[1])

        # Remove it; then it no longer works.
        status, r = c.api("POST", f"/api/account/passkeys/{keys[0]['id']}/delete")
        self.assertEqual((status, r["message"]), (200, "Passkey 'Pixel' removed"))
        status, r = self.passkey_login(self.https_client(), dev)
        self.assertEqual(status, 400)
        self.assertIn("doesn't know this passkey", r["error"])
        log = self.security_log()
        for text in ("Passkey 'Pixel' added", "signed in with passkey 'Pixel'", "Passkey 'Pixel' removed"):
            self.assertTrue(any(text in m for m in log), text)

    def test_passkey_skips_two_factor(self) -> None:
        c = self.signed_in(host=PUBLIC_HOST, https=True)
        dev = FakeAuthenticator()
        self.register(c, dev)
        _, r = c.api("POST", "/api/account/totp/setup", {"password": "changeme"})
        secret = r["secret"].replace(" ", "")
        c.api("POST", "/api/account/totp/enable",
              {"code": auth.totp_at(secret, int(time.time() // 30))})
        self.assertEqual(self.https_client().login()[1], "/login/2fa")
        self.assertEqual(self.passkey_login(self.https_client(), dev)[0], 200)

    def test_rejections_count_toward_lockout(self) -> None:
        c = self.signed_in(host=PUBLIC_HOST, https=True)
        dev = FakeAuthenticator()
        self.register(c, dev)
        d = self.client(host=PUBLIC_HOST, https=True, ip="203.0.113.50")
        # A response can't be replayed: its challenge is single-use.
        status, opts = d.api("POST", "/api/passkey/login/options")
        cred = dev.get(opts, d.origin)
        self.assertEqual(d.api("POST", "/api/passkey/login", {"credential": cred})[0], 200)
        status, r = d.api("POST", "/api/passkey/login", {"credential": cred})
        self.assertEqual(status, 400)
        self.assertIn("expired", r["error"])
        status, r = self.passkey_login(d, dev, origin="https://evil.example")
        self.assertIn("evil.example", r["error"])
        status, r = self.passkey_login(d, dev, uv=False)
        self.assertIn("verify you", r["error"])
        for _ in range(2):
            self.assertEqual(self.passkey_login(d, dev, uv=False)[0], 400)
        status, r = d.api("POST", "/api/passkey/login/options")
        self.assertEqual(status, 429)
        self.assertIn("Too many attempts", r["error"])

    def test_needs_https_name(self) -> None:
        c = self.signed_in()   # plain http to 127.0.0.1
        status, r = c.api("POST", "/api/account/passkeys/options", {"name": "x", "password": "changeme"})
        self.assertEqual(status, 400)
        self.assertIn("IP address", r["error"])
        c2 = self.signed_in(host="dubarr.lan:8191")
        status, r = c2.api("POST", "/api/account/passkeys/options", {"name": "x", "password": "changeme"})
        self.assertIn("HTTPS", r["error"])
        c3 = self.signed_in(host=f"localhost:{self.port}")
        self.assertEqual(c3.api("POST", "/api/account/passkeys/options",
                                {"name": "x", "password": "changeme"})[0], 200)


class ForcedResetTests(ServerCase):
    ENV = {"FORCE_PASSWORD_RESET": "emergency-pass-1"}

    def test_reset_password_applies(self) -> None:
        self.assertEqual(self.client().login(password="changeme")[1], "/login?e=bad")
        c = self.client()
        self.assertEqual(c.login(password="emergency-pass-1"), (303, "/"))
        self.assertTrue(c.api("GET", "/api/me")[1]["must_change_password"])


class NoLoginTests(ServerCase):
    ENV = {"LOGIN_ENABLED": "false"}

    def test_everything_open(self) -> None:
        c = self.client()
        status, me = c.api("GET", "/api/me")
        self.assertEqual((status, me["username"], me["login_enabled"]), (200, "admin", False))
        self.assertEqual(c.request("GET", "/")[0], 200)
        self.assertEqual(c.request("GET", "/login")[1]["Location"], "/")
        # Cross-site protection still applies.
        self.assertEqual(c.request("POST", "/api/account/sessions/revoke-others",
                                   json_body={}, origin="https://evil.example")[0], 403)


if __name__ == "__main__":
    unittest.main()
