"""Job search, filter options and job detail endpoints."""

import logging
import re
from typing import Any, Callable, List, Optional

from fastapi import APIRouter, HTTPException, Query
import psycopg2

from api import database
from api.job_filters import (
    CANADA_NOT_REQUIRED_REGEX,
    EARLY_CAREER_SEARCH_TOKENS,
    EXTENDED_VISIBILITY_DAYS,
    FRESHNESS_WINDOW_DAYS,
    GENERAL_NOT_REQUIRED_REGEX,
    LOCATION_OPTIONS,
    MAX_OFFSET,
    NEGATION_SPONSORSHIP_REGEX,
    POSITIVE_SPONSORSHIP_REGEX,
    RECOMMENDED_RANK_SQL,
    ROLE_NORMALIZATION_MAP,
    US_NOT_REQUIRED_REGEX,
    VALID_FRESHNESS_FILTERS,
    VALID_SORTS,
    canonicalize_countries,
    description_word_clause,
    escape_like_wildcard,
    format_academic_term,
    location_filter_clause,
    parse_locations,
    parse_multi_values,
    reject_nul,
    synonym_description_clause,
)
from api.schemas import (
    JobDetail,
    JobFilterOptions,
    JobListResponse,
)
from api.search_text import fold_search_clause, parse_search_query
from api.visibility import (
    _public_age_window,
    get_deduplication_sql_predicate,
    get_public_listing_sql_predicate,
    get_source_sync_freshness_sql_predicate,
    get_target_postings_cte,
    posted_at_precision,
)
from ingestion.freshness import (
    classify_freshness_status,
    get_public_visibility_sql_predicate,
    get_today_freshness_sql_predicate,
    get_week_freshness_sql_predicate,
    is_job_recently_posted,
)
from ingestion.normalizer import (
    SUPPORTED_TERM_SEASONS,
    VALID_ROLE_TYPES,
    get_user_facing_geography_sql_predicate,
    official_sources_sql,
)
from main import CANONICAL_SKILL_NAMES

logger = logging.getLogger("api")
router = APIRouter()


