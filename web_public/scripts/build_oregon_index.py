"""Build the Oregon Civic Tracker index from the signed 2025R1 cards.

Reads the cards and summary.json already published at oregon/<session>/ in the
Pages checkout (default ~/notitia-civica) and writes a compact index the tracker
page renders. It refuses to write anything if the cards disagree with the
summary: the counts per outcome, the total, the vetoed list, and that every card
is verified and carries a chain record. Nothing is computed here that the
summary does not already state, apart from the chamber, which is the measure
prefix (H* = House, S* = Senate).

    python3 scripts/build_oregon_index.py [--source DIR] [--session 2025R1]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Final

HERE: Final = Path(__file__).resolve().parent
DEFAULT_SOURCE: Final = Path.home() / "notitia-civica" / "oregon"
DEFAULT_OUT: Final = HERE.parent / "src" / "data" / "oregon"
COLUMNS: Final = (
    "id",
    "measure",
    "chamber",
    "outcome",
    "outcome_label",
    "title",
    "last_action",
)


class IndexError_(RuntimeError):
    pass


def chamber_of(measure_id: str) -> str:
    if measure_id.startswith("H"):
        return "House"
    if measure_id.startswith("S"):
        return "Senate"
    raise IndexError_(f"{measure_id}: prefix is neither House nor Senate")


def build(session_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    summary_bytes = (session_dir / "summary.json").read_bytes()
    summary = json.loads(summary_bytes)
    cards = sorted((session_dir / "cards").glob("*.json"))

    rows: list[list[str]] = []
    outcomes: Counter[str] = Counter()
    vetoed: list[str] = []
    problems: list[str] = []
    for path in cards:
        card = json.loads(path.read_text(encoding="utf8"))
        measure_id = card["measure_id"]
        if path.stem != measure_id:
            problems.append(
                f"{path.name}: file name does not match measure_id {measure_id}"
            )
        if card.get("verified") is not True:
            problems.append(f"{measure_id}: card is not verified")
        if not (card.get("record") or {}).get("finding_hash"):
            problems.append(f"{measure_id}: card has no chain record")
        if card["session"] != summary["session"]:
            problems.append(
                f"{measure_id}: session {card['session']} != {summary['session']}"
            )
        outcomes[card["outcome"]] += 1
        if card["outcome"] == "vetoed":
            vetoed.append(card["measure"])
        rows.append(
            [
                measure_id,
                card["measure"],
                chamber_of(measure_id),
                card["outcome"],
                card["outcome_label"],
                card["title"],
                card.get("last_action_date") or "",
            ]
        )

    if len(rows) != summary["measures_published"]:
        problems.append(
            f"{len(rows)} cards but summary says {summary['measures_published']} published"
        )
    if dict(outcomes) != summary["outcomes"]:
        problems.append(
            f"outcome counts {dict(outcomes)} != summary {summary['outcomes']}"
        )
    if sorted(vetoed) != sorted(summary["vetoed"]):
        problems.append(
            f"vetoed cards {sorted(vetoed)} != summary {sorted(summary['vetoed'])}"
        )
    if summary.get("measures_withheld", 0) != 0 or summary.get("withheld"):
        problems.append(
            "summary lists withheld measures; the tracker does not show withheld rows"
        )
    if summary.get("demo_key"):
        problems.append("summary is signed with a demo key")
    if problems:
        raise IndexError_("; ".join(problems))

    digest = "sha256:" + hashlib.sha256(summary_bytes).hexdigest()
    index = {
        "session": summary["session"],
        "built_at": summary["built_at"],
        "summary_sha256": digest,
        "columns": list(COLUMNS),
        "rows": rows,
    }
    return {**summary, "summary_sha256": digest}, index


def write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    temp = path.with_suffix(".tmp")
    temp.write_text(text, encoding="utf8")
    temp.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--session", default="2025R1")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    try:
        summary, index = build(args.source / args.session)
    except (OSError, KeyError, ValueError, IndexError_) as error:
        print(f"oregon index: refused: {error}", file=sys.stderr)
        return 1
    write(args.out / args.session / "summary.json", summary)
    write(args.out / args.session / "measures.json", index)
    print(
        f"oregon index: {len(index['rows'])} measures, outcomes {summary['outcomes']}, "
        f"summary {summary['summary_sha256'][:19]}…"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
