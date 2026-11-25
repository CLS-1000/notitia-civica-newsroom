-- Notitia Civica: research leads that still need a primary source.
--
-- An imported lead that clears deduplication but fails triage only because its
-- sources are secondary (no tier 1 or tier 2 source, or no primary and too few
-- independent publishers) lands here instead of being dropped. It is something
-- for the operator to research, never a triage record and never an article:
-- no row here is read by the triage queue, the story builder, the World State
-- Brief or export_verified.py, and the table has no link to articles.
--
-- Rows are not deleted, so a dismissed lead stays known and a re-import of the
-- same spec-1 record adds nothing.

BEGIN;

CREATE TABLE IF NOT EXISTS research_leads (
    lead_id            UUID         PRIMARY KEY,
    adapter_name       TEXT         NOT NULL,
    subject_domain     TEXT         NOT NULL,
    anomaly_score      DOUBLE PRECISION NOT NULL,
    failed_gate        TEXT         NOT NULL,
    failed_reason      TEXT         NOT NULL,
    public_question    TEXT         NOT NULL DEFAULT '',
    paste_ready_prompt TEXT         NOT NULL,
    -- Secondary sources, their tiers, hashes and the importer's provenance.
    receipt            JSONB        NOT NULL DEFAULT '{}'::jsonb,
    analysis_tier      analysis_tier_enum NOT NULL DEFAULT 'rule_based',
    status             TEXT         NOT NULL DEFAULT 'needs_primary_source',
    created_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    decided_at         TIMESTAMPTZ,
    CONSTRAINT research_lead_status_is_known
        CHECK (status IN ('needs_primary_source', 'dismissed', 'promoted')),
    CONSTRAINT research_lead_is_rule_based
        CHECK (analysis_tier = 'rule_based'),
    CONSTRAINT research_lead_gate_is_known
        CHECK (failed_gate IN ('authority', 'corroboration'))
);

CREATE INDEX IF NOT EXISTS research_leads_status_idx
    ON research_leads (status, anomaly_score DESC);

CREATE OR REPLACE FUNCTION block_research_lead_delete() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'research_leads rows are kept; dismiss a lead instead of deleting it';
END;
$$;

DROP TRIGGER IF EXISTS research_leads_no_delete ON research_leads;
CREATE TRIGGER research_leads_no_delete
    BEFORE DELETE ON research_leads
    FOR EACH ROW EXECUTE FUNCTION block_research_lead_delete();

COMMIT;
