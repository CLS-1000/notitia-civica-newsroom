"""Sealing the datasets candidates rest on, and keeping candidates in the ledger.

Writes are additive only: a dataset becomes a new source_registry row (or reuses
the row that already holds the same bytes), and a candidate becomes a new
story_candidates row. A rebuild never overwrites a candidate an editor has
already promoted, held or killed.
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Any, Final

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from newsroom.harlan_eternity.custody import (
    DEFAULT_ARCHIVE_DIR,
    extract_domain,
    fetch_and_seal_source,
    seal_local_file,
)
from newsroom.story_builder.models import Candidate
from spec1_bridge.moby_runner import INSERT_SOURCE, allocate_source_id

Connection = psycopg.Connection[Any]
DECISIONS: Final = ("promoted", "held", "killed")


class StoreError(RuntimeError):
    pass


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def find_sealed(
    conn: Connection, raw_sha256: str, domain: str
) -> dict[str, Any] | None:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT source_id, url, domain, tier::text AS tier, raw_sha256,
                   archive_path, retrieved_at
            FROM source_registry
            WHERE raw_sha256 = %s AND domain = %s
            ORDER BY retrieved_at, source_id
            LIMIT 1
            """,
            (raw_sha256, domain),
        ).fetchone()


def get_source(conn: Connection, source_id: str) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            """
            SELECT source_id, url, domain, tier::text AS tier, raw_sha256,
                   archive_path, retrieved_at
            FROM source_registry WHERE source_id = %s
            """,
            (source_id,),
        ).fetchone()
    if row is None:
        raise StoreError(f"no sealed source {source_id}")
    return row


def _register(conn: Connection, receipt: dict[str, Any]) -> dict[str, Any]:
    conn.execute(
        INSERT_SOURCE,
        (
            receipt["source_id"],
            receipt["url"],
            receipt["domain"],
            receipt["tier"],
            receipt["raw_sha256"],
            receipt["archive_path"],
            receipt["verbatim_text"],
            receipt["retrieved_at"],
        ),
    )
    return get_source(conn, receipt["source_id"])


def seal_dataset_file(
    conn: Connection,
    path: Path,
    origin_url: str,
    *,
    tier: str = "tier_1_primary",
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
) -> tuple[dict[str, Any], bool]:
    """Seal a dataset on disk, or return the source that already holds its bytes.

    Returns (source row, newly sealed).
    """
    digest = file_sha256(path)
    existing = find_sealed(conn, digest, extract_domain(origin_url))
    if existing is not None:
        return existing, False
    receipt = seal_local_file(
        path,
        allocate_source_id(conn),
        tier,
        origin_url,
        archive_dir=archive_dir,
        expected_sha256=digest,
    )
    return _register(conn, dict(receipt)), True


def seal_dataset_url(
    conn: Connection,
    url: str,
    *,
    tier: str = "tier_1_primary",
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    transport: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Fetch a dataset query once and seal it. Returns (source row, newly sealed).

    If identical bytes were sealed before, the new blob is left unregistered and
    the earlier source is reused.
    """
    receipt = dict(
        fetch_and_seal_source(
            url,
            allocate_source_id(conn),
            tier,
            archive_dir=archive_dir,
            transport=transport,
        )
    )
    existing = find_sealed(conn, str(receipt["raw_sha256"]), str(receipt["domain"]))
    if existing is not None:
        return existing, False
    return _register(conn, receipt), True


def read_sealed_bytes(source: dict[str, Any], archive_root: Path) -> bytes:
    """Read a sealed blob and refuse it if it no longer matches its seal."""
    path = Path(source["archive_path"])
    if not path.is_absolute():
        path = archive_root / path
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != source["raw_sha256"]:
        raise StoreError(f"{source['source_id']}: blob does not match its seal")
    return data


# --- Candidates ---------------------------------------------------------------


def save_candidate(conn: Connection, candidate: Candidate) -> tuple[uuid.UUID, bool]:
    """Insert a candidate; an existing one with the same key is left as it is.

    Returns (candidate_id, newly added).
    """
    candidate.validate()
    row = conn.execute(
        """
        INSERT INTO story_candidates
            (candidate_key, builder, trigger_kind, series, stage, title, why_news,
             jurisdiction, topics, thread, source_ids, record_ids, numbers,
             records, caveats)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (candidate_key) DO NOTHING
        RETURNING candidate_id
        """,
        (
            candidate.key,
            candidate.builder,
            candidate.trigger_kind,
            candidate.series,
            candidate.stage,
            candidate.title,
            candidate.why_news,
            candidate.jurisdiction,
            candidate.topics,
            candidate.thread,
            candidate.source_ids,
            candidate.record_ids,
            Jsonb(candidate.number_payload()),
            Jsonb(candidate.record_payload()),
            Jsonb(
                {
                    "notes": candidate.caveats,
                    "table": candidate.table,
                    "question": candidate.question,
                }
            ),
        ),
    ).fetchone()
    if row is not None:
        return row[0], True
    existing = conn.execute(
        "SELECT candidate_id FROM story_candidates WHERE candidate_key = %s",
        (candidate.key,),
    ).fetchone()
    assert existing is not None
    return existing[0], False


_SUMMARY: Final = """
    SELECT c.candidate_id, c.candidate_key, c.builder, c.trigger_kind, c.series,
           c.stage, c.title, c.why_news, c.jurisdiction, c.topics, c.thread,
           c.source_ids, cardinality(c.record_ids) AS record_count, c.numbers,
           c.caveats, c.input_status, c.decision, c.decided_at, c.built_at,
           c.article_id, a.slug AS article_slug, a.status::text AS article_status
    FROM story_candidates c
    LEFT JOIN articles a ON a.article_id = c.article_id
"""


def list_candidates(
    conn: Connection, *, include_killed: bool = False
) -> list[dict[str, Any]]:
    where = "" if include_killed else "WHERE c.decision <> 'killed'"
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"{_SUMMARY} {where} ORDER BY c.decision = 'promoted' DESC, "
            "c.built_at DESC, c.title"
        ).fetchall()


def get_candidate(conn: Connection, candidate_id: uuid.UUID) -> dict[str, Any] | None:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"""
            SELECT summary.*, c.records, c.record_ids
            FROM ({_SUMMARY} WHERE c.candidate_id = %s) AS summary
            JOIN story_candidates c USING (candidate_id)
            """,
            (candidate_id,),
        ).fetchone()


def candidate_for_article(
    conn: Connection, article_id: uuid.UUID
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT candidate_id FROM story_candidates WHERE article_id = %s",
        (article_id,),
    ).fetchone()
    return get_candidate(conn, row[0]) if row else None


def decide(conn: Connection, candidate_id: uuid.UUID, decision: str) -> bool:
    """Promote, hold or kill a candidate. One already drafted stays promoted."""
    if decision not in DECISIONS:
        raise StoreError(f"unknown decision {decision!r}")
    row = conn.execute(
        """
        UPDATE story_candidates SET decision = %s, decided_at = now()
        WHERE candidate_id = %s AND article_id IS NULL
        RETURNING candidate_id
        """,
        (decision, candidate_id),
    ).fetchone()
    return row is not None


def link_article(
    conn: Connection, candidate_id: uuid.UUID, article_id: uuid.UUID
) -> None:
    updated = conn.execute(
        """
        UPDATE story_candidates SET article_id = %s
        WHERE candidate_id = %s AND article_id IS NULL AND decision = 'promoted'
        RETURNING candidate_id
        """,
        (article_id, candidate_id),
    ).fetchone()
    if updated is None:
        raise StoreError("candidate is not promoted or already has a draft")
