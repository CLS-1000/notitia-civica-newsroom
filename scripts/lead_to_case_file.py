#!/usr/bin/env python3
"""Turn a Field Dossier lead into a Case File draft, and check a draft.

    python scripts/lead_to_case_file.py list            # leads, code_verified first
    python scripts/lead_to_case_file.py make <record_id> # write a draft
    python scripts/lead_to_case_file.py check <file>     # what is still missing
    python scripts/lead_to_case_file.py unmark <file>    # keep text written in a blank

`make` reads generated/field_dossiers/field_dossiers.jsonl and writes
drafts/case-files/cf-<date>-<beat>-<id>.html. It never overwrites a file.
Sections tagged MACHINE come from the sealed record; NEEDS YOU lines are
blanks. `check` exits 1 while any blank is left or any seal fails its hash.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from field_dossier.case_file import (
    DRAFTS_DIR,
    CaseFileError,
    candidate_leads,
    check_case_file,
    load_record,
    unmark_case_file,
    write_case_file,
)
from field_dossier.store import LEDGER_NAME, OUTPUT_DIR, read_ledger


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", type=Path, default=OUTPUT_DIR / LEDGER_NAME)
    sub = parser.add_subparsers(dest="command", required=True)
    lst = sub.add_parser("list", help="leads that could become case files")
    lst.add_argument("--beat")
    lst.add_argument("--limit", type=int, default=20)
    make = sub.add_parser("make", help="write a case file draft from one lead")
    make.add_argument("record_id")
    make.add_argument("--out-dir", type=Path, default=DRAFTS_DIR)
    check = sub.add_parser("check", help="list what a draft still needs")
    check.add_argument("file", type=Path)
    unmark = sub.add_parser(
        "unmark", help="drop the blank marker from blanks you wrote inside"
    )
    unmark.add_argument("file", type=Path)
    args = parser.parse_args(argv)

    try:
        if args.command == "unmark":
            fixed, keys = unmark_case_file(args.file.read_text(encoding="utf-8"))
            if keys:
                args.file.write_text(fixed, encoding="utf-8")
            print(f"unmarked {len(keys)} blank(s): {', '.join(keys) or 'none'}")
            return 0

        if args.command == "check":
            problems = check_case_file(args.file.read_text(encoding="utf-8"))
            for line in problems:
                print(f"  ✗ {line}")
            print("ready for review" if not problems else f"{len(problems)} to do")
            return 1 if problems else 0

        if not args.ledger.is_file():
            raise CaseFileError(f"no ledger at {args.ledger}; run the dossiers first")
        rows = list(read_ledger(args.ledger))

        if args.command == "list":
            leads = [
                r
                for r in candidate_leads(rows)
                if not args.beat or r.get("beat") == args.beat
            ]
            for r in leads[: args.limit]:
                print(
                    f"{str(r['record_id'])[:12]}  {r.get('analysis_tier')!s:<14}"
                    f"{r.get('beat')!s:<20}{str(r.get('title'))[:60]}"
                )
            print(f"{len(leads)} leads")
            return 0

        path = write_case_file(load_record(rows, args.record_id), args.out_dir)
        print(f"draft: {path}")
        print(f"when it is filled in: python scripts/lead_to_case_file.py check {path}")
        return 0
    except (CaseFileError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