@router.get("/api/jobs", response_model=JobListResponse)
def get_jobs(
    limit: int = Query(default=25, ge=1, le=100, description="Page limit (1-100)"),
    offset: int = Query(default=0, ge=0, le=MAX_OFFSET, description=f"Page offset (0-{MAX_OFFSET})"),
    search: Optional[str] = Query(default=None, description="Case-insensitive title, company, or skill search"),
    q: Optional[str] = Query(default=None, description="Case-insensitive title, company, or skill search (canonical alias)"),
    country: Optional[List[str]] = Query(default=None, description="Country filter (single, comma-separated, or repeated)"),
    location: Optional[List[str]] = Query(default=None, description="Regional or specific location filter (single, comma-separated, or repeated)"),
    company: Optional[str] = Query(default=None, description="Exact case-insensitive company match"),
    skill: Optional[str] = Query(default=None, description="Exact case-insensitive skill match"),
    workplace_type: Optional[List[str]] = Query(default=None, description="Workplace type (single, comma-separated, or repeated)"),
    role_type: Optional[List[str]] = Query(default=None, description="Role type (single, comma-separated, or repeated)"),
    experience_level: Optional[List[str]] = Query(default=None, description="Experience level: internship, entry, mid, senior (single, comma-separated, or repeated)"),
    min_compensation: Optional[int] = Query(default=None, ge=0, description="Minimum annualized compensation"),
    compensation_currency: Optional[str] = Query(default=None, description="Currency filter for compensation: CAD, USD, etc."),
    sponsorship: Optional[str] = Query(default="all", description="Sponsorship requirement: all, available, not_required"),
    term: Optional[List[str]] = Query(default=None, description="Academic term season: winter, summer, fall (single, comma-separated, or repeated)"),
    freshness: Optional[str] = Query(default="recent", description="Posted-date window: recent/30d (the default 30-day public window), today, week, 14d, 90d, or all (unbounded, internal/debug)"),
    sort: str = Query(default="recommended", pattern=VALID_SORTS, description="recommended (default: early-career first, Canada first, senior roles last), newest, oldest, company, title"),
):
    """
    Returns paginated active real SWE jobs matching optional filter criteria.
    By default only jobs inside the 30-day public visibility window are listed (see
    get_public_visibility_sql_predicate); older source-active jobs stay stored but are hidden.
    freshness=30d is an alias of the default; all disables the window (internal/debug); today/week/14d narrow it;
    90d widens it to 90 days.
    """
    reject_nul(
        search, q, country, location, company, skill, workplace_type, role_type,
        experience_level, sponsorship, compensation_currency, term, freshness
    )
    cleaned_freshness = "recent"
    if freshness:
        cleaned_freshness = freshness.strip().lower()
        if cleaned_freshness not in VALID_FRESHNESS_FILTERS:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid freshness. Must be one of: {', '.join(sorted(VALID_FRESHNESS_FILTERS))}.",
            )

    # The age window as a function of the table alias: applied to the listed rows AND to the duplicate candidates
    # (see get_deduplication_sql_predicate), so dedup picks its winner among rows this request can show.
    window: Optional[Callable[[str], str]]
    if cleaned_freshness == "today":
        window = lambda alias: get_today_freshness_sql_predicate(table_alias=alias)
    elif cleaned_freshness in FRESHNESS_WINDOW_DAYS:
        days = FRESHNESS_WINDOW_DAYS[cleaned_freshness]
        window = lambda alias: get_week_freshness_sql_predicate(table_alias=alias, freshness_days=days)
    elif cleaned_freshness == "90d":
        window = lambda alias: get_public_visibility_sql_predicate(table_alias=alias, days=EXTENDED_VISIBILITY_DAYS)
    elif cleaned_freshness == "all":
        window = None  # unbounded by age (still subject to the source-sync freshness rule below)
    else:
        window = _public_age_window
    freshness_sql = window("jp") if window else None

    where_clauses = [
        "jp.is_active = TRUE",
        f"jp.source_name != 'sample' AND jp.source_name IN {official_sources_sql()} AND jp.is_eligible_role = TRUE",
        get_user_facing_geography_sql_predicate(location_alias="l"),
        get_deduplication_sql_predicate(table_alias="jp", window=window),
        # Every mode, "all" included: a job no successful sync has confirmed for a week is not a live job.
        get_source_sync_freshness_sql_predicate("jp"),
    ]
    if freshness_sql:
        where_clauses.append(freshness_sql)
    params: List[Any] = []

    effective_search = search or q
    search_terms = parse_search_query(effective_search or "")
    search_clause_start = len(where_clauses)
    if search_terms:
        # Case, accents, hyphens, repeated whitespace and surrounding punctuation are normalized once (api/search_text.py) and the
        # stored text is folded the same way below, so list results and counts always agree. Quotes make a phrase.
        search_tokens = [term.text for term in search_terms]
        phrase_tokens = {term.text for term in search_terms if term.phrase}
        for token in search_tokens:
            token_lower = token.lower()
            escaped_token = escape_like_wildcard(token)
            like_pattern = f"%{escaped_token}%"
            is_phrase = token in phrase_tokens

            synonyms = {
                "swe": r"\y(?:swe|software engineer(?:ing)?|software developer)\y",
                "sre": r"\y(?:sre|site reliability)\y",
                "ml": r"\y(?:ml|machine learning)\y",
                "ai": r"\y(?:ai|artificial intelligence)\y",
                "k8s": r"\y(?:k8s|kubernetes)\y",
                "kubernetes": r"\y(?:k8s|kubernetes)\y",
                "postgres": r"\y(?:postgres|postgresql)\y",
                "postgresql": r"\y(?:postgres|postgresql)\y",
                "js": r"\y(?:js|javascript)\y",
                "ts": r"\y(?:ts|typescript)\y",
                "backend": r"\yback[ -]?end\y",
                "frontend": r"\yfront[ -]?end\y",
                "fullstack": r"\yfull[ -]?stack\y",
            }
            synonyms["javascript"] = synonyms["js"]
            synonyms["typescript"] = synonyms["ts"]
            if not is_phrase and token_lower in synonyms:
                pattern = synonyms[token_lower]
                description_sql, description_params = synonym_description_clause(token_lower, pattern)
                where_clauses.append(f"""(jp.title ~* %s OR c.name ~* %s OR {description_sql} OR EXISTS (
                    SELECT 1 FROM job_posting_skills jps_s JOIN skills s_s ON jps_s.skill_id = s_s.id
                    WHERE jps_s.job_posting_id = jp.id AND s_s.name ~* %s))""")
                params.extend([pattern, pattern, *description_params, pattern])
            elif not is_phrase and token_lower in EARLY_CAREER_SEARCH_TOKENS:
                role_value, title_pattern = EARLY_CAREER_SEARCH_TOKENS[token_lower]
                where_clauses.append("(jp.role_type = %s OR jp.title ~* %s)")
                params.extend([role_value, title_pattern])
            elif not is_phrase and token_lower in ("intern", "interns", "internship", "internships"):
                # Word-aware matching for internship roles:
                # Matches explicit internship titles, role_type = 'internship', or matching companies/skills,
                # while avoiding false positives on 'Internal' / 'Internals' / 'International'
                token_clause = """(
                    (jp.title ~* %s OR jp.role_type = 'internship')
                    OR (c.name ILIKE %s ESCAPE '\\' AND c.name NOT ILIKE %s ESCAPE '\\')
                    OR l.location ILIKE %s ESCAPE '\\'
                    OR jp.workplace_type ILIKE %s ESCAPE '\\'
                    OR EXISTS (
                        SELECT 1 FROM job_posting_skills jps_s
                        JOIN skills s_s ON jps_s.skill_id = s_s.id
                        WHERE jps_s.job_posting_id = jp.id AND s_s.name ILIKE %s ESCAPE '\\'
                    )
                )"""
                where_clauses.append(token_clause)
                internal_pattern = f"%{escape_like_wildcard('internal')}%"
                params.extend([r"\yintern(s|ship|ships)?\y", like_pattern, internal_pattern, like_pattern, like_pattern, like_pattern])
            elif not is_phrase and token_lower in ("go", "golang"):
                # Word-aware matching for Go / Golang technical roles:
                # Matches Go / Golang as a discrete programming language in titles or skills,
                # while avoiding false positives on 'Government', 'ongoing', 'foregoing', 'go-to-market', etc.
                token_clause = """(
                    (jp.title ~* %s AND jp.title !~* %s)
                    OR c.name ~* %s
                    OR l.location ~* %s
                    OR jp.workplace_type ILIKE %s ESCAPE '\\'
                    OR EXISTS (
                        SELECT 1 FROM job_posting_skills jps_s
                        JOIN skills s_s ON jps_s.skill_id = s_s.id
                        WHERE jps_s.job_posting_id = jp.id AND LOWER(s_s.name) IN ('go', 'golang')
                    )
                )"""
                where_clauses.append(token_clause)
                params.extend([
                    r"\y(golang|go)\y",
                    r"\ygo[\s\-]to[\s\-]market\y|\ygo[\s\-]live\y",
                    r"\y(golang|go)\y",
                    r"\y(golang|go)\y",
                    like_pattern,
                ])
            elif not is_phrase and len(token) <= 2 and token.isalnum():
                # Short ambiguous token (1-2 chars, e.g. "C", "R", "AI", "ML", "CA"):
                # Avoid catastrophic substring ILIKE explosion (%c% or %r% matching the entire catalog).
                # Use word-boundary regex for title, company, location, and workplace, and exact match for skills.
                token_regex = rf"\y{re.escape(token)}\y"
                token_clause = """(
                    jp.title ~* %s
                    OR c.name ~* %s
                    OR l.location ~* %s
                    OR jp.workplace_type ~* %s
                    OR EXISTS (
                        SELECT 1 FROM job_posting_skills jps_s
                        JOIN skills s_s ON jps_s.skill_id = s_s.id
                        WHERE jps_s.job_posting_id = jp.id AND LOWER(s_s.name) = LOWER(%s)
                    )
                )"""
                where_clauses.append(token_clause)
                params.extend([token_regex, token_regex, token_regex, token_regex, token])
            elif token_lower in CANONICAL_SKILL_NAMES:
                # Technical tokens are whole words: Java is not JavaScript, Rust is not trust,
                # and C# keeps its punctuation. Descriptions are searched even before re-ingestion.
                canonical = CANONICAL_SKILL_NAMES[token_lower]
                aliases = sorted(key for key, value in CANONICAL_SKILL_NAMES.items() if value == canonical)
                literal = re.escape(aliases[0]) if len(aliases) == 1 else "(?:" + "|".join(re.escape(value) for value in aliases) + ")"
                pattern = rf"(?<![[:alnum:]_+#]){literal}(?![[:alnum:]_+#])"
                description_sql, description_params = description_word_clause(aliases, pattern)
                where_clauses.append(f"""(jp.title ~* %s OR c.name ~* %s OR l.location ~* %s
                    OR {description_sql} OR EXISTS (
                    SELECT 1 FROM job_posting_skills jps_s JOIN skills s_s ON jps_s.skill_id=s_s.id
                    WHERE jps_s.job_posting_id=jp.id AND s_s.name ~* %s))""")
                params.extend([pattern, pattern, pattern, *description_params, pattern])
            else:
                token_clause = """(
                    jp.title ILIKE %s ESCAPE '\\'
                    OR c.name ILIKE %s ESCAPE '\\'
                    OR l.location ILIKE %s ESCAPE '\\'
                    OR jp.workplace_type ILIKE %s ESCAPE '\\'
                    OR jp.search_document @@ plainto_tsquery('simple', %s)
                    OR EXISTS (
                        SELECT 1 FROM job_posting_skills jps_s
                        JOIN skills s_s ON jps_s.skill_id = s_s.id
                        WHERE jps_s.job_posting_id = jp.id AND s_s.name ILIKE %s ESCAPE '\\'
                    )
                )"""
                if is_phrase:
                    token_clause = token_clause.replace("plainto_tsquery", "phraseto_tsquery")
                where_clauses.append(token_clause)
                params.extend([like_pattern, like_pattern, like_pattern, like_pattern, token, like_pattern])

    for index in range(search_clause_start, len(where_clauses)):
        where_clauses[index] = fold_search_clause(where_clauses[index])

    cleaned_countries = canonicalize_countries(country)
    if cleaned_countries:
        if len(cleaned_countries) == 1:
            where_clauses.append("(LOWER(l.country) = LOWER(%s) OR EXISTS (SELECT 1 FROM jsonb_to_recordset(jp.locations) AS jl(location text, country text) WHERE LOWER(jl.country) = LOWER(%s)))")
            params.extend([cleaned_countries[0], cleaned_countries[0]])
        else:
            placeholders = ", ".join(["LOWER(%s)"] * len(cleaned_countries))
            where_clauses.append(f"(LOWER(l.country) IN ({placeholders}) OR EXISTS (SELECT 1 FROM jsonb_to_recordset(jp.locations) AS jl(location text, country text) WHERE LOWER(jl.country) IN ({placeholders})))")
            params.extend(cleaned_countries * 2)

    if company:
        cleaned_company = company.strip()
        if cleaned_company:
            where_clauses.append("LOWER(c.name) = LOWER(%s)")
            params.append(cleaned_company)

    if skill:
        cleaned_skill = skill.strip()
        if cleaned_skill:
            where_clauses.append("""
                EXISTS (
                    SELECT 1 FROM job_posting_skills jps_f
                    JOIN skills s_f ON jps_f.skill_id = s_f.id
                    WHERE jps_f.job_posting_id = jp.id AND LOWER(s_f.name) = LOWER(%s)
                )
            """)
            params.append(cleaned_skill)

    parsed_wts = parse_multi_values(workplace_type)
    if parsed_wts:
        cleaned_wts = []
        for w in parsed_wts:
            wt_raw = w.lower().strip().replace("-", "_")
            if wt_raw in ("onsite", "on_site"):
                wt = "on_site"
            elif wt_raw in ("remote", "hybrid", "unspecified"):
                wt = wt_raw
            else:
                raise HTTPException(status_code=400, detail=f"Invalid workplace_type '{w}'. Must be one of: remote, hybrid, on_site, unspecified.")
            if wt not in cleaned_wts:
                cleaned_wts.append(wt)
        if cleaned_wts:
            # Map on_site to both on_site and onsite for database compatibility
            wt_db_values = []
            for wt in cleaned_wts:
                if wt == "on_site":
                    wt_db_values.extend(["on_site", "onsite"])
                else:
                    wt_db_values.append(wt)
            wt_db_values = list(dict.fromkeys(wt_db_values))
            if len(wt_db_values) == 1:
                where_clauses.append("jp.workplace_type = %s")
                params.append(wt_db_values[0])
            else:
                placeholders = ", ".join(["%s"] * len(wt_db_values))
                where_clauses.append(f"jp.workplace_type IN ({placeholders})")
                params.extend(wt_db_values)

    parsed_roles = parse_multi_values(role_type)
    if parsed_roles:
        cleaned_roles = []
        for r in parsed_roles:
            rt_raw = r.lower().strip().replace("-", "_")
            rt = ROLE_NORMALIZATION_MAP.get(rt_raw)
            if not rt or rt not in VALID_ROLE_TYPES:
                raise HTTPException(status_code=400, detail=f"Invalid role_type '{r}'. Must be one of: internship, co_op, new_grad, entry_level, full_time.")
            if rt not in cleaned_roles:
                cleaned_roles.append(rt)
        if cleaned_roles:
            if len(cleaned_roles) == 1:
                where_clauses.append("jp.role_type = %s")
                params.append(cleaned_roles[0])
            else:
                placeholders = ", ".join(["%s"] * len(cleaned_roles))
                where_clauses.append(f"jp.role_type IN ({placeholders})")
                params.extend(cleaned_roles)

    parsed_terms = []
    for raw_term in parse_multi_values(term):
        season = {"autumn": "fall"}.get(raw_term.strip().lower(), raw_term.strip().lower())
        if season not in SUPPORTED_TERM_SEASONS:
            raise HTTPException(status_code=400, detail=f"Invalid term '{raw_term}'. Must be one of: winter, summer, fall.")
        parsed_terms.append(season)
    if parsed_terms:
        parsed_terms = list(dict.fromkeys(parsed_terms))
        placeholders = ", ".join(["%s"] * len(parsed_terms))
        where_clauses.append(f"jp.term_season IN ({placeholders})")
        params.extend(parsed_terms)

    parsed_locs = parse_locations(location)
    if parsed_locs:
        loc_clauses = []
        for loc_item in parsed_locs:
            clause_sql, clause_params = location_filter_clause(loc_item)
            loc_clauses.append(clause_sql)
            params.extend(clause_params)
        if loc_clauses:
            where_clauses.append(f"({' OR '.join(loc_clauses)})")

    parsed_exp = parse_multi_values(experience_level)
    if parsed_exp:
        aliases = {"intern": "internship", "co_op": "internship", "coop": "internship", "entry_level": "entry", "new_grad": "entry", "newgrad": "entry", "junior": "entry", "associate": "entry", "sr": "senior", "lead": "senior", "staff": "senior", "principal": "senior", "mid_level": "mid", "intermediate": "mid"}
        levels = [aliases.get(value.lower().strip(), value.lower().strip()) for value in parsed_exp]
        if any(value not in ("internship", "entry", "mid", "senior") for value in levels):
            raise HTTPException(status_code=400, detail="Invalid experience_level. Must be internship, entry, mid or senior.")
        where_clauses.append("jp.experience_level = ANY(%s)")
        params.append(levels)

    if min_compensation is not None and min_compensation > 0:
        # Compensation filtering is currency-explicit: require explicit currency or deduce from single country filter
        if compensation_currency and compensation_currency.strip():
            effective_currency = compensation_currency.upper().strip()
        elif cleaned_countries and len(cleaned_countries) == 1:
            country_norm = cleaned_countries[0].lower()
            if country_norm == "canada":
                effective_currency = "CAD"
            elif country_norm == "united states":
                effective_currency = "USD"
            else:
                raise HTTPException(
                    status_code=400,
                    detail="compensation_currency (e.g. CAD or USD) is required when min_compensation is specified without a supported country filter.",
                )
        else:
            raise HTTPException(
                status_code=400,
                detail="compensation_currency (e.g. CAD or USD) is required when min_compensation is specified.",
            )

        where_clauses.append("EXISTS (SELECT 1 FROM jsonb_to_recordset(jp.pay_ranges) AS pay(currency text, min_annual numeric, max_annual numeric) WHERE pay.max_annual >= %s AND pay.currency = %s)")
        params.extend([min_compensation, effective_currency])

    if sponsorship and sponsorship.strip().lower() not in ("all", ""):
        sp = sponsorship.strip().lower()
        if sp in ("available", "offers_sponsorship", "sponsored"):
            where_clauses.append("(jp.description ~* %s AND jp.description !~* %s)")
            params.extend([POSITIVE_SPONSORSHIP_REGEX, NEGATION_SPONSORSHIP_REGEX])
        elif sp in ("not_required", "no_sponsorship", "citizen_or_pr"):
            if cleaned_countries and len(cleaned_countries) == 1 and cleaned_countries[0].lower() == "canada":
                where_clauses.append("(jp.description ~* %s OR jp.description ~* %s)")
                params.extend([GENERAL_NOT_REQUIRED_REGEX, CANADA_NOT_REQUIRED_REGEX])
            elif cleaned_countries and len(cleaned_countries) == 1 and cleaned_countries[0].lower() == "united states":
                where_clauses.append("(jp.description ~* %s OR jp.description ~* %s)")
                params.extend([GENERAL_NOT_REQUIRED_REGEX, US_NOT_REQUIRED_REGEX])
            else:
                where_clauses.append("(jp.description ~* %s OR jp.description ~* %s OR jp.description ~* %s)")
                params.extend([GENERAL_NOT_REQUIRED_REGEX, CANADA_NOT_REQUIRED_REGEX, US_NOT_REQUIRED_REGEX])
        else:
            raise HTTPException(status_code=400, detail=f"Invalid sponsorship '{sponsorship}'. Must be one of: all, available, not_required.")


    recency = "jp.posted_at DESC NULLS LAST, jp.created_at DESC, jp.id DESC"
    order_sql = {
        "recommended": f"{RECOMMENDED_RANK_SQL} ASC, {recency}",
        "newest": "jp.posted_at DESC NULLS LAST, jp.created_at DESC, jp.id DESC",
        "oldest": "jp.posted_at ASC NULLS LAST, jp.created_at ASC, jp.id ASC",
        "company": "LOWER(c.name) ASC, jp.posted_at DESC NULLS LAST, jp.id DESC",
        "title": "LOWER(jp.title) ASC, jp.posted_at DESC NULLS LAST, jp.id DESC",
    }[sort]
    where_sql = " AND ".join(where_clauses)

    count_query = f"""
    SELECT COUNT(*)
    FROM job_postings jp
    JOIN companies c ON jp.company_id = c.id
    LEFT JOIN locations l ON jp.location_id = l.id
    WHERE {where_sql};
    """

    # Page first, then decorate. The filter + sort runs over narrow rows (ids and sort keys); only the `limit` rows of
    # the requested page are joined to skills, instead of joining skills to every match, grouping them all and
    # throwing everything but one page away. Rows come back in page order (rn).
    data_query = f"""
    WITH page AS (
        SELECT jp.id, ROW_NUMBER() OVER (ORDER BY {order_sql}) AS rn
        FROM job_postings jp
        JOIN companies c ON jp.company_id = c.id
        LEFT JOIN locations l ON jp.location_id = l.id
        WHERE {where_sql}
        ORDER BY {order_sql}
        LIMIT %s OFFSET %s
    )
    SELECT
        jp.job_id,
        jp.title,
        c.name AS company,
        COALESCE(l.location, 'Unspecified') AS location,
        COALESCE(l.country, 'Unspecified') AS country,
        jp.workplace_type,
        jp.role_type,
        jp.source_name,
        jp.source_url,
        jp.posted_at,
        jp.created_at,
        ARRAY(
            SELECT DISTINCT s.name FROM job_posting_skills jps JOIN skills s ON jps.skill_id = s.id
            WHERE jps.job_posting_id = jp.id AND s.name IS NOT NULL ORDER BY s.name
        ) AS skills,
        c.logo_url,
        c.logo_status,
        jp.company_apply_url,
        jp.linkedin_url,
        jp.simplify_url,
        jp.locations,
        jp.compensation,
        jp.term_season,
        jp.term_year,
        jp.experience_level
    FROM page
    JOIN job_postings jp ON jp.id = page.id
    JOIN companies c ON jp.company_id = c.id
    LEFT JOIN locations l ON jp.location_id = l.id
    ORDER BY page.rn;
    """

    try:
        with database.get_db_cursor() as cur:
            cur.execute(count_query, params)
            count_row = cur.fetchone()
            total = count_row[0] if count_row else 0

            cur.execute(data_query, params + [limit, offset])
            rows = cur.fetchall()

            jobs = [
                {
                    "locations": row[17] if len(row) > 17 else [],
                    "compensation": row[18] if len(row) > 18 else None,
                    "term_season": row[19] if len(row) > 19 else None,
                    "term_year": row[20] if len(row) > 20 else None,
                    "academic_term": format_academic_term(row[19], row[20]) if len(row) > 20 else None,
                    "experience_level": row[21] if len(row) > 21 else None,
                    "job_id": row[0],
                    "title": row[1],
                    "company": row[2],
                    "company_logo_url": row[12] if len(row) > 12 else None,
                    "company_logo_status": row[13] if len(row) > 13 else None,
                    "location": row[3],
                    "country": row[4],
                    "workplace_type": row[5],
                    "role_type": row[6],
                    "source_name": row[7],
                    "source_url": row[8],
                    "company_apply_url": row[14] if (len(row) > 14 and row[14]) else (row[8] if row[8] and "linkedin.com" not in row[8] and "simplify.jobs" not in row[8] and "indeed.com" not in row[8] else None),
                    "linkedin_url": row[15] if (len(row) > 15 and row[15]) else (row[8] if row[8] and "linkedin.com" in row[8] else None),
                    "simplify_url": row[16] if (len(row) > 16 and row[16]) else (row[8] if row[8] and "simplify.jobs" in row[8] else None),
                    "posted_at": row[9],
                    "posted_at_precision": posted_at_precision(row[7], row[9]),
                    "created_at": row[10],
                    "freshness_status": classify_freshness_status(
                        posted_at=row[9],
                        created_at=row[10],
                        is_active=True,
                    ),
                    "recently_posted": is_job_recently_posted(
                        posted_at=row[9],
                    ),
                    "skills": list(row[11]) if row[11] else [],
                }
                for row in rows
            ]

            return {
                "total": total,
                "limit": limit,
                "offset": offset,
                "jobs": jobs,
            }
    except HTTPException:
        raise
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/jobs: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")
    except Exception as err:
        logger.error("Unexpected error in /api/jobs: %s", err)
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.get("/api/jobs/filters", response_model=JobFilterOptions)
def get_job_filter_options():
    """
    Returns available filter options calculated from active real postings.
    Excludes sample jobs and inactive jobs. Options are deterministically sorted.
    """
    geography_predicate = get_user_facing_geography_sql_predicate(location_alias="l")
    query_countries = f"""
    {get_target_postings_cte()}
    SELECT DISTINCT loc.country
    FROM target_postings tp JOIN job_postings jp ON jp.id = tp.id
    CROSS JOIN LATERAL jsonb_to_recordset(
        CASE WHEN jsonb_array_length(jp.locations) > 0 THEN jp.locations
             ELSE jsonb_build_array(jsonb_build_object('country', tp.country)) END
    ) AS loc(country text)
    WHERE loc.country IN ('United States', 'Canada')
    ORDER BY loc.country;
    """
    query_companies = f"""
    SELECT DISTINCT c.name
    FROM job_postings jp
    JOIN companies c ON jp.company_id = c.id
    JOIN locations l ON jp.location_id = l.id
    WHERE jp.is_active = TRUE
      AND jp.source_name != 'sample' AND jp.source_name IN {official_sources_sql()} AND jp.is_eligible_role = TRUE
      AND {geography_predicate}
      AND {get_deduplication_sql_predicate()}
      AND {get_public_listing_sql_predicate("jp")}
      AND c.name IS NOT NULL AND c.name != ''
    ORDER BY c.name ASC;
    """
    query_skills = f"""
    SELECT DISTINCT s.name
    FROM job_postings jp
    JOIN locations l ON jp.location_id = l.id
    JOIN job_posting_skills jps ON jp.id = jps.job_posting_id
    JOIN skills s ON jps.skill_id = s.id
    WHERE jp.is_active = TRUE
      AND jp.source_name != 'sample' AND jp.source_name IN {official_sources_sql()} AND jp.is_eligible_role = TRUE
      AND {geography_predicate}
      AND {get_deduplication_sql_predicate()}
      AND {get_public_listing_sql_predicate("jp")}
      AND s.name IS NOT NULL AND s.name != ''
    ORDER BY s.name ASC;
    """
    query_workplaces = f"""
    SELECT DISTINCT jp.workplace_type
    FROM job_postings jp
    JOIN locations l ON jp.location_id = l.id
    WHERE jp.is_active = TRUE
      AND jp.source_name != 'sample' AND jp.source_name IN {official_sources_sql()} AND jp.is_eligible_role = TRUE
      AND {geography_predicate}
      AND {get_deduplication_sql_predicate()}
      AND {get_public_listing_sql_predicate("jp")}
      AND jp.workplace_type IS NOT NULL AND jp.workplace_type != ''
    ORDER BY jp.workplace_type ASC;
    """
    query_role_types = f"""
    SELECT DISTINCT jp.role_type
    FROM job_postings jp
    JOIN locations l ON jp.location_id = l.id
    WHERE jp.is_active = TRUE
      AND jp.source_name != 'sample' AND jp.source_name IN {official_sources_sql()} AND jp.is_eligible_role = TRUE
      AND {geography_predicate}
      AND {get_deduplication_sql_predicate()}
      AND {get_public_listing_sql_predicate("jp")}
      AND jp.role_type IS NOT NULL AND jp.role_type != ''
    ORDER BY jp.role_type ASC;
    """

    try:
        with database.get_db_cursor() as cur:
            cur.execute(query_countries)
            countries = [row[0] for row in cur.fetchall()]

            cur.execute(query_companies)
            companies = [row[0] for row in cur.fetchall()]

            cur.execute(query_skills)
            skills = [row[0] for row in cur.fetchall()]

            cur.execute(query_workplaces)
            workplace_types = [row[0] for row in cur.fetchall()]

            cur.execute(query_role_types)
            role_types = [row[0] for row in cur.fetchall()]

            # Offer a metro only if the public results contain at least one job for it: same population
            # (target_postings), same matching (location_filter_clause) as /api/jobs.
            clauses = [location_filter_clause(label) for label in LOCATION_OPTIONS]
            location_query = (
                get_target_postings_cte()
                + "SELECT " + ", ".join(f"COALESCE(bool_or({sql}), FALSE)" for sql, _ in clauses)
                + " FROM target_postings tp JOIN job_postings jp ON jp.id = tp.id JOIN locations l ON l.id = jp.location_id"
            )
            cur.execute(location_query, [param for _, clause_params in clauses for param in clause_params])
            present = cur.fetchone()
            locations = [label for label, has_jobs in zip(LOCATION_OPTIONS, present) if has_jobs]

            return {
                "countries": countries,
                "companies": companies,
                "skills": skills,
                "workplace_types": workplace_types,
                "role_types": role_types,
                "locations": locations,
                "experience_levels": [
                    "internship", "entry", "mid", "senior"
                ],
            }
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/jobs/filters: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")
    except Exception as err:
        logger.error("Unexpected error in /api/jobs/filters: %s", err)
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.get("/api/jobs/{job_id:path}", response_model=JobDetail)
def get_job_detail(job_id: str):
    """
    Returns full details for a single active real job posting.
    Returns 410 for a known inactive job and 404 for unknown or non-public jobs.
    """
    reject_nul(job_id)
    query = f"""
    SELECT
        jp.job_id,
        jp.title,
        c.name AS company,
        COALESCE(l.location, 'Unspecified') AS location,
        COALESCE(l.country, 'Unspecified') AS country,
        jp.workplace_type,
        jp.role_type,
        jp.source_name,
        jp.source_url,
        jp.posted_at,
        jp.created_at,
        jp.description,
        COALESCE(ARRAY_AGG(DISTINCT s.name ORDER BY s.name) FILTER (WHERE s.name IS NOT NULL), '{{}}') AS skills,
        c.logo_url,
        c.logo_status,
        c.website_url,
        jp.company_apply_url,
        jp.linkedin_url,
        jp.simplify_url,
        jp.locations,
        jp.compensation,
        jp.term_season,
        jp.term_year,
        jp.experience_level
    FROM job_postings jp
    JOIN companies c ON jp.company_id = c.id
    LEFT JOIN locations l ON jp.location_id = l.id
    LEFT JOIN job_posting_skills jps ON jp.id = jps.job_posting_id
    LEFT JOIN skills s ON jps.skill_id = s.id
    WHERE jp.job_id = %s AND jp.is_active = TRUE AND jp.source_name != 'sample' AND jp.source_name IN {official_sources_sql()} AND jp.is_eligible_role = TRUE
    GROUP BY jp.id, jp.job_id, jp.title, c.name, c.logo_url, c.logo_status, c.website_url, l.location, l.country, jp.workplace_type, jp.role_type, jp.source_name, jp.source_url, jp.posted_at, jp.created_at, jp.description, jp.company_apply_url, jp.linkedin_url, jp.simplify_url;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query, (job_id,))
            row = cur.fetchone()
            if not row:
                cur.execute(
                    "SELECT 1 FROM job_postings WHERE job_id = %s AND is_active = FALSE",
                    (job_id,),
                )
                if cur.fetchone():
                    raise HTTPException(status_code=410, detail="Job posting has been removed or expired.")
                raise HTTPException(status_code=404, detail=f"Job posting '{job_id}' not found.")

            return {
                "locations": row[19] if len(row) > 19 else [],
                "compensation": row[20] if len(row) > 20 else None,
                "term_season": row[21] if len(row) > 21 else None,
                "term_year": row[22] if len(row) > 22 else None,
                "academic_term": format_academic_term(row[21], row[22]) if len(row) > 22 else None,
                "experience_level": row[23] if len(row) > 23 else None,
                "job_id": row[0],
                "title": row[1],
                "company": row[2],
                "location": row[3],
                "country": row[4],
                "workplace_type": row[5],
                "role_type": row[6],
                "source_name": row[7],
                "source_url": row[8],
                "company_apply_url": row[16] if (len(row) > 16 and row[16]) else (row[8] if row[8] and "linkedin.com" not in row[8] and "simplify.jobs" not in row[8] and "indeed.com" not in row[8] else None),
                "linkedin_url": row[17] if (len(row) > 17 and row[17]) else (row[8] if row[8] and "linkedin.com" in row[8] else None),
                "simplify_url": row[18] if (len(row) > 18 and row[18]) else (row[8] if row[8] and "simplify.jobs" in row[8] else None),
                "posted_at": row[9],
                "posted_at_precision": posted_at_precision(row[7], row[9]),
                "created_at": row[10],
                "freshness_status": classify_freshness_status(
                    posted_at=row[9],
                    created_at=row[10],
                    is_active=True,
                ),
                "recently_posted": is_job_recently_posted(
                    posted_at=row[9],
                ),
                "description": row[11],
                "skills": list(row[12]) if row[12] else [],
                "company_logo_url": row[13] if len(row) > 13 else None,
                "company_logo_status": row[14] if len(row) > 14 else None,
                "company_website_url": row[15] if len(row) > 15 else None,
            }
    except HTTPException:
        raise
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/jobs/%s: %s", job_id, err)
        raise HTTPException(status_code=500, detail="Database query error.")
    except Exception as err:
        logger.error("Unexpected error in /api/jobs/%s: %s", job_id, err)
        raise HTTPException(status_code=500, detail="Internal server error.")
