"""Write the paste-into-Dockhand compose file attached to a release.

Usage: python3 scripts/release_compose.py 0.2.1 > dubarr-compose.yaml

It is compose.yaml (which follows the "latest" image) with a short header. The
version only appears in the header and as the example for pinning.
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
    header = (
        f"# Dubarr compose for Dockhand (from release {version}).\n"
        "# Paste this whole file into a Dockhand stack once. Before the first deploy, set\n"
        "# WEB_PASSWORD below (or as a Dockhand stack variable).\n"
        "# To update later: redeploy (pull) the stack in Dockhand. It always fetches the\n"
        "# newest release; your data stays in the dubarr_data volume.\n"
        f"# To stay on this version instead, set DUBARR_VERSION to {version}.\n"
        "# Release notes: https://github.com/Specops13/Dubarr/releases\n"
    )
    return header + "services:" + body


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    sys.stdout.write(build(sys.argv[1].lstrip("v")))
