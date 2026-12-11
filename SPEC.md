# Dubarr: anime dub upgrader (SPEC.md)

Spec date: 2026-12-11. Owner: Dylan.

Dubarr is a self-hosted web app that watches the Sonarr anime series you tick, finds episode files with no English audio, and gets Sonarr to grab a dual-audio or English-dub release so Sonarr replaces the file. v1 does the English dub rule only, and it acts automatically rather than producing a report. "Dubarr" is a working name.

To build it with Claude Code: put the SPEC.md copy of this doc at the repo root, copy section 12's CLAUDE.md block into the repo, then build one phase per session from section 13. Requirement IDs (R-xx) are the acceptance checklist.

## 1. Goal and scope

Goal: every episode of a watched series ends up with an English audio track, with no manual searching.

In scope for v1:

- A web GUI that lists your Sonarr series; you tick which ones to watch. The watch list lives in Dubarr's own database, not in Sonarr tags.
- For each watched series, read every episode file's audio languages from Sonarr and find files with no English audio.
- Search Sonarr's indexers for each such episode, pick a dual-audio or English-dub release, and tell Sonarr to grab it. Sonarr downloads and imports it, replacing the old file.
- Runs once per day by default (interval adjustable) plus a Check now button.
- Approval mode, on by default: finds wait in a Pending queue until approved. With approval off, Dubarr grabs automatically.
- Controls that fix Sonarr's upgrade rules from inside the app, so Sonarr accepts a same-quality dub as an upgrade, plus Grab anyway and Import anyway for single releases (section 5.4).
- Discord webhook notifications.
- A login page matching SwitchLog and UpdateWatch.
- Deployed as one Docker Compose stack in Dockhand.

Out of scope for v1 (section 14): quality upgrades, Radarr, Authentik SSO. (Multiple users with admin and viewer roles were added on 2026-12-11; see R-92.)

Hard rules:

- R-01 Dubarr never deletes, renames or edits files or series in Sonarr on its own. Its automatic write calls are only `POST /api/v3/release` (grab) and `POST /api/v3/command` for `RescanSeries`. Every other Sonarr write (custom formats, quality profiles, manual import) happens only when you press a button and confirm a preview of the exact change (section 5.4). Acceptance: a code search shows every other write call sits behind a confirmed action, and no PUT or DELETE runs from the scheduler.
- R-02 Dubarr never talks to indexers or download clients directly; everything goes through Sonarr.
- R-03 Python standard library only, no pip packages, same as UpdateWatch and SwitchLog.

## 2. Architecture and stack

One Python process, stdlib only, same pattern as UpdateWatch and SwitchLog.

| Part | Choice |
| --- | --- |
| Language | Python 3.14 (runs on 3.12+), standard library only |
| Web server | `http.server.ThreadingHTTPServer`, JSON API + static single-page UI |
| Database | SQLite (`sqlite3`), WAL mode, file at `/data/dubarr.db` |
| Scheduler | One background thread, wakes every 60 s and checks `next_run_at` |
| Sonarr client | `urllib.request`, `X-Api-Key` header, 30 s timeout, 3 retries with backoff |
| Frontend | One HTML page, plain JS and CSS files, no framework, no inline scripts or styles (strict CSP) |
| Container | `python:3.14-alpine`, runs as uid 10001, all capabilities dropped |
| Web port | 8191 (SwitchLog is 8189, UpdateWatch is 8190) |

Flow of one run:

1. Scheduler (or Check now) starts a run and records it in `runs`.
2. For each watched series, `GET /api/v3/episodefile?seriesId=` and `GET /api/v3/episode?seriesId=`.
3. Classify each file's audio (section 5). Files with English audio are marked `english`; files without it become candidates.
4. Skip candidates that are in cooldown, already pending, already grabbed and waiting for import, or skipped by you.
5. For each remaining candidate, up to the per-run search limit, `GET /api/v3/release?episodeId=` and score the results.
6. Best acceptable release: approval on, store as `pending` and notify; approval off, grab with `POST /api/v3/release` and notify.
7. A tracker pass (every scheduler tick) follows grabbed items through Sonarr history and queue until imported or failed.

Module layout:

- `app.py` entry point: config, DB init, starts scheduler thread and HTTP server.
- `dubarr/sonarr.py` Sonarr API client.
- `dubarr/rules.py` audio classification and release scoring (pure functions, fully unit tested).
- `dubarr/engine.py` run logic and grab tracker.
- `dubarr/auth.py` passwords, sessions, lockouts, TOTP, CSRF and origin checks.
- `dubarr/crypto.py` secret encryption at rest.
- `dubarr/notify.py` Discord webhooks.
- `dubarr/db.py` schema, migrations, queries.
- `dubarr/web.py` routes and handlers.
- `dubarr/sonarr_fix.py` the Sonarr profile check, previews, confirmed writes and Undo (section 5.4).

## 3. Data model

SQLite with `PRAGMA journal_mode=WAL` and `foreign_keys=ON`. All times are UTC ISO 8601 strings. A `schema_version` table drives numbered migrations in `db.py`.

