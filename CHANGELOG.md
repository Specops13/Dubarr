# Changelog

Each release has a `dubarr-compose.yaml` on its GitHub release page: paste it into a Dockhand stack and deploy.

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
