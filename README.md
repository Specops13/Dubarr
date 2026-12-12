# Dubarr

Self-hosted web app that watches the Sonarr anime series you pick, finds episode files with no English audio, and gets Sonarr to grab a dual-audio or English-dub release to replace them. See [SPEC.md](SPEC.md) for the full design.

**Status:** feature-complete for the first version: sign-in, passkeys, users, the Sonarr connection, finding files with no English audio, picking and grabbing dubs with an approval queue, tracking imports, Sonarr profile fixes with preview and Undo, and Discord alerts.

## Install in Dockhand

1. Open the [latest release](https://github.com/Specops13/Dubarr/releases/latest) and download **dubarr-compose.yaml**.
2. In Dockhand, create a stack and paste the whole file in.
3. Set `WEB_PASSWORD` (your first admin password; change it in the app afterwards). If you use Caddy, also set `PUBLIC_URL` (your HTTPS address, needed for passkeys) and `TRUSTED_PROXIES` (Caddy's IP). You can edit the file or use Dockhand stack variables.
4. Deploy, open `http://<docker-host>:8191` and sign in as `admin`.

To update, redeploy (pull) the stack in Dockhand: the file follows the `latest` image and pulls on every deploy. Your data lives in the `dubarr_data` volume and is kept. To stay on one version, set `DUBARR_VERSION` (for example `0.2.1`).

Other optional settings: `SONARR_URL` and `SONARR_API_KEY` (both can be set in the app), `TZ` (default `America/New_York`), `DUBARR_PORT` (default `8191`).

The container runs as user 10001 with a read-only filesystem, no Linux capabilities, and `/data` as its only writable folder.

Behind a reverse proxy (Caddy, Nginx Proxy Manager, ...): point it at `http://<docker-host>:8191`, then set `TRUSTED_PROXIES` to the proxy's IP as Dubarr sees it. If you're not sure which IP that is, sign in as an admin through the proxy: a banner names it. Passkeys work through any HTTPS proxy.

Caddy:

```
dubarr.example.com {
    reverse_proxy <docker-host>:8191
}
```

Nginx Proxy Manager: add a Proxy Host for your domain → scheme `http`, forward host `<docker-host>`, port `8191`, and request an SSL certificate with Force SSL on.

## Signing in

- The first start creates the admin from `WEB_USER` / `WEB_PASSWORD` (default `admin` / `changeme`). While the default password is in use, a banner asks you to change it.
- **Two-factor codes** (optional): Account > Two-factor codes > Set up, then scan the QR code with any authenticator app.
- **Passkeys** (optional): Account > Passkeys > Add passkey. Then use "Sign in with a passkey" on the sign-in page; no password or code is needed. Passkeys only work over **HTTPS** on a host name (through your reverse proxy), and only at the address you added them on.
- **Users:** change your own username under Account. Admins can add users (Admin or Viewer), rename them, reset their sign-in or remove them on the Users tab. Viewers can look but not change anything.
- Five wrong attempts from one address lock it out for 5 minutes, doubling each time up to an hour.
- Lost access? Set `FORCE_PASSWORD_RESET: "some-new-password"` and redeploy. That resets the admin password, turns off two-factor, removes passkeys and signs everyone out. Remove the variable again afterwards, or it resets on every start.
- Behind a reverse proxy, put its IP in `TRUSTED_PROXIES` so lockouts see the real client address and cookies are marked Secure. Admins get a warning naming the IP if it's missing.
- Secrets (Sonarr API key, Discord webhook, two-factor key) are encrypted in the database with a key in `/data/secret.key`, or `DUBARR_SECRET_KEY` if you set it. They are never sent back to the browser.

## Development

Python 3.12+ standard library only, no dependencies.

```sh
DATA_DIR=./data python3 app.py           # http://127.0.0.1:8191, sign in as admin / changeme
python3 -m unittest discover -s tests -v # run the tests
docker compose -f compose.yaml -f compose.build.yaml up -d --build   # build and run the container locally
```

Releasing: add a section to `CHANGELOG.md`, raise `__version__` in `dubarr/__init__.py`, and push to `main`. GitHub Actions runs the tests, tags `vX.Y.Z`, publishes `ghcr.io/specops13/dubarr:X.Y.Z` and `:latest` (amd64 and arm64), checks it starts, and creates the release with `dubarr-compose.yaml` attached.

A fake Sonarr with sample anime is included for trying things without touching your real one:

```sh
python3 tests/fakes/fake_sonarr.py --port 8989    # API key: test
DATA_DIR=./data SONARR_URL=http://127.0.0.1:8989 SONARR_API_KEY=test python3 app.py
```

Passkeys can be tried locally at `http://localhost:8191` (browsers allow `localhost` without HTTPS).
