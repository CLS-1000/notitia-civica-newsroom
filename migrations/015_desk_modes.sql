-- Notitia Civica: manual and automated desk modes, and the editor's first sign-off.
--
-- In manual mode the editor starts every step. In automated mode the editor
-- signs a story in ("this belongs on the desk"), the desk drafts it and fills
-- in the form, and the editor signs it out on the Editorial Desk as before.
-- The second signature is the existing sign-off (articles.human_approved and
-- editorial_proof_hash); nothing here changes it.
--
-- desk_settings    one row: which mode the desk is in, and who set it when
-- desk_admissions  one row per story signed in: who, when, and how far the desk
--                  has got. The signature is never changed or deleted.
--
-- Admission states:
--   filling    the desk is drafting it and filling in the form
--   filled     done; the draft waits for the editor's final sign-off
--   needs_you  the desk could not finish; detail says why

BEGIN;

CREATE TABLE IF NOT EXISTS desk_settings (
    only_row    BOOLEAN      PRIMARY KEY DEFAULT true,
    mode        TEXT         NOT NULL DEFAULT 'manual',
    changed_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT desk_settings_has_one_row CHECK (only_row),
    CONSTRAINT desk_mode_is_known CHECK (mode IN ('manual', 'automated'))
);

INSERT INTO desk_settings (only_row) VALUES (true) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS desk_admissions (
    admission_id  UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    origin        TEXT         NOT NULL,
    target_id     UUID         NOT NULL,
    editor_name   TEXT         NOT NULL,
    signed_in_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    state         TEXT         NOT NULL DEFAULT 'filling',
    detail        TEXT         NOT NULL DEFAULT '',
    filled_fields TEXT[]       NOT NULL DEFAULT '{}',
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT desk_admission_origin_is_known CHECK (origin IN ('lead', 'candidate')),
    CONSTRAINT desk_admission_state_is_known
        CHECK (state IN ('filling', 'filled', 'needs_you')),
    CONSTRAINT desk_admission_names_editor CHECK (btrim(editor_name) <> ''),
    CONSTRAINT desk_admission_is_unique UNIQUE (origin, target_id)
);

CREATE INDEX IF NOT EXISTS desk_admissions_state_idx
    ON desk_admissions (state, updated_at DESC);

CREATE OR REPLACE FUNCTION keep_desk_admission() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION 'desk_admissions is a record of signatures; rows are never deleted';
    END IF;
    IF (NEW.admission_id, NEW.origin, NEW.target_id, NEW.editor_name, NEW.signed_in_at)
       IS DISTINCT FROM
       (OLD.admission_id, OLD.origin, OLD.target_id, OLD.editor_name, OLD.signed_in_at)
    THEN
        RAISE EXCEPTION 'the first sign-off on a story is never changed';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS desk_admissions_keep ON desk_admissions;
CREATE TRIGGER desk_admissions_keep
    BEFORE UPDATE OR DELETE ON desk_admissions
    FOR EACH ROW EXECUTE FUNCTION keep_desk_admission();

DROP TRIGGER IF EXISTS desk_admissions_no_truncate ON desk_admissions;
CREATE TRIGGER desk_admissions_no_truncate
    BEFORE TRUNCATE ON desk_admissions
    FOR EACH STATEMENT EXECUTE FUNCTION keep_desk_admission();

COMMIT;
