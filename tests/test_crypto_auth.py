"""Tests for secret encryption, passwords, TOTP, lockouts, client IP, sessions and QR."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from dubarr import auth, crypto, db, qr


class CryptoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = crypto.SecretBox(b"k" * 32)

    def test_round_trip_and_fresh_nonce(self) -> None:
        for text in ("", "a", "https://discord.com/api/webhooks/1/abc", "é" * 100, "x" * 5000):
            sealed = self.box.encrypt(text)
            self.assertTrue(sealed.startswith("v1:"))
            self.assertEqual(self.box.decrypt(sealed), text)
        self.assertNotEqual(self.box.encrypt("same"), self.box.encrypt("same"))
        self.assertNotIn("secret-value", self.box.encrypt("secret-value"))

    def test_tamper_and_wrong_key_refused(self) -> None:
        sealed = self.box.encrypt("api-key-123")
        raw = bytearray(crypto.base64.urlsafe_b64decode(sealed[3:]))
        for i in (0, 20, len(raw) - 1):
            bad = bytearray(raw)
            bad[i] ^= 1
            with self.assertRaises(crypto.DecryptError):
                self.box.decrypt("v1:" + crypto.base64.urlsafe_b64encode(bytes(bad)).decode())
        with self.assertRaises(crypto.DecryptError):
            crypto.SecretBox(b"j" * 32).decrypt(sealed)
        for junk in ("", "v2:abc", "v1:!!!", "v1:" + "A" * 10):
            with self.assertRaises(crypto.DecryptError):
                self.box.decrypt(junk)

    def test_hkdf_rfc5869_case1(self) -> None:
        ikm = bytes.fromhex("0b" * 22)
        salt = bytes.fromhex("000102030405060708090a0b0c")
        info = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9")
        okm = crypto.hkdf_sha256(ikm, info, 42, salt)
        self.assertEqual(okm.hex(), "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56"
                                    "ecc4c5bf34007208d5b887185865")

    def test_key_file_created_mode_600_and_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            k1 = crypto.load_master_key(tmp)
            path = os.path.join(tmp, crypto.KEY_FILE)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(crypto.load_master_key(tmp), k1)
            env = crypto.load_master_key(tmp, "my env secret")
            self.assertNotEqual(env, k1)
            self.assertEqual(len(env), 32)


class PasswordTests(unittest.TestCase):
    def test_default_strength(self) -> None:
        self.assertEqual(auth.PBKDF2_ITERATIONS, 600_000)
        stored = auth.hash_password("correct horse", iterations=1000)
        name, it, salt, digest = stored.split("$")
        self.assertEqual((name, it, len(salt)), ("pbkdf2_sha256", "1000", 32))
        self.assertEqual(auth.verify_password("correct horse", stored), (True, True))
        self.assertEqual(auth.verify_password("wrong", stored), (False, False))
        self.assertEqual(auth.verify_password("x", None), (False, False))
        self.assertEqual(auth.verify_password("x", "garbage"), (False, False))

    def test_password_rules(self) -> None:
        self.assertIsNotNone(auth.password_problem("short"))
        self.assertIsNotNone(auth.password_problem("changeme"))
        self.assertIsNotNone(auth.password_problem("same-password", "same-password"))
        self.assertIsNone(auth.password_problem("a-long-enough-one", "old-password"))


class TotpTests(unittest.TestCase):
    # RFC 6238 appendix B, SHA-1 secret "12345678901234567890"
    SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

    def test_rfc_vectors(self) -> None:
        for t, code in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"),
                        (2000000000, "279037")):
            self.assertEqual(auth.totp_at(self.SECRET, t // 30), code)

    def test_window_and_replay(self) -> None:
        now = 1_800_000_015.0
        step = int(now // 30)
        for delta in (-1, 0, 1):
            code = auth.totp_at(self.SECRET, step + delta)
            self.assertEqual(auth.totp_check(self.SECRET, code, 0, now), step + delta)
        self.assertEqual(auth.totp_check(self.SECRET, auth.totp_at(self.SECRET, step + 2), 0, now), 0)
        code = auth.totp_at(self.SECRET, step)
        self.assertEqual(auth.totp_check(self.SECRET, code, step, now), 0)   # used already
        self.assertEqual(auth.totp_check(self.SECRET, code[:3] + " " + code[3:], 0, now), step)
        self.assertEqual(auth.totp_check(self.SECRET, "12345", 0, now), 0)
        self.assertEqual(auth.totp_check("", code, 0, now), 0)

    def test_uri_and_qr(self) -> None:
        secret = auth.new_totp_secret()
        self.assertEqual(len(secret), 32)
        uri = auth.otpauth_uri(secret, "admin")
        self.assertTrue(uri.startswith("otpauth://totp/Dubarr%3Aadmin?secret=" + secret))
        svg = qr.qr_svg(uri)
        self.assertTrue(svg.startswith("<svg") and "path" in svg)
        size = len(qr.qr_matrix(uri))
        self.assertEqual((size - 17) % 4, 0)
        with self.assertRaises(ValueError):
            qr.qr_matrix("x" * 400)


class LimiterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1000.0
        self.lim = auth.Limiter(clock=lambda: self.now, brake_delay=0)

    def test_lock_doubles_up_to_an_hour(self) -> None:
        expected = [300, 600, 1200, 2400, 3600, 3600]
        for lock in expected:
            for i in range(4):
                self.assertEqual(self.lim.fail("1.2.3.4"), 0)
            self.assertEqual(self.lim.fail("1.2.3.4"), lock)
            self.assertAlmostEqual(self.lim.locked_for("1.2.3.4"), lock)
            self.now += lock + 1
            self.assertEqual(self.lim.locked_for("1.2.3.4"), 0)
        self.assertEqual(self.lim.locked_for("5.6.7.8"), 0)

    def test_success_clears(self) -> None:
        for _ in range(4):
            self.lim.fail("ip")
        self.lim.success("ip")
        for _ in range(4):
            self.assertEqual(self.lim.fail("ip"), 0)

    def test_global_brake(self) -> None:
        for i in range(50):
            self.lim.fail(f"10.0.{i}.1")
        self.assertFalse(self.lim.braking())
        self.lim.fail("10.9.9.9")
        self.assertTrue(self.lim.braking())
        self.now += 601
        self.assertFalse(self.lim.braking())


class ClientIpTests(unittest.TestCase):
    def test_forwarded_only_from_trusted(self) -> None:
        nets = auth.parse_trusted(["10.0.0.5", "172.16.0.0/12", "bad-entry"])
        self.assertEqual(len(nets), 2)
        self.assertEqual(auth.client_ip("203.0.113.9", "1.1.1.1", nets), "203.0.113.9")
        self.assertEqual(auth.client_ip("10.0.0.5", "198.51.100.7", nets), "198.51.100.7")
        # A client can't fake its IP by sending its own X-Forwarded-For through Caddy.
        self.assertEqual(auth.client_ip("10.0.0.5", "6.6.6.6, 198.51.100.7", nets), "198.51.100.7")
        self.assertEqual(auth.client_ip("10.0.0.5", "198.51.100.7, 172.17.0.2", nets), "198.51.100.7")
        self.assertEqual(auth.client_ip("10.0.0.5", None, nets), "10.0.0.5")
        self.assertEqual(auth.client_ip("::ffff:10.0.0.5", "8.8.8.8", nets), "8.8.8.8")
        self.assertEqual(auth.client_ip("10.0.0.5", "8.8.8.8", []), "10.0.0.5")


class SessionAndUserTests(unittest.TestCase):
    def setUp(self) -> None:
        auth.PBKDF2_ITERATIONS, self._it = 1000, auth.PBKDF2_ITERATIONS
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self.tmp.name, "t.db"))
        db.migrate(self.conn)

    def tearDown(self) -> None:
        auth.PBKDF2_ITERATIONS = self._it
        self.conn.close()
        self.tmp.cleanup()

    def test_ensure_admin_and_banner(self) -> None:
        user = auth.ensure_admin(self.conn, "admin", "changeme")
        self.assertEqual(user["must_change_pw"], 1)
        again = auth.ensure_admin(self.conn, "other", "ignored-now")
        self.assertEqual((again["id"], again["username"]), (user["id"], "admin"))
        auth.set_password(self.conn, user["id"], "a-better-password")
        self.assertEqual(auth.get_user(self.conn, user["id"])["must_change_pw"], 0)

    def test_strong_first_password_has_no_banner(self) -> None:
        self.assertEqual(auth.ensure_admin(self.conn, "admin", "long-random-pass")["must_change_pw"], 0)

    def test_force_reset(self) -> None:
        user = auth.ensure_admin(self.conn, "admin", "long-random-pass")
        self.conn.execute("UPDATE users SET totp_secret_enc = 'x' WHERE id = ?", (user["id"],))
        auth.create_session(self.conn, user["id"], "1.1.1.1", "ua")
        auth.add_passkey(self.conn, user["id"], "k", "rp", "cid", "pk", -7, 0, [], False)
        user = auth.ensure_admin(self.conn, "admin", "ignored", force_reset="reset-password-1")
        self.assertIsNone(user["totp_secret_enc"])
        self.assertEqual(user["must_change_pw"], 1)
        self.assertTrue(auth.verify_password("reset-password-1", user["pw_hash"])[0])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM passkeys").fetchone()[0], 0)

    def test_session_limits(self) -> None:
        user = auth.ensure_admin(self.conn, "admin", "changeme")
        token = auth.create_session(self.conn, user["id"], "1.1.1.1", "ua")
        stored = self.conn.execute("SELECT token_hash FROM sessions").fetchone()[0]
        self.assertNotEqual(stored, token)
        self.assertEqual(stored, auth.token_hash(token))
        now = datetime.now(timezone.utc)
        self.assertIsNotNone(auth.get_session(self.conn, token, now=now))
        self.assertIsNone(auth.get_session(self.conn, token, step=auth.STEP_PENDING_2FA, now=now))
        self.assertIsNone(auth.get_session(self.conn, "not-a-token", now=now))
        # Idle 2 hours: gone.
        self.assertIsNone(auth.get_session(self.conn, token, now=now + timedelta(hours=2, minutes=1)))
        # Active but older than 7 days: gone.
        token = auth.create_session(self.conn, user["id"], "1.1.1.1", "ua")
        for day in range(1, 7):
            self.conn.execute("UPDATE sessions SET last_seen_at = ?",
                              ((now + timedelta(days=day) - timedelta(hours=1)).isoformat(),))
            self.assertIsNotNone(auth.get_session(self.conn, token, now=now + timedelta(days=day)))
        self.conn.execute("UPDATE sessions SET last_seen_at = ?",
                          ((now + timedelta(days=7)).isoformat(),))
        self.assertIsNone(auth.get_session(self.conn, token, now=now + timedelta(days=7, hours=1)))

    def test_pending_session_expires_in_5_minutes(self) -> None:
        user = auth.ensure_admin(self.conn, "admin", "changeme")
        token = auth.create_session(self.conn, user["id"], "ip", "ua", step=auth.STEP_PENDING_2FA)
        now = datetime.now(timezone.utc)
        self.assertIsNone(auth.get_session(self.conn, token, now=now))  # not a full session
        self.assertIsNotNone(auth.get_session(self.conn, token, step=1, now=now))
        self.assertIsNone(auth.get_session(self.conn, token, step=1, now=now + timedelta(minutes=6)))

    def test_revoke_others_and_prune(self) -> None:
        user = auth.ensure_admin(self.conn, "admin", "changeme")
        keep = auth.create_session(self.conn, user["id"], "a", "ua")
        for _ in range(3):
            auth.create_session(self.conn, user["id"], "b", "ua")
        keep_id = auth.get_session(self.conn, keep)["id"]
        self.assertEqual(auth.revoke_other_sessions(self.conn, user["id"], keep_id), 3)
        self.assertEqual(len(auth.list_sessions(self.conn, user["id"])), 1)
        later = datetime.now(timezone.utc) + timedelta(hours=3)
        self.assertEqual(auth.prune_sessions(self.conn, later), 1)

    def test_pending_store_single_use_and_expiry(self) -> None:
        now = [0.0]
        store = auth.PendingStore(ttl=10, clock=lambda: now[0])
        store.put("k", "v")
        self.assertEqual(store.peek("k"), "v")
        self.assertEqual(store.pop("k"), "v")
        self.assertIsNone(store.pop("k"))
        store.put("k2", "v")
        now[0] = 11
        self.assertIsNone(store.pop("k2"))


if __name__ == "__main__":
    unittest.main()
