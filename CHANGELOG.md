# Changelog

Install once with the `dubarr-compose.yaml` from any release page. It follows the `latest` image, so to update you just redeploy (pull) the stack in Dockhand.

## v0.8.2 - 2026-12-12

- **Fix: grabbing a release Sonarr lists as "Unknown Series" failed.** Some dual-audio releases use a title Sonarr can't match to the show, so Sonarr didn't know which series or episode the grab was for and refused it. Dubarr now always tells Sonarr the series, and the episode for single-episode releases, the same way Sonarr's own interactive search does when you pick the series by hand. The Grab anyway preview for these releases reminds you to check the title really is the right show.
  - A find that already failed can be sent again with **Grab anyway**.
- **Fix:** when Sonarr refused a request with a 404 and its own reason (for example "release not in cache"), Dubarr showed "check the URL" instead. It now shows Sonarr's reason, and keeps the URL hint for a real wrong address.
- **Fix:** an approved find older than 25 minutes is searched again before grabbing (was 30). Sonarr forgets search results after 30 minutes, so a grab at the edge could fail.

To update: redeploy the stack in Dockhand.

## v0.8.1 - 2026-12-12

- **Fix: the dub format Dubarr creates in Sonarr was too strict.** It held two kinds of condition (an English language label and a dub title), and Sonarr only applies a format when a release meets one condition of *each* kind. So a release titled `DUAL` that Sonarr labels Japanese got no score. Dubarr's format now checks only the title against your dub pattern.
  - If you created "Dubarr - English Audio" before this version, undo it under "Changes Dubarr made in Sonarr" and create it again (or delete the "English audio" condition from it in Sonarr).
- **New:** under Settings → Sonarr profile, the chosen dub format shows a note when it would miss real dubs, either because it also needs Sonarr's English label or because its title pattern misses a bare "DUAL".

To update: redeploy the stack in Dockhand.

## v0.8.0 - 2026-12-12

- **Auto-watch** (Settings → Checks and rules, both off by default):
  - **Watch all anime automatically:** ticks every anime in Sonarr (series type Anime, or Japanese original language), including shows you add to Sonarr later.
  - **Watch series with these Sonarr tags:** ticks every series carrying one of the tag names you list (for example `dub`).
  - A series you untick by hand stays unticked. Auto-watch never unticks anything. New auto-ticks are listed in Activity.
- **Fix:** in Settings, the tick boxes under "Set score in profiles" sat far away from their labels.

To update: redeploy the stack in Dockhand.

## v0.7.1 - 2026-12-12

- **Fix: English releases named just "DUAL" were rejected.** Many WEB-DL anime releases (VARYG and others) say only `DUAL` in the title, for example `Show S02E01 1080p WEB-DL DUAL AAC2.0 H 264-VARYG`, and Sonarr often lists only Japanese for them. The built-in dub pattern now also recognises:
  - a bare "DUAL";
  - "Dub" and "Dubbed";
  - language pairs like "JA+EN", "ENG-JPN" and "EN/JA".

  It still refuses "Dual-Subs", "Dual Subtitles", "Multi-Subs" and "Eng Sub". If you saved Settings before, your copy of the old default is upgraded automatically.
- **Fix: anime with absolute numbering.** Dubarr now uses Sonarr's own mapping of each search result to episodes, so releases like "Show - 120" are matched to the right episode instead of being rejected as "doesn't include this episode".
- **New: Search now** on each episode (Series tab → click a show). It searches straight away, ignoring the 7-day wait and the per-check limit.
- **New: Results** on each searched episode shows every release Sonarr returned and Dubarr's verdict: picked, usable with its score, or rejected with the exact reason.
- **New:** Settings → Checks and rules → **Reset to default** for the dub pattern.

If you created the "Dubarr - English Audio" custom format in Sonarr with an earlier version, it uses the old pattern. Undo it in Settings → Sonarr profile and create it again to get the new one.

To update: redeploy the stack in Dockhand.

## v0.7.0 - 2026-12-12

- **Sonarr's own health warnings on the Dashboard:** for example a download client or indexer that's down, or low disk space, with a link to Sonarr's wiki. They're read every 5 minutes and after each check.
- **Episodes Sonarr doesn't monitor are skipped** (new setting, on by default), including whole series that are unmonitored in Sonarr. They show as "Not monitored" and are searched again if you monitor them in Sonarr.
- **Fix:** when the first episode of a season pack waiting for approval got English audio some other way, the pack expired but its other episodes stayed stuck as "pending" and were never searched again. They now go back to being searched.

To update: redeploy the stack in Dockhand.

## v0.6.0 - 2026-12-12

Discord alerts.

- **Settings > Discord alerts:** paste a webhook URL (stored encrypted, never shown again) and an optional mention (`@here`, a role `<@&ID>` or a user `<@ID>`), press **Send test**, and choose which alerts you want.
- **Alerts:**
  - new finds waiting for approval (one message per check, up to 10 lines);
  - grab sent;
  - dub imported, with the audio Sonarr now reports;
  - grab or import failed;
  - Sonarr won't import a dub;
  - Sonarr unreachable or back;
  - a Sonarr profile needs a fix;
  - Dubarr changed Sonarr;
  - a summary after every check (off by default).
