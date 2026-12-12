# Changelog

Install once with the `dubarr-compose.yaml` from any release page. It follows the `latest` image, so to update you just redeploy (pull) the stack in Dockhand.

## v0.2.2 - 2026-12-11

- **Fix: passkeys behind Nginx Proxy Manager** (or any reverse proxy). Dubarr refused passkeys with "Passkeys only work over HTTPS" unless the proxy was listed in `TRUSTED_PROXIES` or `PUBLIC_URL` was set. It now takes the HTTPS address from the browser itself, so passkeys work behind any HTTPS proxy.
- New admin warning when Dubarr is behind a reverse proxy that isn't in `TRUSTED_PROXIES`. It names the proxy's IP to put there. Until you set it, Dubarr sees every visitor as the proxy, so a few wrong passwords from anyone lock everyone out, and sign-in cookies aren't marked Secure.

To update: redeploy the stack in Dockhand.

## v0.2.1 - 2026-12-11

- The Dockhand compose file now follows the `latest` image and pulls on every deploy, so updating is just a redeploy in Dockhand. No more pasting a new file for each release.
- **One last paste:** if you installed from an earlier release's file (it was pinned to that version), paste this release's `dubarr-compose.yaml` over it once and redeploy. After that, redeploying always gets the newest release.
- To stay on a specific version, set `DUBARR_VERSION` (for example `0.2.1`) as a stack variable.

## v0.2.0 - 2026-12-11

Users. Still no Sonarr connection; that's next.

- Change your own username under Account (asks for your password).
- New **Users** tab for admins: add users with a temporary password (they pick their own at first sign-in), rename them, choose Admin or Viewer, reset someone's sign-in, or remove them.
- **Viewers** can look but not change anything, and don't see the security log. Admins can do everything.
- **Reset sign-in** is for someone who's locked out: it sets a temporary password, turns off their two-factor, removes their passkeys and signs them out.
- Dubarr won't let you remove or demote the last admin.
- Usernames ignore case when signing in.
- `FORCE_PASSWORD_RESET` now finds your admin even after you've renamed it.

To upgrade, paste this release's `dubarr-compose.yaml` over the old one and redeploy. Your account, passkeys and settings carry over.

## v0.1.0 - 2026-12-11

First deployable build. It doesn't talk to Sonarr yet; deploy it to try sign-in, passkeys and Caddy on your own setup.

- Sign-in page, sessions that time out after 2 idle hours, and "sign out all other sessions".
- Two-factor codes from any authenticator app (optional).
- Passkeys: add them under Account, then "Sign in with a passkey" with no password or code. Needs Dubarr's HTTPS address (through Caddy) and `PUBLIC_URL` set to it.
- Lockouts after repeated wrong attempts, and a security log.
- Secrets (Sonarr API key, Discord webhook, two-factor key) encrypted in the database.
- Runs as a locked-down container: user 10001, read-only files, only `/data` writable.

What to check after deploying:
1. Sign in as `admin` with your `WEB_PASSWORD`, then change the password under Account.
2. Through Caddy, add a passkey on your phone, sign out, and sign back in with it.
3. In the security log, sign-ins should show your device's IP, not Caddy's. If they show Caddy's, set `TRUSTED_PROXIES` to Caddy's IP.
