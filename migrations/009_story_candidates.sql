-- Notitia Civica: story candidates built from groups of records.
--
-- A candidate is unverified input for the desk, never an article. It groups two
-- or more records (one record alone stays in the record feed), and every number
-- it proposes carries the IDs of the records it was computed from. Promoting a
-- candidate only lets the editor draft it; publication still runs through the
-- desk's gates and sign-off.

BEGIN;

CREATE TABLE IF NOT EXISTS story_candidates (
    candidate_id   UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    -- Deterministic: builder, dataset hash and story, so a rebuild over the same
    -- sealed data finds the same candidate instead of adding a copy.
    candidate_key  TEXT         NOT NULL UNIQUE,
    builder        TEXT         NOT NULL,
    trigger_kind   TEXT         NOT NULL,
    series         TEXT         NOT NULL,
    stage          TEXT         NOT NULL,
    title          TEXT         NOT NULL,
    why_news       TEXT         NOT NULL,
    jurisdiction   TEXT,
    topics         TEXT[]       NOT NULL DEFAULT '{}',
    thread         TEXT,
    source_ids     VARCHAR(32)[] NOT NULL,
    record_ids     TEXT[]       NOT NULL,
    numbers        JSONB        NOT NULL,
    records        JSONB        NOT NULL,
    caveats        JSONB        NOT NULL DEFAULT '[]'::jsonb,
    input_status   TEXT         NOT NULL DEFAULT 'unverified_input',
    decision       TEXT         NOT NULL DEFAULT 'new',
    decided_at     TIMESTAMPTZ,
    article_id     UUID         REFERENCES articles (article_id),
    built_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT candidate_trigger_is_known
        CHECK (trigger_kind IN ('change', 'pattern', 'comparison')),
    CONSTRAINT candidate_decision_is_known
        CHECK (decision IN ('new', 'promoted', 'held', 'killed')),
    CONSTRAINT candidate_is_unverified_input
        CHECK (input_status = 'unverified_input'),
    CONSTRAINT candidate_says_why
        CHECK (btrim(why_news) <> '' AND btrim(title) <> ''),
    CONSTRAINT candidate_has_a_source
        CHECK (cardinality(source_ids) >= 1),
    -- A single record is never a story.
    CONSTRAINT candidate_groups_records
        CHECK (cardinality(record_ids) >= 2),
    -- No number without a record ID.
    CONSTRAINT candidate_numbers_cite_records CHECK (
        jsonb_typeof(numbers) = 'array'
        AND jsonb_array_length(numbers) >= 1
        AND NOT jsonb_path_exists(numbers, '$[*] ? (!exists(@.record_ids[0]))')
    ),
    CONSTRAINT candidate_decision_is_dated
        CHECK ((decision = 'new') = (decided_at IS NULL))
);

CREATE INDEX IF NOT EXISTS story_candidates_decision_idx
    ON story_candidates (decision, built_at DESC);

COMMIT;
