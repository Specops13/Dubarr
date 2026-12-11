# Dubarr

Self-hosted web app that watches the Sonarr anime series you pick, finds episode files with no English audio, and gets Sonarr to grab a dual-audio or English-dub release to replace them. See [SPEC.md](SPEC.md) for the full design.

**Status:** under construction. Done so far: the app skeleton, database and settings; sign-in and security. Next: the Sonarr connection.

## Install in Dockhand

1. In Dockhand, go to **Stacks > From Git** and add the repository `https://github.com/Specops13/Dubarr`, branch `main`, compose file `compose.yaml`.
2. Add stack variables (they override the defaults in `compose.yaml`; nothing secret lives in the repo):
   - `WEB_PASSWORD`: your first admin password (only used the very first time; change it in the app afterwards).
   - `PUBLIC_URL`: your HTTPS address, for example `https://dubarr.example.com` (needed for passkeys).
   - `TRUSTED_PROXIES`: Caddy's IP, if you reach Dubarr through Caddy.
   - Optional: `SONARR_URL`, `SONARR_API_KEY` (both can be set in the app later), `TZ` (default `America/New_York`), `DUBARR_PORT` (default `8191`).
3. Deploy. Dockhand builds the image from the repo (Python on Alpine, no registry) and starts it. Open `http://<docker-host>:8191` and sign in as `admin`.
4. To update, sync or redeploy the stack; it rebuilds from the latest `main`. Your data lives in the `dubarr_data` volume and survives redeploys.

The container runs as user 10001 with a read-only filesystem, no Linux capabilities, and `/data` as its only writable folder.

Behind Caddy:

```
dubarr.example.com {
    reverse_proxy <docker-host>:8191
}
```

## Signing in

- The first start creates the admin from `WEB_USER` / `WEB_PASSWORD` (default `admin` / `changeme`). While the default password is in use, a banner asks you to change it.
- **Two-factor codes** (optional): Account > Two-factor codes > Set up, then scan the QR code with any authenticator app.
- **Passkeys** (optional): Account > Passkeys > Add passkey. Then use "Sign in with a passkey" on the sign-in page; no password or code is needed. Passkeys only work over **HTTPS** on a host name (for example through Caddy), and only at the address you added them on. Set `PUBLIC_URL` to that address.
- Five wrong attempts from one address lock it out for 5 minutes, doubling each time up to an hour.
- Lost access? Set `FORCE_PASSWORD_RESET: "some-new-password"` and redeploy. That resets the admin password, turns off two-factor, removes passkeys and signs everyone out. Remove the variable again afterwards, or it resets on every start.
- Behind Caddy, put Caddy's IP in `TRUSTED_PROXIES` so lockouts see the real client address and cookies are marked Secure.
- Secrets (Sonarr API key, Discord webhook, two-factor key) are encrypted in the database with a key in `/data/secret.key`, or `DUBARR_SECRET_KEY` if you set it. They are never sent back to the browser.

## Development

Python 3.12+ standard library only, no dependencies.

```sh
DATA_DIR=./data python3 app.py           # http://127.0.0.1:8191, sign in as admin / changeme
python3 -m unittest discover -s tests -v # run the tests
```

Passkeys can be tried locally at `http://localhost:8191` (browsers allow `localhost` without HTTPS).
