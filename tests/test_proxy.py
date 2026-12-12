"""Passkeys and warnings behind a reverse proxy that isn't in TRUSTED_PROXIES
(for example Nginx Proxy Manager before TRUSTED_PROXIES is set)."""

from __future__ import annotations

from fakes.fake_authenticator import FakeAuthenticator
from test_web import PUBLIC_HOST, ServerCase

HOST = "dubarr.mobztest.example"


class UntrustedProxyTests(ServerCase):
    ENV = {"TRUSTED_PROXIES": ""}

    def test_passkeys_work_without_trusted_proxies(self) -> None:
        c = self.signed_in(host=HOST, https=True)   # sends X-Forwarded-Proto: https, Origin https://...
        dev = FakeAuthenticator()
        status, opts = c.api("POST", "/api/account/passkeys/options", {"name": "Phone", "password": "changeme"})
        self.assertEqual(status, 200, opts)
        self.assertEqual(opts["publicKey"]["rp"]["id"], HOST)
        self.assertEqual(c.api("POST", "/api/account/passkeys",
                               {"credential": dev.create(opts, c.origin)})[0], 200)
        d = self.client(host=HOST, https=True)
        status, opts = d.api("POST", "/api/passkey/login/options")
        self.assertEqual(status, 200, opts)
        status, r = d.api("POST", "/api/passkey/login", {"credential": dev.get(opts, d.origin)})
        self.assertEqual((status, r.get("ok")), (200, True))
        self.assertEqual(d.api("GET", "/api/me")[0], 200)

    def test_admin_sees_which_proxy_to_trust(self) -> None:
        c = self.signed_in(host=HOST, https=True)
        self.assertEqual(c.api("GET", "/api/me")[1]["untrusted_proxy"], "127.0.0.1")

    def test_forged_origin_cannot_borrow_a_passkey(self) -> None:
        c = self.signed_in(host=HOST, https=True)
        dev = FakeAuthenticator()
        _, opts = c.api("POST", "/api/account/passkeys/options", {"name": "Phone", "password": "changeme"})
        c.api("POST", "/api/account/passkeys", {"credential": dev.create(opts, c.origin)})
        # An attacker talking to Dubarr directly claims another host; the passkey was made for HOST.
        evil = self.client(host="evil.example", https=True)
        status, opts = evil.api("POST", "/api/passkey/login/options")
        self.assertEqual(status, 200)
        status, r = evil.api("POST", "/api/passkey/login", {"credential": dev.get(opts, evil.origin)})
        self.assertEqual(status, 400)
        # Origin that doesn't match the host is blocked outright.
        status, _, _ = evil.request("POST", "/api/passkey/login/options", json_body={},
                                    origin=f"https://{HOST}")
        self.assertEqual(status, 403)


class TrustedProxyTests(ServerCase):
    def test_no_warning_when_trusted(self) -> None:
        c = self.signed_in(host=PUBLIC_HOST, https=True)
        self.assertIsNone(c.api("GET", "/api/me")[1]["untrusted_proxy"])

    def test_no_warning_without_a_proxy(self) -> None:
        c = self.signed_in()
        self.assertIsNone(c.api("GET", "/api/me")[1]["untrusted_proxy"])
