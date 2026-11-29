"""Connections to radiant_ledger: READ ONLY for every read, a transaction for writes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

Connection = psycopg.Connection[dict[str, Any]]


class Database:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    @contextmanager
    def read(self) -> Iterator[Connection]:
        """A connection whose transaction is READ ONLY: no read route can write."""
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            conn.read_only = True  # must be set before the transaction opens
            with conn.transaction():
                yield conn

    @contextmanager
    def write(self) -> Iterator[Connection]:
        with (
            psycopg.connect(self.dsn, row_factory=dict_row) as conn,
            conn.transaction(),
        ):
            yield conn
