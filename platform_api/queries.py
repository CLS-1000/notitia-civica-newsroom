"""Every SQL statement the gateway runs. All values are bound parameters."""

from __future__ import annotations

from typing import Final

# The three publication gates, as trg_enforce_publication_gates enforces them,
# repeated in every public read so nothing unpublished can leak even if a row
# were somehow marked published another way.
ARTICLE_IS_PUBLISHED: Final = """
    a.status = 'published'
    AND a.analysis_tier = 'llm_verified'
    AND a.human_approved IS TRUE
    AND a.editorial_proof_hash IS NOT NULL
    AND a.retracted_at IS NULL
"""

EDITION_IS_PUBLISHED: Final = """
    e.status = 'published'
    AND e.analysis_tier = 'llm_verified'
    AND e.human_approved IS TRUE
    AND e.editorial_proof_hash IS NOT NULL
"""

# One series per article (its first candidate), so an article linked to two
# candidates is listed once. A published article with no candidate is a FACT
# BRIEF: listed under "all" and "fact-brief", never under a named edition.
BRIEFS: Final = f"""
    SELECT a.article_id::text AS article_id, a.slug, a.headline, a.deck,
           a.section, a.badge_type, a.published_at, a.editorial_proof_hash,
           a.body_markdown, a.source_ids, sc.series
      FROM articles a
      LEFT JOIN LATERAL (
            SELECT c.series FROM story_candidates c
             WHERE c.article_id = a.article_id
             ORDER BY c.built_at, c.candidate_id
             LIMIT 1
      ) sc ON true
     WHERE {ARTICLE_IS_PUBLISHED}
       AND (
            %(edition)s::text = 'all'
            OR (%(edition)s::text = 'fact-brief' AND sc.series IS NULL)
            OR sc.series = %(edition)s::text
       )
     ORDER BY a.published_at DESC, a.slug
     LIMIT %(limit)s
"""

DOSSIERS: Final = f"""
    SELECT e.dossier_id, e.beat, e.edition_date, e.run_id, e.html_sha256,
           e.record_count, e.verified_count, e.summary, e.editorial_proof_hash,
           e.published_at
      FROM field_dossier_editions e
     WHERE {EDITION_IS_PUBLISHED}
       AND (%(beat)s::text IS NULL OR e.beat = %(beat)s::text)
       AND e.published_at <= %(published_before)s
     ORDER BY e.published_at DESC
     LIMIT %(limit)s
"""

DOSSIER: Final = f"""
    SELECT e.dossier_id, e.beat, e.edition_date, e.run_id, e.html_sha256,
           e.record_count, e.verified_count, e.summary, e.editorial_proof_hash,
           e.published_at
      FROM field_dossier_editions e
     WHERE e.dossier_id = %(dossier_id)s AND {EDITION_IS_PUBLISHED}
"""

PUBLISHED_RUN_IDS: Final = f"""
    SELECT e.run_id, e.dossier_id FROM field_dossier_editions e WHERE {EDITION_IS_PUBLISHED}
"""

SOURCE: Final = """
    SELECT source_id, url, domain, tier::text AS tier, raw_sha256, archive_path,
           retrieved_at, tier_review_flagged
      FROM source_registry
     WHERE source_id = %(source_id)s
"""

CITED_BY: Final = f"""
    SELECT a.slug, a.headline, a.published_at
      FROM articles a
     WHERE %(source_id)s = ANY(a.source_ids) AND {ARTICLE_IS_PUBLISHED}
     ORDER BY a.published_at DESC
"""

GATEPOST_IMPORT: Final = """
    SELECT decomposition_receipt
      FROM triage_records
     WHERE adapter_name = 'gatepost_importer' AND %(source_id)s = ANY(source_ids)
     ORDER BY created_at DESC
     LIMIT 1
"""

WATCHES: Final = """
    SELECT watch_id::text AS watch_id, kind, value, sources, created_at
      FROM user_watches
     WHERE account_id = %(account_id)s AND removed_at IS NULL
     ORDER BY created_at
"""

INSERT_WATCH: Final = """
    INSERT INTO user_watches (watch_id, account_id, kind, value, sources)
    VALUES (%(watch_id)s, %(account_id)s, %(kind)s, %(value)s, %(sources)s)
    RETURNING watch_id::text AS watch_id, kind, value, sources, created_at
"""

REMOVE_WATCH: Final = """
    UPDATE user_watches SET removed_at = now()
     WHERE watch_id = %(watch_id)s AND account_id = %(account_id)s AND removed_at IS NULL
    RETURNING watch_id::text AS watch_id
"""

PDX1_ENTITY_COUNTS: Final = """
    SELECT ir.source AS source, re.entity_id AS entity_id, count(*) AS records
      FROM record_entities re
      JOIN intelligence_records ir ON ir.record_id = re.record_id
     WHERE ir.source IN ('ORESTAR', 'OLIS', 'WA_PDC')
     GROUP BY ir.source, re.entity_id
     ORDER BY ir.source, records DESC, re.entity_id
"""
