-- Notitia Civica: platform gateway state (accounts, API keys, Stripe, watches)
-- and the Field Dossier edition ledger with its own publication gate.
--
-- The gateway (platform_api/) reads published items and keeps subscriber state
-- here. It never writes to articles, and nothing in this file loosens
-- trg_enforce_publication_gates.
--
-- Tiers are set on the server only: platform_accounts.tier is written by the
-- Stripe webhook handler from a signature-verified event (or by an operator),
-- never from anything a client sends.
--
-- Field Dossier editions are a separate product from the World State Brief and
-- share no table with it. An edition can be published only through the same
-- three gates as an article: analysis_tier llm_verified, human_approved, and an
-- editorial proof hash. The gate is enforced by a trigger that fails closed.

BEGIN;

CREATE TABLE IF NOT EXISTS platform_accounts (
    account_id          UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    display_name        TEXT         NOT NULL DEFAULT '',
    tier                TEXT         NOT NULL DEFAULT 'free',
    stripe_customer_id  TEXT         UNIQUE,
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    tier_changed_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT platform_account_tier_is_known
        CHECK (tier IN ('free', 'pro', 'team'))
);

-- Only the SHA-256 of a key is stored; the key itself is shown once, at issue.
CREATE TABLE IF NOT EXISTS platform_api_keys (
    key_id      UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id  UUID         NOT NULL REFERENCES platform_accounts (account_id),
    key_sha256  CHAR(64)     NOT NULL UNIQUE,
    label       TEXT         NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    revoked_at  TIMESTAMPTZ,
    CONSTRAINT platform_api_key_hash_is_hex
        CHECK (key_sha256 ~ '^[0-9a-f]{64}$')
);

-- Subscription state as Stripe last reported it (test mode only).
CREATE TABLE IF NOT EXISTS stripe_subscriptions (
    subscription_id     TEXT         PRIMARY KEY,
    account_id          UUID         NOT NULL REFERENCES platform_accounts (account_id),
    stripe_customer_id  TEXT         NOT NULL,
    price_id            TEXT         NOT NULL,
    tier                TEXT         NOT NULL,
    status              TEXT         NOT NULL,
    current_period_end  TIMESTAMPTZ,
    livemode            BOOLEAN      NOT NULL DEFAULT false,
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT stripe_subscription_tier_is_known
        CHECK (tier IN ('free', 'pro', 'team')),
    CONSTRAINT stripe_subscription_is_test_mode
        CHECK (livemode = false)
);

-- Every verified webhook event, once: the event id makes handling idempotent.
CREATE TABLE IF NOT EXISTS stripe_events (
    event_id        TEXT         PRIMARY KEY,
    event_type      TEXT         NOT NULL,
    payload_sha256  CHAR(64)     NOT NULL,
    received_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS user_watches (
    watch_id    UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id  UUID         NOT NULL REFERENCES platform_accounts (account_id),
    kind        TEXT         NOT NULL,
    value       TEXT         NOT NULL,
    sources     TEXT[]       NOT NULL DEFAULT '{proc_track,pdx1,lead_hunter}',
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    removed_at  TIMESTAMPTZ,
    CONSTRAINT user_watch_kind_is_known
        CHECK (kind IN ('keyword', 'jurisdiction', 'commodity')),
    CONSTRAINT user_watch_value_is_set
        CHECK (length(btrim(value)) BETWEEN 1 AND 200),
    CONSTRAINT user_watch_sources_are_known
        CHECK (sources <@ ARRAY['proc_track', 'pdx1', 'lead_hunter']::TEXT[]
               AND cardinality(sources) > 0)
);

CREATE INDEX IF NOT EXISTS user_watches_account_idx
    ON user_watches (account_id) WHERE removed_at IS NULL;

-- Field Dossier editions. The broadsheet HTML and its records stay in the
-- field_dossiers.jsonl ledger and SQLite table; this row is what is published.
CREATE TABLE IF NOT EXISTS field_dossier_editions (
    edition_id            UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    dossier_id            TEXT         NOT NULL UNIQUE,
    beat                  TEXT         NOT NULL,
    edition_date          DATE         NOT NULL,
    run_id                TEXT         NOT NULL,
    html_sha256           CHAR(64)     NOT NULL,
    record_count          INTEGER      NOT NULL DEFAULT 0,
    verified_count        INTEGER      NOT NULL DEFAULT 0,
    summary               TEXT         NOT NULL DEFAULT '',
    analysis_tier         analysis_tier_enum NOT NULL DEFAULT 'rule_based',
    status                pub_status_enum    NOT NULL DEFAULT 'drafting',
    human_approved        BOOLEAN      NOT NULL DEFAULT false,
    editor_name           TEXT,
    editorial_proof_hash  CHAR(64),
    signed_at             TIMESTAMPTZ,
    published_at          TIMESTAMPTZ,
    created_at            TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT field_dossier_beat_is_known
        CHECK (beat IN ('geology_mining', 'ghost_towns_trails', 'sacred_heritage',
                        'uap_ancient', 'folklore_haunted', 'esoteric_systems'))
);

CREATE INDEX IF NOT EXISTS field_dossier_editions_published_idx
    ON field_dossier_editions (beat, published_at DESC) WHERE status = 'published';

CREATE OR REPLACE FUNCTION enforce_dossier_publication_gates() RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    failed_gates TEXT[] := '{}';
BEGIN
    IF NEW.status IS DISTINCT FROM 'published' THEN
        RETURN NEW;
    END IF;

    -- Fail closed, exactly as trg_enforce_publication_gates does for articles.
    IF NEW.analysis_tier IS DISTINCT FROM 'llm_verified' THEN
        failed_gates := failed_gates || 'analysis_tier must be llm_verified'::TEXT;
    END IF;

    IF NEW.human_approved IS NOT TRUE THEN
        failed_gates := failed_gates || 'human_approved must be TRUE'::TEXT;
    END IF;

    IF NEW.editorial_proof_hash IS NULL THEN
        failed_gates := failed_gates || 'editorial_proof_hash must be set'::TEXT;
    END IF;

    IF cardinality(failed_gates) > 0 THEN
        RAISE EXCEPTION 'publication blocked for dossier %: %',
            NEW.dossier_id, array_to_string(failed_gates, '; ')
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'enforce_dossier_publication_gates';
    END IF;

    NEW.published_at := COALESCE(NEW.published_at, now());
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_enforce_dossier_publication_gates ON field_dossier_editions;
CREATE TRIGGER trg_enforce_dossier_publication_gates
    BEFORE INSERT OR UPDATE ON field_dossier_editions
    FOR EACH ROW EXECUTE FUNCTION enforce_dossier_publication_gates();

COMMIT;
