-- migrate:no-transaction
-- 017: index-backed description search and source-freshness lookups for the public API.
--
-- Lock-safe, online and backward compatible with the API that is deployed before this PR:
--   * no table rewrite: search_words is a plain NULLable column (adding one is a catalog-only change), not a STORED
--     generated column, which would rewrite job_postings under ACCESS EXCLUSIVE;
--   * a trigger keeps it current on every INSERT and on UPDATEs of title/description, so existing writers (the
--     ingestion pipeline, repair scripts) need no change and old API code never reads it;
--   * existing rows are backfilled in committed batches, so no long transaction holds row locks;
--   * indexes are built CONCURRENTLY, which never blocks reads or writes;
--   * every DDL step runs with a short lock_timeout, so if it cannot get its brief lock it fails fast instead of
--     queueing behind a long query and blocking all traffic behind itself. The runner records the migration only after
--     the last step, so a failed run is simply re-run (every step is idempotent).
--
-- The runner (db/migrate.py) executes a "-- migrate:no-transaction" file in autocommit mode, one step per
-- separator line (STEP_SEPARATOR in the runner), because CREATE INDEX CONCURRENTLY and COMMIT inside DO cannot run in a transaction.
SET lock_timeout = '5s';
-- migrate:split
SET statement_timeout = 0;
-- migrate:split

-- 1. What search_words contains. A tsvector over the folded title + tag-free description:
--    * lower() + translate(): the same accent/hyphen folding the API applies to query text
--      (api/search_text.py _ACCENT_FROM/_ACCENT_TO; keep the two in sync);
--    * every run of non-alphanumeric characters becomes one space BEFORE to_tsvector, so the parser only sees plain
--      words: otherwise 'python.org' parses as one host token and 'python/django' as a file path;
--    * strip(): positions are dropped (the column answers "does this word occur", never phrases or ranking).
--    Phrases and symbol tokens (c++, c#) are re-checked by the API against tag-stripped text.
CREATE OR REPLACE FUNCTION roleradar_search_words(job_title text, job_description text) RETURNS tsvector
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $fn$
    SELECT strip(to_tsvector('simple'::regconfig, regexp_replace(
        translate(
            lower(COALESCE(job_title, '') || ' ' || regexp_replace(COALESCE(job_description, ''), '<[^>]*>', ' ', 'g')),
            'àáâãäåāăąçćčďđèéêëēėęěğìíîïīįłñńňòóôõöøōőřśšşťùúûüūůűųýÿźżž-–—‑',
            'aaaaaaaaacccddeeeeeeeegiiiiiilnnnoooooooorssstuuuuuuuuyyzzz    '
        ),
        '[^[:alnum:]]+', ' ', 'g'
    )))
$fn$;
-- migrate:split

CREATE OR REPLACE FUNCTION roleradar_job_postings_search_words() RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
    NEW.search_words := roleradar_search_words(NEW.title, NEW.description);
    RETURN NEW;
END
$fn$;
-- migrate:split

-- 2. Catalog-only: a NULLable column with no default does not touch existing rows.
ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS search_words tsvector;
-- migrate:split

-- 3. From here on every write maintains the column (old and new code alike).
DROP TRIGGER IF EXISTS trg_job_postings_search_words ON job_postings;
-- migrate:split
CREATE TRIGGER trg_job_postings_search_words
    BEFORE INSERT OR UPDATE OF title, description ON job_postings
    FOR EACH ROW EXECUTE FUNCTION roleradar_job_postings_search_words();
-- migrate:split

-- 4. Backfill the rows written before the trigger existed, 500 at a time, committing after each batch.
--    "OF title, description" is not touched here, so the UPDATE sets the column directly.
DO $backfill$
DECLARE
    updated integer;
BEGIN
    LOOP
        UPDATE job_postings jp
           SET search_words = roleradar_search_words(jp.title, jp.description)
         WHERE jp.id IN (SELECT id FROM job_postings WHERE search_words IS NULL ORDER BY id LIMIT 500);
        GET DIAGNOSTICS updated = ROW_COUNT;
        COMMIT;
        EXIT WHEN updated = 0;
    END LOOP;
END
$backfill$;
-- migrate:split

-- 5. Indexes, built without blocking reads or writes. A CONCURRENTLY build that failed half-way leaves an INVALID
--    index that IF NOT EXISTS would then skip, so each one is dropped (also concurrently) and rebuilt; the migration
--    is only recorded once everything succeeded, so this pair runs again on a retry.
DROP INDEX CONCURRENTLY IF EXISTS idx_job_postings_search_words;
-- migrate:split
CREATE INDEX CONCURRENTLY idx_job_postings_search_words ON job_postings USING gin (search_words);
-- migrate:split

-- Source freshness: public queries filter on `is_active AND last_seen_at >= NOW() - 7 days`.
DROP INDEX CONCURRENTLY IF EXISTS idx_job_postings_active_last_seen;
-- migrate:split
CREATE INDEX CONCURRENTLY idx_job_postings_active_last_seen ON job_postings (last_seen_at) WHERE is_active;
-- migrate:split

-- /api/sources/status: last successful sync per employer, without sorting the whole sync_runs history.
DROP INDEX CONCURRENTLY IF EXISTS idx_sync_runs_last_success;
-- migrate:split
CREATE INDEX CONCURRENTLY idx_sync_runs_last_success
    ON sync_runs (source_name, company_identifier, completed_at DESC)
    WHERE status = 'success';
-- migrate:split

ANALYZE job_postings;
-- migrate:split
ANALYZE sync_runs;
-- migrate:split
RESET lock_timeout;
-- migrate:split
RESET statement_timeout;
