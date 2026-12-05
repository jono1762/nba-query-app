-- The web API's own records, kept apart from the NBA stats in an "app" schema:
-- how many questions each visitor (and everyone together) has asked, and saved
-- answers to questions already asked (see nba_query_app/api/).
--
-- A new NOLOGIN role, nba_api, reads and writes these, and may read nba.meta (its
-- data_version is the cache key). It can't touch the rest of the stats, and
-- nba_reader, which AI-written SQL runs as, can't see the app schema at all.
-- Each environment creates its own login user in nba_api, as with the others.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'nba_api') THEN
        CREATE ROLE nba_api NOLOGIN;
    END IF;
END
$$;

CREATE SCHEMA app;

-- One counter per bucket and time window: a visitor's questions this hour
-- ('visitor:<hash>'), or everyone's questions answered by the AI today ('ai').
CREATE TABLE app.rate_limits (
    bucket       text        NOT NULL,
    window_start timestamptz NOT NULL,
    requests     integer     NOT NULL CHECK (requests > 0),
    PRIMARY KEY (bucket, window_start)
);

-- A saved answer, reused for the same question (question_key: lower case, accents,
-- spacing and end punctuation removed) while the data and the date it was asked on
-- are unchanged. One row per question; a newer answer replaces it.
CREATE TABLE app.answer_cache (
    question_key text        PRIMARY KEY,
    data_version bigint      NOT NULL,
    asked_on     date        NOT NULL,
    response     jsonb       NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

GRANT USAGE ON SCHEMA app TO nba_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA app TO nba_api;
ALTER DEFAULT PRIVILEGES IN SCHEMA app
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO nba_api;

GRANT USAGE ON SCHEMA nba TO nba_api;
GRANT SELECT ON nba.meta TO nba_api;
