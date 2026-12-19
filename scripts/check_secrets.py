#!/usr/bin/env python3
"""Fail if detect-secrets finds anything not already in .secrets.baseline.

    uvx detect-secrets==1.5.0 scan --exclude-files "$EXCLUDE" > /tmp/scan.json
    python3 scripts/check_secrets.py /tmp/scan.json

Findings are matched on (file, type, hashed_secret), not line numbers, so moving
a known test fixture does not fail. Every baselined entry was reviewed as not a
secret (SHA-256 evidence hashes, test placeholders, the CI database password).
Output names the file, line and type only, never the value.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _keys(report: dict[str, object]) -> set[tuple[str, str, str]]:
    results = report.get("results", {})
    assert isinstance(results, dict)
    return {
        (path, item["type"], item["hashed_secret"])
        for path, items in results.items()
        for item in items
    }


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    scan = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    baseline = json.loads((REPO_ROOT / ".secrets.baseline").read_text(encoding="utf-8"))
    known = _keys(baseline)
    new = [
        (path, item["line_number"], item["type"])
        for path, items in scan.get("results", {}).items()
        for item in items
        if (path, item["type"], item["hashed_secret"]) not in known
    ]
    for path, line, kind in sorted(new):
        print(f"possible secret: {path}:{line} ({kind})")
    if new:
        print(
            f"{len(new)} new finding(s). Remove the secret, or if it is not one, "
            "regenerate .secrets.baseline and say why in the PR.",
            file=sys.stderr,
        )
        return 1
    print("no new secrets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
