-- 017: index-backed description search and source-freshness lookups for the public API.
--
-- 1. search_words: a stripped tsvector over the folded title + tag-free description, built at write time.
--    Before this, every search for a skill word ("python", "kubernetes", ...) ran
--    regexp_replace(description, '<[^>]*>', ' ', 'g') ~* '<pattern>' on every candidate row at request time
--    (average description: ~7.4 KB of HTML). Now the HTML is stripped once when the row is written and the request
--    does a lexeme lookup (`search_words @@ tsquery`), with a GIN index for set-oriented lookups.
--
--    How the text is prepared, and why:
--      * lower() + translate(): the same accent/hyphen folding the API applies to the query text
--        (api/search_text.py _ACCENT_FROM/_ACCENT_TO; keep the two in sync);
--      * every run of non-alphanumeric characters becomes one space BEFORE to_tsvector, so the text-search parser
--        only ever sees plain words. Without it 'python.org' parses as a single host token, 'python/django' as a
--        file path, and a search for "python" would miss them;
--      * strip(): positions are dropped (this column is only used for word membership, never phrase or rank), which
--        roughly halves its size.
--
--    search_document (migration 012) is left unchanged: the generic-token search still uses it.
ALTER TABLE job_postings ADD COLUMN IF NOT EXISTS search_words tsvector GENERATED ALWAYS AS (
    strip(to_tsvector('simple', regexp_replace(
        translate(
            lower(COALESCE(title, '') || ' ' || regexp_replace(COALESCE(description, ''), '<[^>]*>', ' ', 'g')),
            'àáâãäåāăąçćčďđèéêëēėęěğìíîïīįłñńňòóôõöøōőřśšşťùúûüūůűųýÿźżž-–—‑',
            'aaaaaaaaacccddeeeeeeeegiiiiiilnnnoooooooorssstuuuuuuuuyyzzz    '
        ),
        '[^[:alnum:]]+', ' ', 'g'
    )))
) STORED;

CREATE INDEX IF NOT EXISTS idx_job_postings_search_words ON job_postings USING gin (search_words);

-- 2. Source freshness. A posting is only served while its employer's ATS has confirmed it recently
--    (last_seen_at is bumped on every successful sync that still lists the job). The public queries filter on
--    `is_active AND last_seen_at >= NOW() - 7 days`; this partial index serves that range check.
CREATE INDEX IF NOT EXISTS idx_job_postings_active_last_seen ON job_postings (last_seen_at) WHERE is_active;

-- 3. /api/sources/status computes the last *successful* sync per employer. Without this index that is a
--    sort of the whole sync_runs history on every call.
CREATE INDEX IF NOT EXISTS idx_sync_runs_last_success
    ON sync_runs (source_name, company_identifier, completed_at DESC)
    WHERE status = 'success';

ANALYZE job_postings;
ANALYZE sync_runs;