| Table | Columns |
| --- | --- |
| `settings` | key TEXT PRIMARY KEY, value TEXT, encrypted 0/1 (keys in section 9) |
| `users` | id, username UNIQUE, pw\_hash, totp\_secret\_enc, totp\_last\_step, must\_change\_pw, created\_at |
| `sessions` | id, user\_id, token\_hash UNIQUE (SHA-256 of cookie token), created\_at, last\_seen\_at, ip, user\_agent |
| `login_attempts` | ip, ts, ok 0/1 |
| `series` | sonarr\_id PK, title, sort\_title, year, series\_type, original\_language, poster\_url, monitored, episode\_file\_count, watched (default 0), watched\_at, last\_checked\_at, english\_files, missing\_english\_files, unknown\_files, removed\_from\_sonarr |
| `episodes` | sonarr\_episode\_id PK, series\_id, season\_number, episode\_number, absolute\_episode\_number, title, episode\_file\_id, file\_relative\_path, file\_size, file\_quality, audio\_languages\_raw, audio\_class, state, last\_searched\_at, next\_search\_after, search\_count, last\_error |
| `finds` | id, episode\_id, series\_id, created\_at, release\_title, guid, indexer\_id, indexer, protocol, size, quality\_name, languages\_json, custom\_format\_score, seeders, score, reason, status, decided\_at, grabbed\_at, download\_id, resolved\_at, error |
| `runs` | id, started\_at, finished\_at, trigger, series\_checked, files\_checked, candidates, searches, finds, grabs, errors, summary |
| `activity` | id, ts, kind, message, series\_id, episode\_id (kept 90 days) |

`sonarr_changes` records every Sonarr write you confirm, so it can be undone: id, ts, user\_id, action (`create_custom_format`, `update_profile`, `undo`, `manual_import`, `grab_anyway`), target\_type, target\_id, summary, before\_json, after\_json, sonarr\_response\_code, undone\_at.

Allowed values:

- `series.series_type`: `anime`, `standard`, `daily` (from Sonarr).
- `episodes.audio_class`: `english`, `no_english`, `unknown`.
- `episodes.state`: `ok`, `candidate`, `searching`, `pending`, `grabbed`, `importing`, `import_blocked`, `upgraded`, `not_found`, `skipped`, `failed`.
- `finds.status`: `pending`, `approved`, `rejected`, `grabbed`, `import_blocked`, `imported`, `failed`, `expired`.
- `runs.trigger`: `schedule`, `manual`.
- `activity.kind`: `run`, `find`, `grab`, `import`, `fail`, `settings`, `security`, `sonarr_change`.

A series that disappears from Sonarr keeps its row with `removed_from_sonarr = 1` and is no longer checked. `finds.reason` says why a release matched, for example "title: Dual Audio".

- R-10 Schema is created on first start and migrated in place on upgrade with no data loss. Acceptance: start with a v1 database, run the app with a later migration, rows survive.

## 4. Sonarr API usage

