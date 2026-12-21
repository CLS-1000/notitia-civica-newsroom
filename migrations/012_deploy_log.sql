-- Notitia Civica: one row per Publish & Deploy run.
--
-- The desk used to keep only the last run in memory, so a restart forgot that a
-- deploy had failed. Each finished run (from the desk button or either
-- publish-sync runner) now adds one row here: when it ran, how it ended, which
-- signed articles it set out to publish, and a short error. The [Guide] panel
-- reads this table, read-only, to mark a signed story as "sync failed".
--
-- article_ids are the articles that were signed when the run started, the set
-- the export would publish. A run that stops at the sign-off preflight still
-- names them, so its failure counts against them.
--
-- result:
--   ok       every step passed and the push landed (or there was nothing new)
--   failed   a step failed; later steps were skipped
--   skipped  the run copied the build but pushing was turned off
--
-- Rows are a history: they are never updated or deleted.

BEGIN;

CREATE TABLE IF NOT EXISTS deploy_log (
    deploy_id    BIGINT       GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at   TIMESTAMPTZ  NOT NULL,
    finished_at  TIMESTAMPTZ  NOT NULL,
    result       TEXT         NOT NULL,
    article_ids  UUID[]       NOT NULL DEFAULT '{}',
    commit_sha   TEXT,
    error        TEXT         NOT NULL DEFAULT '',
    CONSTRAINT deploy_log_result_is_known
        CHECK (result IN ('ok', 'failed', 'skipped')),
    CONSTRAINT deploy_log_error_is_short
        CHECK (char_length(error) <= 500),
    CONSTRAINT deploy_log_finishes_after_start
        CHECK (finished_at >= started_at)
);

CREATE INDEX IF NOT EXISTS deploy_log_finished_idx
    ON deploy_log (result, finished_at DESC);

CREATE OR REPLACE FUNCTION block_deploy_log_change() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'deploy_log is a history; rows are never updated or deleted';
END;
$$;

DROP TRIGGER IF EXISTS deploy_log_no_change ON deploy_log;
CREATE TRIGGER deploy_log_no_change
    BEFORE UPDATE OR DELETE ON deploy_log
    FOR EACH ROW EXECUTE FUNCTION block_deploy_log_change();

DROP TRIGGER IF EXISTS deploy_log_no_truncate ON deploy_log;
CREATE TRIGGER deploy_log_no_truncate
    BEFORE TRUNCATE ON deploy_log
    FOR EACH STATEMENT EXECUTE FUNCTION block_deploy_log_change();

COMMIT;
