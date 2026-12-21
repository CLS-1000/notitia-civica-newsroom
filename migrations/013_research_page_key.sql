-- Notitia Civica: research leads keyed on the page, with a sightings count.
--
-- spec-1 writes a new record every time a run sees the same article, and each
-- record used to become its own research lead: the Dec 20 import added 11,851
-- leads for 1,021 pages. The importer now skips a page it already holds and
-- counts the repeat here instead of adding a row.
--
--   page_url      the page's canonical address (spec1_bridge/page_address.py)
--   sightings     how many spec-1 records have pointed at this page
--   last_seen_at  when the latest of those was imported
--
-- page_url is filled for new leads by the importer and for existing leads by
-- scripts/dedupe_research_leads.py, which also marks the extra copies
-- dismissed. It is not unique: dismissed copies keep their address, and rows
-- are never deleted.

BEGIN;

ALTER TABLE research_leads
    ADD COLUMN IF NOT EXISTS page_url     TEXT,
    ADD COLUMN IF NOT EXISTS sightings    INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'research_lead_sightings_positive'
    ) THEN
        ALTER TABLE research_leads
            ADD CONSTRAINT research_lead_sightings_positive CHECK (sightings >= 1);
    END IF;
END;
$$;

CREATE INDEX IF NOT EXISTS research_leads_page_idx
    ON research_leads (page_url, created_at);

COMMIT;
