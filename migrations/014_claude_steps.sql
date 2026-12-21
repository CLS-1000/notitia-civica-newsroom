-- Notitia Civica: the Claude step, by hand or by itself, kept with the record.
--
-- A draft starts with one request to Claude: the drafting instructions, the
-- lead or candidate, and its sealed sources. With no API key the editor runs
-- that request by hand and pastes the reply into the desk; with a key the desk
-- runs it itself. Either way the request, every reply and its checks are kept
-- here, and the draft records which step made it, so the ledger shows whether
-- a person or the API ran the step.
--
-- claude_steps        one row per request (lead or candidate, report or
--                     editorial, and the exact request text)
-- claude_step_replies every reply, pasted or automatic, with what the checks
--                     found; never updated or deleted
-- articles.claude_step_id  the step whose reply became the draft
--
-- Step states:
--   by_hand           waiting for the editor to paste Claude's reply
--   reply_rejected    the last reply failed a check; still waiting
--   automatic_failed  the desk could not run the step itself; waiting by hand
--   drafted           a reply passed and the draft exists
--   out_of_date       the record's request changed; a newer step replaces it

BEGIN;

CREATE TABLE IF NOT EXISTS claude_steps (
    step_id        UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    origin         TEXT         NOT NULL,
    target_id      UUID         NOT NULL,
    kind           TEXT         NOT NULL,
    request_hash   TEXT         NOT NULL,
    request_text   TEXT         NOT NULL,
    source_ids     TEXT[]       NOT NULL,
    state          TEXT         NOT NULL DEFAULT 'by_hand',
    state_detail   TEXT         NOT NULL DEFAULT '',
    article_id     UUID         REFERENCES articles (article_id),
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT claude_step_origin_is_known CHECK (origin IN ('lead', 'candidate')),
    CONSTRAINT claude_step_kind_is_known CHECK (kind IN ('report', 'editorial')),
    CONSTRAINT claude_step_state_is_known CHECK (
        state IN ('by_hand', 'reply_rejected', 'automatic_failed', 'drafted',
                  'out_of_date')
    ),
    CONSTRAINT claude_step_drafted_has_article CHECK (
        (state = 'drafted') = (article_id IS NOT NULL)
    ),
    CONSTRAINT claude_step_request_is_unique UNIQUE (origin, target_id, kind, request_hash)
);

CREATE INDEX IF NOT EXISTS claude_steps_state_idx
    ON claude_steps (state, updated_at DESC);
CREATE INDEX IF NOT EXISTS claude_steps_target_idx
    ON claude_steps (origin, target_id, kind);

CREATE TABLE IF NOT EXISTS claude_step_replies (
    reply_id     UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    step_id      UUID         NOT NULL REFERENCES claude_steps (step_id),
    ran_by       TEXT         NOT NULL,
    editor_name  TEXT,
    reply_text   TEXT         NOT NULL,
    passed       BOOLEAN      NOT NULL,
    problems     JSONB        NOT NULL DEFAULT '[]'::jsonb,
    received_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT claude_reply_ran_by_is_known
        CHECK (ran_by IN ('by_hand', 'automatic', 'imported')),
    CONSTRAINT claude_reply_by_hand_names_editor
        CHECK (ran_by <> 'by_hand' OR coalesce(btrim(editor_name), '') <> '')
);

CREATE INDEX IF NOT EXISTS claude_step_replies_step_idx
    ON claude_step_replies (step_id, received_at DESC);

CREATE OR REPLACE FUNCTION block_claude_reply_change() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'claude_step_replies is a record; replies are never changed or deleted';
END;
$$;

DROP TRIGGER IF EXISTS claude_step_replies_no_change ON claude_step_replies;
CREATE TRIGGER claude_step_replies_no_change
    BEFORE UPDATE OR DELETE ON claude_step_replies
    FOR EACH ROW EXECUTE FUNCTION block_claude_reply_change();

CREATE OR REPLACE FUNCTION block_claude_step_delete() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'claude_steps rows are kept; a step is replaced, never deleted';
END;
$$;

DROP TRIGGER IF EXISTS claude_steps_no_delete ON claude_steps;
CREATE TRIGGER claude_steps_no_delete
    BEFORE DELETE ON claude_steps
    FOR EACH ROW EXECUTE FUNCTION block_claude_step_delete();

DROP TRIGGER IF EXISTS claude_step_replies_no_truncate ON claude_step_replies;
CREATE TRIGGER claude_step_replies_no_truncate
    BEFORE TRUNCATE ON claude_step_replies
    FOR EACH STATEMENT EXECUTE FUNCTION block_claude_reply_change();

DROP TRIGGER IF EXISTS claude_steps_no_truncate ON claude_steps;
CREATE TRIGGER claude_steps_no_truncate
    BEFORE TRUNCATE ON claude_steps
    FOR EACH STATEMENT EXECUTE FUNCTION block_claude_step_delete();

ALTER TABLE articles
    ADD COLUMN IF NOT EXISTS claude_step_id UUID REFERENCES claude_steps (step_id);

COMMIT;
