# Dubarr

Self-hosted web app that watches the Sonarr anime series you pick, finds episode files with no English audio, and gets Sonarr to grab a dual-audio or English-dub release to replace them. See [SPEC.md](SPEC.md) for the full design.

**Status:** under construction. Phase 1 (skeleton, database, settings, `/healthz`) is done; the rest follows SPEC.md section 13.

## Development

Python 3.12+ standard library only, no dependencies.

```sh
DATA_DIR=./data python3 app.py           # serves http://127.0.0.1:8191/healthz
python3 -m unittest discover -s tests -v # run the tests
```
