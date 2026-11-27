"""Build story candidates into the ledger's story_candidates table.

    python -m newsroom.story_builder oregon --session 2025R1 \\
        --cache ~/projects/proc_track/cache/2025R1.json \\
        --baseline-session 2023R1 --baseline-cache ~/projects/proc_track/cache/2023R1.json
    python -m newsroom.story_builder wa-pdc --election-day 2026-11-03
    python -m newsroom.story_builder wsb --days 7

Datasets are sealed into custody first (a new source_registry row, or the one
that already holds the same bytes), and candidates are computed from the sealed
blob, never from the file it was copied from. Nothing is drafted or published.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import psycopg

from newsroom.harlan_eternity.custody import DEFAULT_ARCHIVE_DIR
from newsroom.harlan_eternity.signoff import DEFAULT_DSN
from newsroom.story_builder import oregon_session, store, wa_pdc, world_state_brief
from newsroom.story_builder.models import Candidate

REPO_ROOT = Path(__file__).resolve().parents[2]


def _save(
    conn: psycopg.Connection[Any], candidates: list[Candidate]
) -> list[dict[str, Any]]:
    report = []
    for candidate in candidates:
        candidate_id, added = store.save_candidate(conn, candidate)
        report.append(
            {
                "candidate_id": str(candidate_id),
                "title": candidate.title,
                "trigger": candidate.trigger_kind,
                "records": len(candidate.records),
                "numbers": len(candidate.numbers),
                "added": added,
            }
        )
    return report


def _session(
    conn: Any, key: str, cache: Path, archive_dir: Path
) -> tuple[oregon_session.Session, bool]:
    source, sealed = store.seal_dataset_file(
        conn,
        cache,
        oregon_session.ORIGIN_URL.format(session=key),
        archive_dir=archive_dir,
    )
    blob = store.read_sealed_bytes(source, REPO_ROOT)
    return oregon_session.load_session(key, source, blob), sealed


def run_oregon(conn: Any, args: argparse.Namespace) -> dict[str, Any]:
    session, sealed = _session(
        conn, args.session, Path(args.cache).expanduser(), args.archive_dir
    )
    candidates = [
        oregon_session.where_bills_died(session),
        oregon_session.top_committees(session),
    ]
    sources = {
        args.session: {"source_id": session.source["source_id"], "newly_sealed": sealed}
    }
    skipped: list[str] = []
    if args.baseline_cache:
        baseline, base_sealed = _session(
            conn,
            args.baseline_session,
            Path(args.baseline_cache).expanduser(),
            args.archive_dir,
        )
        sources[args.baseline_session] = {
            "source_id": baseline.source["source_id"],
            "newly_sealed": base_sealed,
        }
        timing = oregon_session.time_to_law(session, baseline)
        if timing is None:
            skipped.append("time-to-law: change below threshold")
        else:
            candidates.append(timing)
    return {
        "sources": sources,
        "candidates": _save(conn, candidates),
        "not_triggered": skipped,
    }


def run_wa_pdc(conn: Any, args: argparse.Namespace) -> dict[str, Any]:
    election_day = date.fromisoformat(args.election_day)
    if args.source_id:
        source, sealed = store.get_source(conn, args.source_id), False
    else:
        source, sealed = store.seal_dataset_url(
            conn, wa_pdc.query_url(election_day), archive_dir=args.archive_dir
        )
    blob = store.read_sealed_bytes(source, REPO_ROOT)
    candidates = [
        wa_pdc.late_money_by_race(source, blob, election_day),
        wa_pdc.top_contributors(source, blob, election_day),
    ]
    return {
        "sources": {"pdc": {"source_id": source["source_id"], "newly_sealed": sealed}},
        "candidates": _save(conn, candidates),
    }


def run_wsb(conn: Any, args: argparse.Namespace) -> dict[str, Any]:
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(UTC)
    candidate = world_state_brief.build(conn, now, args.days)
    if candidate is None:
        return {
            "candidates": [],
            "not_triggered": [
                f"fewer than {world_state_brief.MIN_ITEMS} triage items in the last {args.days} days"
            ],
        }
    return {"candidates": _save(conn, [candidate])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", default=os.environ.get("DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--archive-dir", type=Path, default=DEFAULT_ARCHIVE_DIR)
    commands = parser.add_subparsers(dest="command", required=True)

    oregon = commands.add_parser(
        "oregon", help="Oregon session candidates from a proc_track cache"
    )
    oregon.add_argument("--session", required=True)
    oregon.add_argument("--cache", required=True)
    oregon.add_argument("--baseline-session")
    oregon.add_argument("--baseline-cache")

    pdc = commands.add_parser(
        "wa-pdc", help="WA PDC late contributions before an election"
    )
    pdc.add_argument("--election-day", required=True, help="YYYY-MM-DD")
    pdc.add_argument(
        "--source-id", help="Reuse an already sealed query instead of fetching"
    )

    wsb = commands.add_parser("wsb", help="Weekly World State Brief from spec-1 leads")
    wsb.add_argument("--days", type=int, default=world_state_brief.WINDOW_DAYS)
    wsb.add_argument("--now", help="ISO timestamp the week ends at (default: now)")

    args = parser.parse_args(argv)
    if args.command == "oregon" and bool(args.baseline_cache) != bool(
        args.baseline_session
    ):
        parser.error("--baseline-session and --baseline-cache go together")
    runner = {"oregon": run_oregon, "wa-pdc": run_wa_pdc, "wsb": run_wsb}[args.command]
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        result = runner(conn, args)
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
