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
