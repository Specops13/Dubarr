"""Write the paste-into-Dockhand compose file for one release.

Usage: python3 scripts/release_compose.py 0.1.0 > dubarr-compose.yaml

It is compose.yaml with the image pinned to that version and a short header.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE_LINE = "    image: ghcr.io/specops13/dubarr:${DUBARR_VERSION:-latest}\n"


def build(version: str) -> str:
    """Return the release compose text for ``version`` (no leading v)."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit(f"bad version {version!r}; expected like 0.1.0")
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    if IMAGE_LINE not in text:
        raise SystemExit("compose.yaml image line changed; update scripts/release_compose.py")
    body = text.split("services:", 1)[1]
    body = body.replace(IMAGE_LINE, f"    image: ghcr.io/specops13/dubarr:{version}\n")
    header = (
        f"# Dubarr {version}: paste this whole file into a Dockhand stack and deploy.\n"
        "# Before the first deploy, set WEB_PASSWORD below (or as a Dockhand stack variable).\n"
        "# To upgrade later, paste the newer release's file over this one and redeploy;\n"
        "# your data stays in the dubarr_data volume.\n"
        f"# Release notes: https://github.com/Specops13/Dubarr/releases/tag/v{version}\n"
    )
    return header + "services:" + body


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    sys.stdout.write(build(sys.argv[1].lstrip("v")))
