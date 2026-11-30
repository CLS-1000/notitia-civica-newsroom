#!/usr/bin/env python3
"""[World News Last Night... Ever]: draft and write tonight's satire broadcast.

    python scripts/run_last_night.py                  # Claude drafts, desk writes it
    python scripts/run_last_night.py --audio          # also read it aloud (brief_tts)
    python scripts/run_last_night.py --prompt-only    # write a prompt pack for Claude by hand
    python scripts/run_last_night.py --from-json generated/last_night/broadcast.json

Reads the ledger only. Writes to generated/last_night/ and nowhere else.
Without ANTHROPIC_API_KEY it writes the prompt pack instead of drafting.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from newsroom.last_night import edition, material
from newsroom.last_night.drafter import (
    DraftError,
    SatireDrafter,
    parse,
    prompt_pack,
)

MATERIAL_FILE = "material.json"


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dsn", default=os.environ.get("NOTITIA_DSN", "dbname=radiant_ledger")
    )
    parser.add_argument("--hours", type=int, default=material.WINDOW_HOURS)
    parser.add_argument("--out", type=Path, default=REPO_ROOT / edition.OUT_DIR)
    parser.add_argument("--audio", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prompt-only", action="store_true")
    mode.add_argument("--from-json", type=Path)
    return parser.parse_args(argv)


def _load_material(dsn: str, now: datetime, hours: int) -> list[material.Material]:
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.read_only = True
        return material.load(conn, now, hours)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    args.out.mkdir(parents=True, exist_ok=True)
    saved = args.out / MATERIAL_FILE

    if args.from_json:
        items = [material.Material(**row) for row in json.loads(saved.read_text())]
        broadcast = parse(args.from_json.read_text(encoding="utf-8"))
    else:
        items = _load_material(args.dsn, now, args.hours)
        if not items:
            print("Nothing came in last night. The world, regrettably, did not end.")
            return 1
        saved.write_text(
            json.dumps([asdict(i) for i in items], indent=1), encoding="utf-8"
        )
        if args.prompt_only or not SatireDrafter.has_key():
            pack = args.out / "prompt_pack.txt"
            pack.write_text(prompt_pack(items), encoding="utf-8")
            print(f"prompt pack: {pack}")
            print(
                f"then: python scripts/run_last_night.py --from-json {args.out / 'broadcast.json'}"
            )
            return 0
        try:
            broadcast = SatireDrafter().draft(items)
        except DraftError as error:
            print(f"draft failed: {error}", file=sys.stderr)
            return 2

    try:
        made = edition.write(broadcast, items, now, args.out, audio=args.audio)
    except edition.EditionError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 3
    print(f"{made.edition_id}: {made.html_path}")
    if made.audio_path:
        print(f"audio: {made.audio_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