- Only your chosen mention can ping anyone; text in release titles never can.
- If `PUBLIC_URL` is set, alerts link straight to the right tab (Pending, History…).
- Alerts never slow down or stop a check. Dubarr retries when Discord asks it to slow down, and logs alerts that still fail to Activity.
- Fixes:
  - the Settings page no longer logs an error when Sonarr isn't set up;
  - a removed webhook or Sonarr API key now counts as removed.

To update: redeploy the stack in Dockhand.

## v0.5.0 - 2026-12-11

Sonarr fixes, so dubs aren't refused as "not an upgrade".

- **Settings > Sonarr profile:**
  - checks each quality profile your watched series use: upgrades on, an English or dual-audio format with a score, and a high enough "upgrade until" score;
  - **Set score in profiles** and **Create dub format** fix what's missing;
  - every change shows a preview first and only happens when you press **Confirm**, and the change log has **Undo**.
- **Dashboard** warns when a profile needs a fix, with a **Fix it** button.
- **Grab anyway** on finds Sonarr rejects, and **Import anyway** on downloads Sonarr won't import (only Dubarr's own). Both show a preview first.
- Watched series always show under "Anime only", and the series filters are remembered.

Not yet: Discord alerts.

To update: redeploy the stack in Dockhand.

## v0.4.1 - 2026-12-11

- **Fix: anime missing from the Series list.** "Anime only" went by Sonarr's series type alone, so anime set to *Standard* in Sonarr (Black Clover, for example) was hidden. It now also includes any series whose original language is Japanese.
- If a search only matches series hidden by "Anime only", the list says so instead of showing nothing.

To update: redeploy the stack in Dockhand.

## v0.4.0 - 2026-12-11

Dubarr now finds the missing dubs and gets Sonarr to grab them. This is the first version that does the real job.

- **Dashboard** (first page): counts, last and next check, warnings, and **Check now** with live progress.
- **How a check works:**
  - Dubarr reads every file of your watched series from Sonarr and sorts each one by audio: English, no English, or unknown.
  - For files with no English it searches your indexers through Sonarr and scores the results:
    - It prefers dual audio (keeps the Japanese track), then an English dub.
    - It refuses "Eng Sub" releases, releases of lower quality than your file, blocked qualities, oversized releases, and torrents with too few seeders.
  - When three or more episodes of one season need a dub, it tries one season pack first.
- **Pending** tab: approval is on by default. Each find shows what it would replace, the release, and why it matched. You can approve, reject (never offered again), or skip the episode. Select several to approve or reject them together, or approve all. If a find is over 30 minutes old, Dubarr searches again first, because Sonarr only grabs from a recent search.
- **History** tab: each grab is followed through Sonarr's queue and history until it's imported, fails, or Sonarr blocks the import (for example "not an upgrade"). Dubarr gives up after 48 hours.
- **No dub yet?** Dubarr tries again after 7 days; after 10 tries the wait doubles, up to 60 days. Failed downloads are retried after a day, with a different release.
- **Series** tab: click a series to see each episode's audio and state, and use Skip, Retry, Check this series or Rescan in Sonarr.
- **Activity** tab: everything Dubarr did.
- **Settings:** checks and rules (approval, schedule, search limits, sizes, seeders, retry timing, dub pattern and more).
- **Schedule:** a daily check at 4 AM local time by default, at most 25 searches per check, 20 seconds apart.

Still to come: Grab anyway and the Sonarr profile fixes (for releases Sonarr rejects as "not an upgrade"), and Discord alerts.

To update: redeploy the stack in Dockhand.

## v0.3.0 - 2026-12-11

Sonarr connection and your watch list. Dubarr reads from Sonarr but doesn't search or grab anything yet.

- **Settings** tab (admins): Sonarr URL and API key, **Test connection** (it tries what you typed before you save), Save. The API key is stored encrypted and never shown again.
- **Series** tab (now the first page): every series from Sonarr with posters, search, "Anime only" and "Watched only" filters, and a **Watch** switch for each series (admins only; viewers can look).
- The list refreshes from Sonarr when you open the tab, at most every 5 minutes, or right away with **Refresh from Sonarr**. If Sonarr is down you still see the last list, with a warning saying why.
- Dubarr retries Sonarr when it's briefly unavailable and explains common problems in plain words: wrong API key, wrong address or URL base, connection refused, no answer.
- Under the hood, Dubarr can only change Sonarr in two ways on its own: grab a release, and ask Sonarr to rescan a series. Any other change (custom formats, quality profiles, manual imports) will need you to confirm a preview first.

Try it: Settings → paste your Sonarr URL (as the Dubarr container can reach it, e.g. `http://<host-ip>:8989`) and API key (Sonarr → Settings → General) → Test connection → Save. Then tick the anime you want dubbed on the Series tab.

To update: redeploy the stack in Dockhand.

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