Base is `{SONARR_URL}/api/v3`, with the header `X-Api-Key: <key>`. Sonarr's own docs say the v3 API covers Sonarr v3 and v4. Every endpoint and field below was checked against Sonarr's published [OpenAPI file](https://raw.githubusercontent.com/Sonarr/Sonarr/main/src/Sonarr.Api.V3/openapi.json) on 2026-12-11.

| Purpose | Call | Fields used |
| --- | --- | --- |
| Connection test | `GET /system/status` | `version`, `appName` |
| Series list | `GET /series` | `id`, `title`, `sortTitle`, `year`, `seriesType`, `originalLanguage`, `monitored`, `images`, `remotePoster`, `statistics.episodeFileCount`, `qualityProfileId` |
| Episode files | `GET /episodefile?seriesId={id}` | `id`, `seasonNumber`, `relativePath`, `size`, `quality`, `languages`, `mediaInfo.audioLanguages`, `mediaInfo.audioStreamCount`, `customFormatScore` |
| Episodes | `GET /episode?seriesId={id}` | `id`, `seasonNumber`, `episodeNumber`, `absoluteEpisodeNumber`, `title`, `episodeFileId`, `hasFile`, `monitored` |
| Episode search | `GET /release?episodeId={id}` | `guid`, `indexerId`, `indexer`, `title`, `languages[].name`, `quality.quality.name`, `qualityWeight`, `size`, `protocol`, `seeders`, `rejected`, `rejections`, `customFormatScore`, `fullSeason`, `episodeNumbers`, `publishDate` |
| Season search | `GET /release?seriesId={id}&seasonNumber={n}` | same as above |
| Grab | `POST /release` with body `{"guid": "...", "indexerId": 12}` | response status |
| Track grab | `GET /history?episodeId={id}&sortKey=date&sortDirection=descending` | `eventType`, `sourceTitle`, `downloadId`, `date`, `data` |
| Track queue | `GET /queue?seriesIds={id}&includeEpisode=true` | `downloadId`, `status`, `trackedDownloadState`, `trackedDownloadStatus`, `statusMessages` |
| Profile check | `GET /qualityprofile/{id}`, `GET /customformat` | `upgradeAllowed`, `cutoffFormatScore`, `formatItems[].score`, custom format names |
| Health | `GET /health` | shown on the dashboard when it has errors |

Calls used only by the Sonarr fix controls (section 5.4). Reads run when you open the page; writes run only after you confirm the preview.

| Purpose | Call | Fields used |
| --- | --- | --- |
| Languages | `GET /language` | `id`, `name` (find English's id; never hard-code it) |
| Custom format templates | `GET /customformat/schema` | `implementation` (`LanguageSpecification`, `ReleaseTitleSpecification`), `fields[].name`, `fields[].value` |
| Create custom format (write) | `POST /customformat` | body `name`, `includeCustomFormatWhenRenaming`, `specifications[]` (`name`, `implementation`, `negate`, `required`, `fields[]`) |
| Remove a format Dubarr created (write, Undo only) | `DELETE /customformat/{id}` | id from `sonarr_changes` |
| Quality profiles | `GET /qualityprofile` | `id`, `name`, `upgradeAllowed`, `cutoffFormatScore`, `minFormatScore`, `minUpgradeFormatScore`, `formatItems[]` (`format`, `name`, `score`) |
| Change a profile (write) | `PUT /qualityprofile/{id}` | the full profile just read, with only `formatItems[].score`, `upgradeAllowed` and `cutoffFormatScore` changed |
| Files waiting in a download | `GET /manualimport?downloadId={id}` | `path`, `series`, `seasonNumber`, `episodes`, `quality`, `languages`, `releaseGroup`, `indexerFlags`, `releaseType`, `rejections` |
| Import anyway (write) | `POST /command` with `{"name": "ManualImport", "importMode": "auto", "files": [...]}` | each file: `path`, `seriesId`, `episodeIds`, `quality`, `languages`, `releaseGroup`, `downloadId`, `indexerFlags`, `releaseType` |
| Watch the import | `GET /command/{id}` | `status`, `result`, `message` |
| Rescan after a change | `POST /command` with `{"name": "RescanSeries", "seriesId": 12}` | command id |

The `ManualImport` command body is not typed in Sonarr's OpenAPI file (commands share one generic resource). The shape above is the one Sonarr's own Interactive Import screen sends; in phase 5, confirm it against a real Sonarr by watching that screen's network calls once, and save the captured body as a test fixture.

Notes for the implementer:

- `GET /release` runs a live indexer search inside Sonarr and can take 10 to 90 s. Use a 120 s timeout for that call only.
- A grab must use a `guid` from a search Sonarr ran recently, because Sonarr grabs from its own cache of search results. If a pending find is approved more than 30 minutes after it was found, re-run the search for that episode and grab the release with the same title. If it is gone, mark the find `expired` and requeue the episode.
- `mediaInfo.audioLanguages` is a nullable string with several languages joined by `/`. Depending on the Sonarr version it holds ISO 639-2 codes (`jpn/eng`) or names (`Japanese/English`), so parse both (section 5).
- History `eventType` values used: `grabbed`, `downloadFolderImported`, `downloadFailed`, `downloadIgnored`. Match the `grabbed` event to the find by `sourceTitle` and episode, take its `downloadId`, then watch the queue and history for that `downloadId`.

Requirements:

- R-20 All Sonarr calls go through one client with timeouts, 3 retries on 5xx or connection errors (2 s, 8 s, 30 s), and no retry on 4xx. Acceptance: unit tests with a fake Sonarr cover each case.
- R-21 Settings has a Test connection button that calls `/system/status` and shows the Sonarr version or the exact error.
- R-22 The series list refreshes from Sonarr at the start of each run and when the Series tab opens, at most once per 5 minutes.

## 5. Dub detection and release picking

A file needs a dub when its audio tracks include no English; the best release is a dual-audio one that covers the episode at the same or better quality.

### 5.1 Classifying a file's audio

Function `classify_audio(audio_languages_raw, file_languages)` in `rules.py` returns `english`, `no_english` or `unknown`.

1. Split `audio_languages_raw` on `/`, `,` and `|`; trim; lower-case.
2. A token counts as English if it is one of `eng`, `en`, `english`, `en-us`, `en-gb`.
3. If any token is English, the file is `english`.
4. If there are tokens and none is English (ignoring `und`, `unk`, `mul` and empty), the file is `no_english`.
5. If mediaInfo is missing or has only ignored tokens, fall back to the file's `languages[].name` (parsed by Sonarr from the release name): containing `English` means `english`; otherwise `unknown`.
6. `unknown` files are not searched by default (setting `search_unknown`, off). They are listed on the series page so you can see them.

- R-30 Unit tests cover at least: `jpn` gives no\_english; `jpn/eng` gives english; `Japanese/English` gives english; `English` gives english; `und` with file languages `[Japanese]` gives unknown; empty gives unknown; `jpn/eng/spa` gives english.

### 5.2 Picking a release

Function `score_release(release, current_file, settings)` returns a score and a reason, or None when the release is rejected.

Reject the release if any of these is true:

- Its title does not match the dub pattern and its `languages` does not include English.
- Its title matches the sub-only pattern `\b(eng(lish)?[ ._-]?sub(bed|s)?|subs?[ ._-]?only)\b` without also matching the dub pattern.
- It does not cover this episode (`episodeNumbers` excludes it and it is not a full-season pack for this season).
- Its quality is in the blocked list (default `CAM`, `TELESYNC`, `Unknown`), or its quality rank is lower than the current file's while `allow_lower_quality` is off (the default).
- It is a torrent with fewer seeders than `min_seeders` (default 1).
- It is larger than `max_size_gb_per_episode` (default 8) per covered episode.
- Its title contains a "must not contain" term from Settings.

Dub pattern (case-insensitive regex, editable in Settings):

```
\b(dual[ ._-]?audio|multi[ ._-]?audio|eng(lish)?[ ._-]?dub(bed)?|dubbed|eng[ ._-]?jpn|jpn[ ._-]?eng|english[ ._-]?audio)\b
```

Score the rest, highest wins:

| Signal | Points |
| --- | --- |
| Title says dual audio or multi audio, with `prefer_dual_audio` on (default, keeps the Japanese track) | +100 |
| `languages` includes English | +60 |
| Title matches another dub term | +40 |
| Quality rank from Sonarr's `qualityWeight` | rank × 5 |
| Sonarr `customFormatScore` | score ÷ 10 |
| Sonarr itself would accept it (`rejected` is false) | +10 |
| Season pack when only one episode of that season is a candidate | −20 |

Tiebreakers: more seeders, then newer `publishDate`.

Season packs: when 3 or more episodes in one season are candidates (`season_pack_threshold`, default 3), run one season search first and prefer a `fullSeason` release that passes the rules. One season grab covers every candidate in that season.

Sonarr may refuse to import a release it does not see as an upgrade (same quality, no custom format gain). To avoid that:

- On each run, Dubarr checks the quality profile of every watched series. If no custom format in that profile with a positive score matches English audio or dual audio, the dashboard shows a warning card with a Fix it button that opens the controls in section 5.4.
- R-31 Dubarr changes a Sonarr profile or custom format only through the confirmed actions in section 5.4, never during a scheduled run.
- R-32 If a grab ends in Sonarr's queue as `importBlocked` or `importPending` with a rejection such as "Not an upgrade", the find becomes `import_blocked` with Sonarr's message, a Discord alert goes out, and the History row offers Import anyway (section 5.4). Nothing is imported until you confirm.
- R-33 Unit tests for `score_release` cover: dual audio beats English-only at equal quality; sub-only titles are rejected; lower quality is rejected by default; season pack preference above the threshold; must-not-contain terms.

### 5.3 Retry and cooldown

- After a search with no acceptable release, the episode becomes `not_found` and `next_search_after` is set to now plus `retry_days` (default 7). Dubs often come out weeks after the Japanese release, so these keep being retried.
- After 10 searches with nothing found, the retry spacing doubles each time, up to 60 days.
- A failed download puts the episode back to `candidate` after 1 day, and that release `guid` is never picked again.
- You can Skip an episode or a whole season; skipped items are never searched until unskipped.

### 5.4 Fixing Sonarr's upgrade rules from the app

Sonarr only imports a same-quality dub when your profile scores English or dual audio higher than the current file, so Dubarr gives you a Sonarr profile page that checks this and fixes it in a few clicks. Every write shows a preview of the exact change and runs only after you press Confirm.

The Sonarr profile page (Settings > Sonarr profile, also opened from the dashboard warning) shows one row per quality profile used by a watched series:

| Column | Shows |
| --- | --- |
| Profile | Name and how many watched series use it |
| Upgrades allowed | Yes or No (`upgradeAllowed`) |
| Dub format | The English or dual-audio custom format found, or "none" |
| Dub score | That format's score in this profile |
| Cutoff format score | `cutoffFormatScore` |
| Status | Ready, or Needs fix with the reason |

A profile is Ready when upgrades are allowed, it holds a dub format with a score of at least `dub_format_score` (default 100), and its `cutoffFormatScore` is at least that score, so Sonarr keeps upgrading until the dub is in.

Controls:

1. Create dub format. Builds a custom format named `Dubarr - English Audio` (name editable) from Sonarr's own templates: a `LanguageSpecification` for English (id read from `GET /language`) and a `ReleaseTitleSpecification` with the dub pattern from Settings, neither required, so either one matches. The preview shows the exact JSON. If a format with that name already exists, Dubarr offers to use it instead of creating another.
2. Set score in profiles. You tick profiles and enter the score (default 100). Two optional ticks: turn on upgrades if they are off, and raise the cutoff format score to the new score if it is lower. The preview shows a before and after line for every field that changes. On Confirm, Dubarr reads the profile again, refuses if it changed since the preview, then sends `PUT /qualityprofile/{id}` with only those fields changed.
3. Undo. Each change in `sonarr_changes` has an Undo button. It restores the saved before values for the fields Dubarr changed, refusing if someone changed those fields since. A format Dubarr created is deleted only if no profile gives it a score.
4. Grab anyway (Pending and History rows). Sends the grab even when Sonarr marks the release rejected, after a preview that lists Sonarr's rejection reasons.
5. Import anyway (History rows in `import_blocked`). Reads the waiting files with `GET /manualimport?downloadId=`, previews each file, the episodes it maps to, Sonarr's rejections and the file it will replace, then on Confirm sends the `ManualImport` command and follows it with `GET /command/{id}`. Sonarr replaces the old file the same way its own Interactive Import does.
6. Rescan series. Runs `RescanSeries` so Sonarr re-reads audio info after a change.

Requirements:

- R-34 No profile, custom format or import write runs without a preview and a Confirm press by a signed-in user. Acceptance: tests show each write route refuses a request without the confirmation token issued with its preview, and the token works once, for 10 minutes, for that exact change.
- R-35 Every confirmed write is saved in `sonarr_changes` with before and after JSON, logged in Activity as `sonarr_change`, and sent to Discord when that event is on.
- R-36 Profile writes send back the full profile Dubarr just read, changing only the listed fields, so other profile settings stay as they were. Acceptance: a test against the fake Sonarr compares the profile before and after and finds only those fields changed.
- R-37 Dubarr never changes a profile no watched series uses, never edits or deletes a custom format it did not create, and never changes quality order or minimum format scores.
- R-38 Import anyway is offered only for a download Dubarr grabbed itself, matched by `downloadId`.
- R-39 Unit tests cover the Ready check, the preview diff, the stale-profile refusal, Undo, and the custom format body built from fixture templates.

## 6. Scheduler and runs

Runs happen once a day by default, you can change the interval, and Check now starts one at any time.

- R-40 Default interval 24 hours, settable from 1 to 168 hours in Settings (`check_interval_hours`). Optional `run_at_hour` (0 to 23, local time) for the daily run; default 4.
- R-41 Check now on the dashboard and on each series page (that series only). Acceptance: clicking it starts a run within 2 s and the UI shows live progress (series n of m, searches done) by polling `GET /api/runs/current` every 2 s.
- R-42 Only one run at a time. A second Check now while one is running returns 409 and the UI says a run is in progress.
- R-43 Indexer politeness: at most `max_searches_per_run` searches per run (default 25) and `search_delay_seconds` between searches (default 20). Leftover candidates wait for the next run, oldest `last_searched_at` first.
- R-44 The grab tracker runs every scheduler tick (60 s) while any find is `grabbed` or `importing`, and gives up after 48 hours (find becomes `failed`, reason "no import within 48 h").
- R-45 The time zone comes from the `TZ` environment variable (default `America/New_York`).

## 7. Approval queue

Approval is on by default, so finds wait on the Pending tab until you approve them; turn it off and Dubarr grabs on its own.

- R-50 Setting `require_approval` (checkbox, default on).
- R-51 The Pending tab lists each pending find: series poster and title, season and episode, the current file (quality, audio languages), and the proposed release (title, indexer, quality, size, languages, why it matched, Dubarr score, any Sonarr rejections).
- R-52 Per row: Approve (grab now), Reject (never offer this `guid` again), Skip episode. Bulk: Approve all, Approve all for this series, Reject selected.
- R-53 Approve grabs right away, re-searching first if the find is older than 30 minutes (section 4). The row moves to the History tab with live status: grabbed, importing, import blocked, imported, failed.
- R-54 With `require_approval` off, finds are grabbed in the same run and still recorded in `finds`, so History shows them.
- R-55 Pending finds older than `pending_expiry_days` (default 14) become `expired` and the episode goes back to `candidate`.
- R-56 Turning approval off does not grab finds already pending; the Pending tab offers Approve all for those.
- R-57 A row whose release Sonarr marks rejected shows Sonarr's reasons and a Grab anyway button (section 5.4) instead of Approve.
- R-58 A History row in `import_blocked` shows Sonarr's message and two buttons: Import anyway and Fix profile (both section 5.4).

## 8. Discord notifications

Same as UpdateWatch and SwitchLog: a webhook URL saved in Settings, encrypted at rest and never sent back to the browser, an optional mention, and a Send test button.

| Event | Default | Message |
| --- | --- | --- |
| New finds waiting for approval | on | One message per run: the count, up to 10 lines like "Series S01E05: release title (quality, size)", and a link to the Pending tab |
| Grab sent | on | Series, episodes, release title, indexer |
| Upgrade imported | on | Series, episodes, new audio languages read back from Sonarr |
| Grab or import failed | on | Series, episode, Sonarr's error message |
| Sonarr unreachable or recovered | on | Once when it fails, once when it is back |
| Quality profile warning (section 5.2) | on | Once per series until fixed |
| Run summary | off | Files checked, missing English, searches, finds, grabs |

- R-60 Settings fields: `discord_webhook_url` (must start with `https://discord.com/api/webhooks/` or `https://discordapp.com/api/webhooks/`), `discord_mention` (blank, `@here`, a role `<@&ROLE_ID>` or a user `<@USER_ID>`), and one checkbox per event above.
- R-61 Messages are embeds, sent with `allowed_mentions` limited to the chosen mention, so text from a release title can never ping anyone. Release titles are escaped for Discord markdown.
- R-62 `PUBLIC_URL` (for example `https://dubarr.example.com`) is used for links in messages; no links when it is unset.
- R-63 Failed sends are retried 3 times, honouring Discord's `Retry-After` on 429, and logged to Activity. They never stop a run.
- R-64 Acceptance: tests post to a fake webhook server and check the JSON body, mention handling and the 429 retry.
- R-65 Two more events, both on by default: "Import blocked" (series, episode, Sonarr's reason, link to the History row) and "Sonarr changed by Dubarr" (what changed, by whom, with Undo available in the app).

## 9. Settings and environment variables

The compose file only seeds first-start values; everything else is set in the Settings page and stored in the database.

| Variable | Default | Purpose |
| --- | --- | --- |
| `WEB_USER` | `admin` | Admin username on first start |
| `WEB_PASSWORD` | `changeme` | Admin password on first start only; changed in Settings after that |
| `SONARR_URL` | empty | Optional first-start value; editable in Settings |
| `SONARR_API_KEY` | empty | Optional first-start value; stored encrypted |
| `TZ` | `America/New_York` | Time zone for the schedule and display |
| `PORT` | `8191` | Web port inside the container |
| `DATA_DIR` | `/data` | Database and key location |
| `PUBLIC_URL` | empty | Links in Discord messages |
| `TRUSTED_PROXIES` | empty | Comma-separated IPs (Caddy) whose `X-Forwarded-For` is trusted |
| `DUBARR_SECRET_KEY` | empty | Keeps the encryption key out of the data volume |
| `FORCE_PASSWORD_RESET` | empty | Resets the admin password to this value and turns off 2FA on start |
| `LOGIN_ENABLED` | `true` | `false` only when another login, such as Authentik forward auth, protects the app |
| `LOG_LEVEL` | `INFO` | Container log level |

Settings page groups:

- Sonarr: URL, API key (masked, write-only), Test connection.
- Sonarr profile: the profile check table, Create dub format, Set score in profiles, the change log with Undo (section 5.4), and `dub_format_score` (default 100).
- Schedule: check interval hours, daily run hour, max searches per run, delay between searches.
- Rules: require approval, prefer dual audio, search unknown-audio files, allow lower quality, blocked qualities, max size per episode, minimum seeders, season pack threshold, retry days, pending expiry days, dub pattern (regex), must-not-contain terms.
- Notifications: the section 8 fields and Send test.
- Account: change password, two-factor, signed-in sessions.
- R-70 Invalid values are refused with a message naming the field. Regexes are compiled on save and refused if they fail.

## 10. Login and security

The login follows UpdateWatch v3 and SwitchLog exactly; if the UpdateWatch code is available, copy its auth module rather than rewriting it.

- R-80 Login page at `/login`, same look as SwitchLog: centered box, app name, username, password, Sign in. Every other page and every `/api/*` route needs a valid session (401 for the API, redirect for pages), except `/login`, `/healthz` and static assets.
- R-81 First start creates the admin from `WEB_USER` and `WEB_PASSWORD`. While the default password is in use, every page shows a banner asking you to change it. New passwords need at least 10 characters.
- R-82 Passwords are hashed with PBKDF2-HMAC-SHA256, 600,000 rounds, a 16-byte random salt, and compared in constant time.
- R-83 Sessions: a 32-byte random token in an `HttpOnly`, `SameSite=Strict` cookie, `Secure` when the request arrived over HTTPS directly or through a trusted proxy. Only the SHA-256 of the token is stored. Idle timeout 2 hours, absolute limit 7 days. Settings lists sessions and has "Sign out all other sessions".
- R-84 Lockouts: 5 failed attempts from one IP locks it for 5 minutes, doubling each time up to 1 hour. A global brake slows all logins after more than 50 failures in 10 minutes. The client IP comes from `X-Forwarded-For` only when the direct peer is in `TRUSTED_PROXIES`.
- R-85 Optional TOTP two-factor (RFC 6238, 30 s, 6 digits, ±1 step), set up in Settings with a QR code generated in-app with the stdlib (as in UpdateWatch) plus a text secret. A code cannot be used twice.
- R-86 CSRF: every state-changing request must be POST, PUT or DELETE with JSON and must carry an `Origin` or `Referer` matching the app's own host. The login form is checked the same way.
- R-87 Headers on every response: a strict `Content-Security-Policy` (`default-src 'self'; img-src 'self' data: https:; object-src 'none'; frame-ancestors 'none'`), `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`.
- R-88 Secrets (Sonarr API key, Discord webhook, TOTP secret) are encrypted at rest. The key is `DUBARR_SECRET_KEY` if set, otherwise a random 32-byte key in `/data/secret.key` (mode 600). Stdlib-only construction: encrypt-then-MAC, keys derived with HKDF-SHA256, a SHA-256 counter-mode keystream, an HMAC-SHA256 tag and a random 16-byte nonce. The API never returns secret values; the UI shows `••••••` and a Replace button.
- R-89 The Activity tab includes a security log: sign-ins, failures, lockouts, password and 2FA changes, settings changes.
- R-91 Passkeys (added 2026-12-11 at Dylan's request): under Account you can add passkeys (phone, Windows Hello, security key) after re-entering your password, name them, see when each was last used, and remove them. The sign-in page has "Sign in with a passkey", which needs no username, password or 2FA code because the passkey itself checks your PIN, fingerprint or face (user verification is required). Password sign-in stays as a backup. Passkeys work only over HTTPS or `localhost`, on a host name rather than an IP, and only at the address they were added on (`PUBLIC_URL` when set, otherwise the address in the browser). Verification is stdlib-only: ES256, EdDSA and RS256 are checked in pure Python, attestation is `none`, signature counters must increase, each challenge is single-use for 5 minutes, and failures count toward the same lockout. `FORCE_PASSWORD_RESET` also removes all passkeys. Passkeys are stored in a `passkeys` table (credential id, COSE public key, algorithm, counter, name, address, created and last-used times).
- R-92 Users (added 2026-12-11 at Dylan's request): you can change your own username (needs your password). Admins get a Users page to add users with a temporary password (changed at first sign-in), rename users, set a role, reset someone's sign-in (new temporary password, two-factor off, passkeys removed, signed out) and remove users. Roles: admin (everything, including users and any Sonarr change) and viewer (can look, can't change anything; no security log). Usernames are unique regardless of case. Dubarr refuses to remove or demote the last admin, and an admin can't remove themselves. `FORCE_PASSWORD_RESET` applies to the user named `WEB_USER` if it still exists, otherwise the oldest admin, and makes that user an admin. Every change is in the security log.
- R-90 Posters load from Sonarr's `remotePoster` URL or through `/api/poster/{id}`. The Sonarr API key never appears in anything sent to the browser.

## 11. Docker deployment (Dockhand)

Ship it two ways from the same code:

- A. Image build, recommended for the GitHub repo: a `Dockerfile` builds from `python:3.14-alpine` (with `PYTHONDONTWRITEBYTECODE=1`), and a GitHub Actions workflow pushes `ghcr.io/specops13/dubarr:latest` and version tags. Dockhand pulls the image.
- B. Single-file compose, like SwitchLog and UpdateWatch: `scripts/build_compose.py` embeds the app as compressed base64 in the compose `command`, so the stack pastes straight into Dockhand with no registry. The script checks that the embedded copy matches the source.

Compose for option A:

```yaml
services:
  dubarr:
    image: ghcr.io/specops13/dubarr:latest
    container_name: dubarr
    restart: unless-stopped
    ports:
      - "8191:8191"
    environment:
      WEB_USER: "admin"
      WEB_PASSWORD: "change-this-now"   # first start only
      TZ: "America/New_York"
      SONARR_URL: "http://sonarr:8989"  # or http://<host-ip>:8989
      SONARR_API_KEY: ""                # optional; can be set in Settings
      PUBLIC_URL: ""
      TRUSTED_PROXIES: ""               # Caddy's IP if proxied
    volumes:
      - dubarr_data:/data
    user: "10001:10001"
    read_only: true
    tmpfs:
      - /tmp
    cap_drop: [ALL]
    security_opt:
      - no-new-privileges:true
    mem_limit: 256m
    pids_limit: 100
    logging:
      driver: json-file
      options: { max-size: "10m", max-file: "3" }
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8191/healthz',timeout=3)"]
      interval: 60s
      timeout: 5s
      retries: 3

volumes:
  dubarr_data:
```

- R-100 `GET /healthz` returns `200 ok` without a login and makes no Sonarr call.
- R-101 The image runs as uid 10001 with a read-only root filesystem; `/data` is the only writable path. Acceptance: the container starts with the compose settings above and serves the login page.
- R-102 If Sonarr runs in another stack, use the host IP and port, or join an existing Docker network marked `external: true`. The README shows both.
- R-103 Behind Caddy: `dubarr.example.com { reverse_proxy <host>:8191 }`, with Caddy's IP in `TRUSTED_PROXIES`.

## 12. Repo layout, README and CLAUDE.md

The repo holds the code, this spec as `SPEC.md`, and a `CLAUDE.md` that tells Claude Code how to work in it.

```
dubarr/
├── SPEC.md
├── CLAUDE.md
├── README.md
├── LICENSE
├── Dockerfile
├── compose.yaml
├── .github/workflows/
│   ├── ci.yml              # tests on every push
│   └── release.yml         # build and push the ghcr image on a tag
├── app.py                  # entry point
├── dubarr/
│   ├── __init__.py
│   ├── auth.py
│   ├── crypto.py
│   ├── db.py
│   ├── engine.py
│   ├── notify.py
│   ├── rules.py
│   ├── sonarr.py
│   ├── sonarr_fix.py       # profile check, previews, confirmed writes, undo
│   ├── web.py
│   └── static/
│       ├── index.html
│       ├── login.html
│       ├── app.js
│       └── app.css
├── scripts/
│   └── build_compose.py    # single-file Dockhand compose (option B)
└── tests/
    ├── fakes/
    │   ├── fake_sonarr.py  # canned series, files, releases, history, queue
    │   └── fake_discord.py # records webhook posts, can return 429
    ├── fixtures/           # JSON responses shaped like Sonarr v4
    ├── test_rules.py
    ├── test_sonarr_client.py
    ├── test_sonarr_fix.py
    ├── test_engine.py
    ├── test_auth.py
    ├── test_notify.py
    └── test_web.py
```

README outline:

1. What it does, in two sentences, with a screenshot.
2. Requirements: Sonarr v4 and Docker. The Sonarr profile page sets up the English or dual-audio custom format for you (section 5.4).
3. Quick start in Dockhand: compose, first login, change the password.
4. Connect Sonarr: URL, API key from Sonarr Settings > General, Test connection.
5. Pick series to watch.
6. How detection and picking work, in plain words.
7. Approval mode and the Pending tab.
8. Discord notifications.
9. Running behind Caddy.
10. Settings and environment variable reference.
11. Troubleshooting: import blocked as "not an upgrade", indexer rate limits, lost password with `FORCE_PASSWORD_RESET`.
12. Development and tests.

CLAUDE.md, to copy into the repo as is:

```markdown
# CLAUDE.md

Project: Dubarr. Read SPEC.md first; requirement IDs (R-xx) are the acceptance checklist.
Build one phase at a time from SPEC.md section 13. Do not start a phase until the previous milestone passes.

## Rules
- Python 3.12+ standard library only. No pip dependencies, not even for tests.
- Only the Sonarr calls listed in SPEC.md section 4.
- The scheduler may only GET, grab (POST /release) and send RescanSeries. It never writes profiles, custom formats or imports.
- Every other Sonarr write (POST /customformat, PUT /qualityprofile/{id}, DELETE /customformat/{id}, ManualImport) goes through the preview-and-confirm flow in SPEC.md section 5.4 and is saved to sonarr_changes. No exceptions, no shortcuts in tests.
- Profile writes send back the full profile just read with only the listed fields changed.
- Keep dubarr/rules.py pure (no I/O) so it stays fully unit-testable.
- No inline JS or CSS in HTML (strict CSP). No frontend framework, no build step.
- Never log or return secrets: API key, webhook URL, TOTP secret, session tokens.
- Store times in UTC; convert to TZ only for display and scheduling.
- Small functions, type hints, docstrings on public functions.
- When the spec is unclear, pick the simplest choice that meets the R-xx items and note it in the commit message.

## Run
- python3 tests/fakes/fake_sonarr.py --port 8989   # fake Sonarr with fixture data
- DATA_DIR=./data SONARR_URL=http://127.0.0.1:8989 SONARR_API_KEY=test python3 app.py
- Open http://127.0.0.1:8191 and sign in as admin / changeme

## Test
- python3 -m unittest discover -s tests -v   # must pass before every commit
- Tests use the fake Sonarr and fake Discord servers; never call real services.
- The fake Sonarr must record every write it receives so tests can assert exactly what changed.
- For UI changes, load each tab in a browser and confirm there are no console or CSP errors.

## Done means
- The phase milestone passes, all tests pass, and README is updated if behaviour changed.
```

## 13. Build phases for Claude Code

Build in this order; each phase ends with a working, tested milestone.

1. Skeleton and data: `app.py`, `db.py` with schema and migrations, settings load and save, `/healthz`. Milestone: the app starts, creates `/data/dubarr.db`, `/healthz` returns 200, and the R-10 test passes.
2. Login and security: `auth.py`, `crypto.py`, login page, sessions, lockouts, CSRF and headers, password change, default-password banner, then TOTP. Milestone: R-80 to R-90 tests pass, including a cookie-less API call returning 401 and a lockout after 5 failures.
3. Sonarr client and fake Sonarr: `sonarr.py`, `tests/fakes/fake_sonarr.py` (records every write), fixtures, Test connection. Milestone: R-20 to R-22 tests pass against the fake.
4. Rules: classification and scoring in `rules.py`. Milestone: R-30 and R-33 tests pass.
5. Engine and scheduler: runs, candidates, searches with limits and delay, cooldowns, grab tracker including `import_blocked`, Check now, single-run lock. Milestone: with approval off, a run against the fake Sonarr grabs the right release for each no-English episode, and the tracker marks them imported once the fake history shows `downloadFolderImported`. R-32 and R-40 to R-45 tests pass.
6. Approval queue: Pending API, approve, reject, skip, bulk, expiry, stale-guid re-search. Milestone: R-50 to R-56 tests pass.
7. Sonarr fix controls (`dubarr/sonarr_fix.py`): profile check, Create dub format, Set score in profiles, Undo, Grab anyway, Import anyway, Rescan, with the preview-and-confirm token flow. Milestone: R-34 to R-39, R-57 and R-58 tests pass; the fake Sonarr shows only the expected fields changed.
8. Web UI: Dashboard (counts, last and next run, warnings with Fix it, Check now with live progress), Series (search box, anime-only filter, watch checkboxes, a detail page with each episode's audio and state), Pending, History, Activity, Settings including the Sonarr profile page. Milestone: every tab loads with no console errors, and ticking a series then clicking Check now ends with a pending find.
9. Discord: `notify.py`, settings fields, Send test, every event. Milestone: R-60 to R-65 tests pass.
10. Packaging: Dockerfile, compose, CI and release workflows, `build_compose.py`, README. Milestone: the image builds, the container starts read-only as uid 10001 and serves the login page, and the single-file compose embeds an exact copy of the source.

API routes (JSON; all need a session except the first and third):

| Area | Routes |
| --- | --- |
| Auth | `POST /login` (form), `POST /logout`, `GET /healthz` |
| Status | `GET /api/status` (counts, last and next run, warnings, Sonarr reachable) |
| Series | `GET /api/series?watched=&q=`, `POST /api/series/{id}/watch` `{"watched": true}`, `GET /api/series/{id}`, `POST /api/series/{id}/rescan` |
| Episodes | `POST /api/episodes/{id}/skip`, `/unskip`, `/retry` |
| Runs | `POST /api/runs` `{"series_id": null}`, `GET /api/runs/current`, `GET /api/runs?limit=` |
| Finds | `GET /api/finds?status=pending`, `POST /api/finds/{id}/approve`, `/reject`, `POST /api/finds/bulk` `{"action": "approve", "ids": []}` |
| Sonarr fixes: read | `GET /api/sonarr/profiles` (the check table), `GET /api/sonarr/changes` |
| Sonarr fixes: preview | `POST /api/sonarr/preview` `{"action": "create_custom_format" or "update_profile" or "undo" or "grab_anyway" or "manual_import", ...}` returns the exact change and a one-time `confirm_token` |
| Sonarr fixes: confirm | `POST /api/sonarr/confirm` `{"confirm_token": "..."}` runs that exact change |
| Activity | `GET /api/activity?kind=&limit=` |
| Settings | `GET /api/settings`, `PUT /api/settings`, `POST /api/settings/test-sonarr`, `POST /api/settings/test-discord` |
| Account | `POST /api/account/password`, `POST /api/account/totp/setup`, `/enable`, `/disable`, `GET /api/account/sessions`, `POST /api/account/sessions/revoke-others` |

## 14. Future work

These stay out of v1 so the dub rule ships first:

- Quality upgrades: a second rule type that finds better versions (higher resolution, better source, higher custom format score) on the same watch list, reusing the approval queue.
- Radarr: the same dub rule for anime movies (`/api/v3/moviefile`, `/api/v3/release?movieId=`).
- More rules: subtitle presence, release group preferences per series.
- Watch a whole Sonarr tag or "all anime" as a shortcut, while the app's own list stays the source of truth.
- Authentik OIDC sign-in, with local login kept as a backup.
- Viewers approving finds (a third role) if that turns out to be wanted.
- ntfy and Gotify alongside Discord, a daily digest, quiet hours.
- A shared starter template for your apps (login, Discord, settings, compose packaging), reused by SwitchLog, UpdateWatch and Dubarr.
- A Prometheus `/metrics` endpoint and a Home Assistant sensor for counts.

## Sources

- [Sonarr OpenAPI file (v3 API, covers Sonarr v4)](https://raw.githubusercontent.com/Sonarr/Sonarr/main/src/Sonarr.Api.V3/openapi.json), read 2026-12-11.
- Login, Discord and Dockhand packaging follow your UpdateWatch and SwitchLog builds from earlier chats.
