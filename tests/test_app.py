"""Phase 1 tests: config loading, startup and /healthz (R-100)."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import app
from dubarr import db
from dubarr.web import SECURITY_HEADERS


class ConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        cfg = app.load_config({})
        self.assertEqual((cfg.port, cfg.data_dir, cfg.tz, cfg.web_user),
                         (8191, "/data", "America/New_York", "admin"))
        self.assertTrue(cfg.login_enabled)
        self.assertEqual(cfg.db_path, "/data/dubarr.db")

    def test_parsing(self) -> None:
        cfg = app.load_config({
            "PORT": "9000", "SONARR_URL": "http://sonarr:8989/",
            "TRUSTED_PROXIES": "10.0.0.1, 10.0.0.2", "LOGIN_ENABLED": "false",
            "LOG_LEVEL": "debug",
        })
        self.assertEqual(cfg.port, 9000)
        self.assertEqual(cfg.sonarr_url, "http://sonarr:8989")
        self.assertEqual(cfg.trusted_proxies, ("10.0.0.1", "10.0.0.2"))
        self.assertFalse(cfg.login_enabled)
        self.assertEqual(cfg.log_level, "DEBUG")

    def test_bad_values_refused(self) -> None:
        for env in ({"PORT": "abc"}, {"PORT": "70000"}, {"LOGIN_ENABLED": "sure"},
                    {"LOG_LEVEL": "loud"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                app.load_config(env)

    def test_secrets_not_in_repr(self) -> None:
        cfg = app.load_config({"SONARR_API_KEY": "topsecret", "DUBARR_SECRET_KEY": "k"})
        self.assertNotIn("topsecret", repr(cfg))


class ServerTests(unittest.TestCase):
    """Start the real app on a free port with a temp data dir."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        data_dir = os.path.join(self.tmp.name, "data")
        cfg = app.load_config({"DATA_DIR": data_dir, "PORT": "8191", "HOST": "127.0.0.1",
                               "SONARR_URL": "http://127.0.0.1:8989"})
        # Port 0 lets the OS pick a free port.
        cfg = app.Config(**{**cfg.__dict__, "port": 0})
        self.server, self.ctx = app.create_app(cfg)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.cfg = cfg

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.ctx.conn.close()
        self.tmp.cleanup()

    def test_database_created(self) -> None:
        self.assertTrue(os.path.exists(self.cfg.db_path))
        self.assertEqual(db.schema_version(self.ctx.conn), db.MIGRATIONS[-1][0])

    def test_sonarr_url_seeded_once(self) -> None:
        self.assertEqual(self.ctx.settings.get("sonarr_url"), "http://127.0.0.1:8989")
        self.ctx.settings.set("sonarr_url", "http://other:8989")
        app.seed_settings(self.cfg, self.ctx.settings)
        self.assertEqual(self.ctx.settings.get("sonarr_url"), "http://other:8989")

    def test_healthz(self) -> None:
        with urllib.request.urlopen(self.base + "/healthz", timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"ok")
            for name, value in SECURITY_HEADERS.items():
                self.assertEqual(resp.headers[name], value)

    def test_unknown_path_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self.base + "/nope", timeout=3)
        self.assertEqual(ctx.exception.code, 404)
        self.assertIn("Content-Security-Policy", ctx.exception.headers)


if __name__ == "__main__":
    unittest.main()
