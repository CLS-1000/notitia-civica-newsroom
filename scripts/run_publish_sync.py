"""Run the Penfield Desk Publish & Deploy pipeline from the command line.

A thin wrapper so `uv run python scripts/run_publish_sync.py [--no-push]` works;
all logic is in newsroom/penfield_desk/publish_sync.py, which calls the desk's
own Deployer. Same as `uv run python -m newsroom.penfield_desk.publish_sync`.
"""

import sys
from pathlib import Path

# Running a file puts scripts/ on sys.path, not the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from newsroom.penfield_desk.publish_sync import main

if __name__ == "__main__":
    raise SystemExit(main())
