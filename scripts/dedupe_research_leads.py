#!/usr/bin/env python3
"""Collapse research leads that point at the same page. Dry run unless --apply.

Groups every research lead by its page (spec1_bridge.page_address) and, for
each page with more than one lead, keeps the earliest and marks the rest
dismissed. The kept lead's sightings becomes the number of leads that pointed
at the page. Rows are never deleted; a lead already dismissed or promoted is
left as it is, and a page whose lead was promoted keeps that one.

Needs migration 013 (research_leads.page_url and sightings) before --apply.
Without --apply it only reads, opening a read-only transaction, and prints
what it would change.

    python scripts/dedupe_research_leads.py                 # dry run
    python scripts/dedupe_research_leads.py --apply         # write the changes
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from spec1_bridge.page_address import page_address

DEFAULT_DSN = os.environ.get("DATABASE_URL", "dbname=radiant_ledger")
PENDING = "needs_primary_source"


@dataclass
class Plan:
    """What --apply would do."""

    leads: int = 0
    pages: int = 0
    keep: dict[str, str] = field(default_factory=dict)  # page -> kept lead_id
    sightings: dict[str, int] = field(default_factory=dict)  # kept lead_id -> n
    dismiss: list[str] = field(default_factory=list)
    page_of: dict[str, str] = field(default_factory=dict)  # lead_id -> page
    by_source: Counter[str] = field(default_factory=Counter)  # source -> dismissed

    def summary(self) -> dict[str, Any]:
        return {
            "leads": self.leads,
            "pages": self.pages,
            "to_dismiss": len(self.dismiss),
            "duplicate_rate": round(len(self.dismiss) / self.leads, 3)
            if self.leads
            else 0.0,
            "dismiss_by_source": dict(self.by_source.most_common()),
        }


def _priority(row: dict[str, Any]) -> tuple[int, Any, str]:
    """Keep a promoted lead first, then the earliest; lead_id breaks ties."""
    return (0 if row["status"] == "promoted" else 1, row["created_at"], row["lead_id"])


def plan(rows: list[dict[str, Any]]) -> Plan:
    result = Plan(leads=len(rows))
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if not row["origin_url"]:
            continue
        page = page_address(str(row["origin_url"]))
        result.page_of[row["lead_id"]] = page
        groups[page].append(row)
    result.pages = len(groups)
    for page, members in groups.items():
        members.sort(key=_priority)
        kept = members[0]
        result.keep[page] = kept["lead_id"]
        result.sightings[kept["lead_id"]] = len(members)
        for row in members[1:]:
            if row["status"] == PENDING:
                result.dismiss.append(row["lead_id"])
                result.by_source[row["source"] or "(unnamed)"] += 1
    return result


_READ_SQL = """
    SELECT lead_id::text AS lead_id, status, created_at,
           receipt -> 'artifacts' -> 0 ->> 'origin_url' AS origin_url,
           coalesce(receipt -> 'artifacts' -> 0 -> 'metadata' ->> 'signal_source',
                    adapter_name) AS source
    FROM research_leads
"""


def read_rows(conn: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(_READ_SQL).fetchall()


def has_page_column(conn: psycopg.Connection[Any]) -> bool:
    row = conn.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'research_leads' AND column_name = 'sightings'"
    ).fetchone()
    return row is not None


def apply(conn: psycopg.Connection[Any], result: Plan) -> None:
    """Write the plan in one transaction: addresses, sightings, dismissals."""
    with conn.transaction():
        conn.cursor().executemany(
            "UPDATE research_leads SET page_url = %s WHERE lead_id = %s::uuid",
            [(page, lead_id) for lead_id, page in result.page_of.items()],
        )
        conn.cursor().executemany(
            "UPDATE research_leads SET sightings = %s WHERE lead_id = %s::uuid",
            [(n, lead_id) for lead_id, n in result.sightings.items()],
        )
        conn.cursor().executemany(
            "UPDATE research_leads SET status = 'dismissed', decided_at = now() "
            "WHERE lead_id = %s::uuid AND status = %s",
            [(lead_id, PENDING) for lead_id in result.dismiss],
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", default=DEFAULT_DSN)
    parser.add_argument(
        "--apply", action="store_true", help="write the changes (default: dry run)"
    )
    args = parser.parse_args(argv)

    with psycopg.connect(args.dsn) as conn:
        if not args.apply:
            conn.read_only = True
        result = plan(read_rows(conn))
        summary = result.summary() | {"applied": False}
        if args.apply:
            if not has_page_column(conn):
                print(
                    "research_leads has no page_url/sightings yet: apply "
                    "migrations/013_research_page_key.sql first.",
                    file=sys.stderr,
                )
                return 2
            apply(conn, result)
            summary["applied"] = True
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
