"""The spool and ClaimReview cache defaults name the repo's data/ files whatever the cwd.

Checked in a subprocess started from an unrelated directory, because the autouse
fixture in conftest.py replaces both defaults with tmp paths inside this process.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_defaults_are_anchored_to_the_repo(tmp_path: Path) -> None:
    code = (
        "from spec1_bridge.adapters import base_adapter, claim_matcher\n"
        "print(base_adapter.DEFAULT_SPOOL_PATH)\n"
        "print(claim_matcher.DEFAULT_CACHE_PATH)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env={"PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.split()
    assert [Path(p) for p in out] == [
        REPO_ROOT / "data" / "spool_fallback.db",
        REPO_ROOT / "data" / "claimreview_cache.db",
    ]
    assert not list(tmp_path.iterdir())
