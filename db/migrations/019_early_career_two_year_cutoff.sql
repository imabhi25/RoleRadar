-- Unify experience-level classification with a strict 2+ year cutoff for early-career roles:
-- 1. Any job requiring 2+ years of experience as a minimum (e.g. "2-4 years", "2+ years", "3+ years")
--    is classified as 'mid' (or 'senior' at 8+), never 'internship' or 'entry'.
-- 2. Ranges starting at 0 or 1 ("0-2 years", "1-2 years") and upper-bound phrasing ("up to 2 years",
--    "less than 2 years", "under 2 years") stay 'entry'.
-- 3. Academic/school durations ("2 years of university", "2 years of post-secondary education",
--    "2 years of a Computer Science degree", "2 years in a CS program") never count as work experience,
--    and intern/co-op titles only count years when the phrase is explicitly about experience.
CREATE OR REPLACE FUNCTION jobber_experience_level(job_title text, role text, description text) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    content text;
    line text;
    preferred boolean := false;
    matches text[];
    required_years int := NULL;
    line_years int;
    matched_years int;
    is_intern boolean;
    years_pattern text;
BEGIN
    is_intern := role IN ('internship','co_op')
        OR COALESCE(job_title,'') ~* '\y(intern|internship|co[ -]?op)\y'
        OR COALESCE(job_title,'') ~* '\ystudent\y.*\y(developer|engineer(ing)?|software|programmer)\y|\y(developer|engineer(ing)?|software|programmer)\y.*\ystudent\y';

    IF NOT is_intern AND COALESCE(job_title,'') ~* '\y(senior|sr[.]?|lead|staff|principal|architect|director|vp|head|manager|distinguished)\y' THEN
        RETURN 'senior';
    END IF;

    IF is_intern THEN
        years_pattern := '(?:(\yup[ ]+to\y|\yless[ ]+than\y|\yunder\y|\yat[ ]+most\y|\ymax(?:imum)?(?:[ ]+of)?\y)[ ]+)?([0-9]{1,2})[ ]*(?:[+]|\yplus\y|(?:[-–—]|\yto\y)[ ]*[0-9]{1,2})?[ ]*years?[''’]?[ ]+(?:(?:of|in)[ ]+)?(?:(?:relevant|professional|industry|hands.on|practical|full.time|post.college|commercial|production|technical|software|backend|frontend|full.?stack|mobile|cloud|data|devops|security|systems|platform|application|web|engineering|development|work)[ ]+)*experience\y()';
    ELSE
        years_pattern := '(?:(\yup[ ]+to\y|\yless[ ]+than\y|\yunder\y|\yat[ ]+most\y|\ymax(?:imum)?(?:[ ]+of)?\y)[ ]+)?([0-9]{1,2})[ ]*(?:[+]|\yplus\y|(?:[-–—]|\yto\y)[ ]*[0-9]{1,2})?[ ]*years?[''’]?[ ]+(?:(?:(?:of|in)[ ]+)?(?:(?:relevant|professional|industry|hands.on|practical|full.time|post.college|commercial|production|technical|software|backend|frontend|full.?stack|mobile|cloud|data|devops|security|systems|platform|application|web|engineering|development|work)[ ]+)*(?:experience|develop[a-z]*|build[a-z]*|working|design[a-z]*|program[a-z]*|shipping|architect[a-z]*|maintain[a-z]*)|(?:of|in)[ ]+([a-z0-9#+./-]+))';
    END IF;

    content := regexp_replace(COALESCE(description,''), '<h[1-6][^>]*>', E'\n# ', 'gi');
    content := regexp_replace(content, '<(/(p|li|h[1-6])|br)[^>]*>', E'\n', 'gi');
    content := regexp_replace(content, '<[^>]*>', ' ', 'g');

    FOR line IN SELECT unnest(regexp_split_to_array(content, E'\n')) LOOP
        IF line LIKE '# %' OR trim(line) ~* '^(preferred qualifications|desired qualifications|nice to have|requirements|qualifications|responsibilities|about us|about the company):?$' THEN
            preferred := line ~* 'preferred|desired|nice.to.have|bonus|stand.out|company|about us';
            CONTINUE;
        END IF;
        IF preferred OR line ~* '\y(preferred|preferably|bonus|nice.to.have|not required)\y' THEN CONTINUE; END IF;
        line_years := NULL;
        FOR matches IN SELECT regexp_matches(line, years_pattern, 'gi') LOOP
            IF matches[3] IS NOT NULL AND (
                matches[3] ~* '^(university|college|school|education|study|studies|coursework|academic|degree|bachelor|master|phd|undergraduate|post-secondary|postsecondary|post|program|diploma)$'
                OR line ~* 'years?[''’]?[ ]+(?:of|in)[ ]+(?:post[- ]?secondary|(?:a|an|the)[ ]+[^.,;\n]{0,60}\y(?:degree|program|diploma|bachelor|master|phd|undergraduate|university|college|school|education|study|studies|coursework)\y)'
            ) THEN
                CONTINUE;
            END IF;
            matched_years := CASE WHEN matches[1] IS NOT NULL THEN 0 ELSE matches[2]::int END;
            IF line ~* '\yor\y' THEN line_years := LEAST(COALESCE(line_years, matched_years), matched_years);
            ELSE line_years := GREATEST(COALESCE(line_years, 0), matched_years); END IF;
        END LOOP;
        IF line_years IS NOT NULL THEN required_years := GREATEST(COALESCE(required_years, 0), line_years); END IF;
    END LOOP;

    IF NOT is_intern AND content ~* '\y(coach|mentor|guide|supervise|direct)\y[^.\n]{0,80}\y(junior|entry|interns?)\y' THEN
        IF required_years IS NULL OR required_years < 3 THEN required_years := 3; END IF;
    END IF;
    IF NOT is_intern AND COALESCE(job_title,'') ~* '\y(consultant|specialist|advisor)\y' THEN
        IF required_years IS NULL OR required_years < 3 THEN required_years := 3; END IF;
    END IF;

    IF required_years >= 8 THEN RETURN 'senior'; END IF;
    IF required_years >= 2 THEN RETURN 'mid'; END IF;
    IF is_intern THEN RETURN 'internship'; END IF;
    IF role IN ('new_grad','entry_level') OR COALESCE(job_title,'') ~* '\y(junior|jr[.]?|entry[ -]?level|new[ -]?grad(uate)?|recent[ -]?grad(uate)?|early[ -]?career|campus[ -]?hire)\y' THEN
        RETURN 'entry';
    END IF;
    IF required_years IS NOT NULL THEN RETURN 'entry'; END IF;
    IF COALESCE(job_title,'') ~* '\y(mid[ -]?level|intermediate)\y' THEN RETURN 'mid'; END IF;
    RETURN 'unknown';
END $$;

UPDATE job_postings SET title = title;
