#!/usr/bin/env python3
"""Create the ledger database and apply migrations/ in order.

    uv run python scripts/setup_db.py              # uses $DATABASE_URL
    uv run python scripts/setup_db.py --dsn "dbname=radiant_ledger host=localhost"

Run it once on a new machine. The migrations are not re-runnable, so if the
database already holds the ledger tables this script stops and changes nothing.
The server must be PostgreSQL 18 with the vector and pgcrypto extensions
available (the postgresql-18-pgvector package).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = sorted((REPO_ROOT / "migrations").glob("*.sql"))
DEFAULT_DSN = "dbname=radiant_ledger"


def _database_exists(admin_dsn: str, name: str) -> bool:
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        row = admin.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (name,)
        ).fetchone()
    return row is not None


def _has_ledger(dsn: str) -> bool:
    with psycopg.connect(dsn, autocommit=True) as conn:
        row = conn.execute("SELECT to_regclass('public.articles')").fetchone()
    return row is not None and row[0] is not None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dsn",
        default=os.environ.get("DATABASE_URL") or DEFAULT_DSN,
        help="ledger DSN (default: $DATABASE_URL, else %(default)s)",
    )
    args = parser.parse_args(argv)

    name = conninfo_to_dict(args.dsn).get("dbname")
    if not name:
        print("The DSN names no database (dbname=...).", file=sys.stderr)
        return 2
    admin_dsn = make_conninfo(args.dsn, dbname="postgres")

    try:
        if not _database_exists(admin_dsn, str(name)):
            with psycopg.connect(admin_dsn, autocommit=True) as admin:
                admin.execute(
                    sql.SQL("CREATE DATABASE {}").format(sql.Identifier(str(name)))
                )
            print(f"created database {name}")
        elif _has_ledger(args.dsn):
            print(f"database {name} already has the ledger; nothing to do")
            return 0

        with psycopg.connect(args.dsn, autocommit=True) as conn:
            encoding = conn.execute("SHOW server_encoding").fetchone()
            if encoding is None or encoding[0] != "UTF8":
                print(
                    f"server encoding is {encoding[0] if encoding else '?'}; "
                    "the ledger needs UTF8",
                    file=sys.stderr,
                )
                return 1
            for migration in MIGRATIONS:
                conn.execute(migration.read_text(encoding="utf-8").encode())
                print(f"applied {migration.name}")
    except psycopg.Error as exc:
        print(f"database setup failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
