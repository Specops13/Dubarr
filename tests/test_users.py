"""User management: rename yourself, add users, roles, reset sign-in, remove."""

from __future__ import annotations

from dubarr import auth
from test_web import Client, ServerCase


class UserTests(ServerCase):
    def admin(self) -> Client:
        return self.signed_in()

    def add(self, c: Client, name: str, role: str = "viewer", pw: str = "temp-password-1") -> int:
        status, r = c.api("POST", "/api/users", {"username": name, "password": pw, "role": role})
        self.assertEqual(status, 200, r)
        return next(u["id"] for u in c.api("GET", "/api/users")[1]["users"] if u["username"] == name)

    def test_rename_yourself(self) -> None:
        c = self.admin()
        self.assertEqual(c.api("POST", "/api/account/username",
                               {"username": "dylan", "password": "wrong"})[0], 400)
        status, r = c.api("POST", "/api/account/username", {"username": "bad name!", "password": "changeme"})
        self.assertIn("Usernames are", r["error"])
        status, r = c.api("POST", "/api/account/username", {"username": "dylan", "password": "changeme"})
        self.assertEqual((status, r["message"]), (200, "Username changed to dylan"))
        self.assertEqual(c.api("GET", "/api/me")[1]["username"], "dylan")   # session kept
        self.assertEqual(self.client().login("admin")[1], "/login?e=bad")
        self.assertEqual(self.client().login("DYLAN")[1], "/")              # case doesn't matter
        self.assertTrue(any("admin renamed themselves to dylan" in m for m in self.security_log()))

    def test_add_user_must_change_password(self) -> None:
        c = self.admin()
        self.add(c, "sam")
        self.assertIn("already taken", c.api("POST", "/api/users",
                      {"username": "SAM", "password": "temp-password-1", "role": "viewer"})[1]["error"])
        self.assertIn("10 characters", c.api("POST", "/api/users",
                      {"username": "kim", "password": "short", "role": "viewer"})[1]["error"])
        self.assertEqual(c.api("POST", "/api/users",
                               {"username": "kim", "password": "temp-password-1", "role": "boss"})[0], 400)
        s = self.client()
        self.assertEqual(s.login("sam", "temp-password-1"), (303, "/"))
        me = s.api("GET", "/api/me")[1]
        self.assertEqual((me["username"], me["role"], me["must_change_password"]), ("sam", "viewer", True))
        s.api("POST", "/api/account/password", {"current": "temp-password-1", "new": "sams-own-password"})
        self.assertFalse(s.api("GET", "/api/me")[1]["must_change_password"])

    def test_viewer_cannot_manage(self) -> None:
        c = self.admin()
        uid = self.add(c, "viewer1")
        v = self.client()
        v.login("viewer1", "temp-password-1")
        self.assertEqual(v.api("GET", "/api/users")[0], 403)
        self.assertEqual(v.api("POST", "/api/users", {"username": "x", "password": "temp-password-1"})[0], 403)
        self.assertEqual(v.api("POST", f"/api/users/{uid}", {"role": "admin"})[0], 403)
        self.assertEqual(v.api("GET", "/api/activity?kind=security")[0], 403)
        status, r = v.api("GET", "/api/activity")
        self.assertTrue(all(a["kind"] != "security" for a in r["activity"]))
        # Their own account still works.
        self.assertEqual(v.api("POST", "/api/account/username",
                               {"username": "viewer2", "password": "temp-password-1"})[0], 200)
        self.assertEqual(v.api("GET", "/api/account/sessions")[0], 200)

    def test_roles_and_last_admin(self) -> None:
        c = self.admin()
        me = c.api("GET", "/api/me")[1]["id"]
        self.assertIn("at least one admin", c.api("POST", f"/api/users/{me}", {"role": "viewer"})[1]["error"])
        uid = self.add(c, "second", role="viewer")
        self.assertEqual(c.api("POST", f"/api/users/{uid}", {"role": "admin"})[1]["message"], "Saved")
        second = self.client()
        second.login("second", "temp-password-1")
        self.assertEqual(second.api("GET", "/api/users")[0], 200)     # now an admin
        # With two admins, one may step down.
        self.assertEqual(c.api("POST", f"/api/users/{me}", {"role": "viewer"})[1]["message"], "Saved")
        self.assertEqual(c.api("GET", "/api/users")[0], 403)
        # Now second is the only admin and can't step down.
        self.assertIn("at least one admin",
                      second.api("POST", f"/api/users/{uid}", {"role": "viewer"})[1]["error"])

    def test_rename_other_and_reset_and_remove(self) -> None:
        c = self.admin()
        uid = self.add(c, "kid")
        k = self.client()
        k.login("kid", "temp-password-1")
        self.ctx.conn.execute("UPDATE users SET totp_secret_enc = 'x' WHERE id = ?", (uid,))
        auth.add_passkey(self.ctx.conn, uid, "phone", "rp", "cid1", "pk", -7, 0, [], False)
        self.assertIn("already taken", c.api("POST", f"/api/users/{uid}", {"username": "Admin"})[1]["error"])
        self.assertEqual(c.api("POST", f"/api/users/{uid}", {"username": "teen"})[1]["message"], "Saved")
        self.assertEqual(k.api("GET", "/api/me")[1]["username"], "teen")

        self.assertEqual(c.api("POST", f"/api/users/{uid}/reset", {"password": "short"})[0], 400)
        status, r = c.api("POST", f"/api/users/{uid}/reset", {"password": "fresh-temp-pass"})
        self.assertEqual(status, 200)
        self.assertEqual(k.api("GET", "/api/me")[0], 401)               # signed out
        row = self.ctx.conn.execute("SELECT totp_secret_enc, must_change_pw FROM users WHERE id = ?",
                                    (uid,)).fetchone()
        self.assertEqual((row[0], row[1]), (None, 1))
        self.assertEqual(self.ctx.conn.execute("SELECT COUNT(*) FROM passkeys").fetchone()[0], 0)
        self.assertEqual(self.client().login("teen", "fresh-temp-pass")[1], "/")

        me = c.api("GET", "/api/me")[1]["id"]
        self.assertIn("can't remove yourself", c.api("POST", f"/api/users/{me}/delete")[1]["error"])
        self.assertEqual(c.api("POST", f"/api/users/{uid}/delete")[1]["message"], "Removed teen")
        self.assertEqual(self.client().login("teen", "fresh-temp-pass")[1], "/login?e=bad")
        self.assertEqual(self.ctx.conn.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ?",
                                               (uid,)).fetchone()[0], 0)
        self.assertEqual(c.api("POST", "/api/users/9999/delete")[0], 404)
        log = self.security_log()
        for text in ("added viewer 'kid'", "renamed 'kid' to 'teen'", "reset sign-in for 'teen'",
                     "removed user 'teen'"):
            self.assertTrue(any(text in m for m in log), text)


class RenamedAdminResetTests(ServerCase):
    """FORCE_PASSWORD_RESET still finds the admin after a rename."""

    def test_force_reset_after_rename(self) -> None:
        c = self.signed_in()
        c.api("POST", "/api/account/username", {"username": "dylan", "password": "changeme"})
        vid = UserTests.add(self, c, "viewer9")
        self.ctx.conn.execute("UPDATE users SET role = 'viewer' WHERE id = ?", (vid,))
        user = auth.ensure_admin(self.ctx.conn, "admin", "x", force_reset="emergency-pass-2")
        self.assertEqual((user["username"], user["role"]), ("dylan", "admin"))
        self.assertEqual(self.client().login("dylan", "emergency-pass-2")[1], "/")
