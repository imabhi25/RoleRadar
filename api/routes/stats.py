"""Source health and market dashboard endpoints."""

from datetime import datetime
import logging
from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException, Query, Response
import psycopg2

from api import database
from api.job_filters import (
    canonicalize_countries,
    reject_nul,
)
from api.schemas import (
    BreakdownItem,
    CountryStats,
    OverviewStats,
    SkillStats,
    SourceStatus,
)
from api.visibility import (
    SOURCE_FRESHNESS_SLO_HOURS,
    get_target_postings_cte,
)
from ingestion.freshness import (
    RECENTLY_POSTED_DAYS,
)
from ingestion.normalizer import (
    official_sources_sql,
)

logger = logging.getLogger("api")
router = APIRouter()


@router.get("/api/sources/status", response_model=List[SourceStatus])
def get_source_status(response: Response, official_only: bool = False):
    """Per-source refresh health, judged against a freshness SLO (SOURCE_FRESHNESS_SLO_HOURS, default 24h).

    Per tracked employer (source_name, company_identifier) we take its latest finished run and its latest
    *successful* run. A source is:

    - "stale"    when any employer's last successful sync is older than the SLO, or it never succeeded. This is the
                 check that was missing: when the ingestion cron dies before writing a run, every employer's
                 *latest* run is still the old "success", so status alone said "healthy" weeks later;
    - "degraded" when every employer is inside the SLO but some latest run failed or only partly succeeded;
    - "healthy"  only when every employer's latest run succeeded AND succeeded inside the SLO.

    last_success_at is the most recent success across the source, oldest_success_at the least recent (the one the SLO
    is judged on). Error text is deliberately not exposed. official_only=true limits to the public feed's sources.
    """
    source_filter = f"WHERE t.source_name IN {official_sources_sql()}" if official_only else ""
    slo_hours = int(SOURCE_FRESHNESS_SLO_HOURS)
    query = f"""
    WITH latest AS (
        SELECT DISTINCT ON (source_name, company_identifier)
               source_name, company_identifier, status, started_at
        FROM sync_runs
        WHERE status <> 'running'
        ORDER BY source_name, company_identifier, started_at DESC
    ), last_ok AS (
        SELECT source_name, company_identifier, MAX(completed_at) AS at
        FROM sync_runs WHERE status = 'success'
        GROUP BY source_name, company_identifier
    ), tracked AS (
        SELECT l.source_name, l.company_identifier, l.status, l.started_at, o.at AS last_ok_at,
               (o.at IS NULL OR o.at < NOW() - make_interval(hours => %s)) AS is_stale
        FROM latest l
        LEFT JOIN last_ok o USING (source_name, company_identifier)
    ), active AS (
        SELECT source_name, COUNT(*) AS n FROM job_postings WHERE is_active AND is_eligible_role GROUP BY source_name
    )
    SELECT t.source_name,
           COUNT(*) AS tracked,
           COUNT(*) FILTER (WHERE t.status = 'success') AS ok,
           COUNT(*) FILTER (WHERE t.status <> 'success') AS degraded,
           COUNT(*) FILTER (WHERE t.is_stale) AS stale,
           COALESCE(MAX(a.n), 0) AS active_jobs,
           MAX(t.last_ok_at) AS last_success_at,
           CASE WHEN bool_or(t.last_ok_at IS NULL) THEN NULL ELSE MIN(t.last_ok_at) END AS oldest_success_at,
           MAX(t.started_at) AS last_attempt_at
    FROM tracked t
    LEFT JOIN active a ON a.source_name = t.source_name
    {source_filter}
    GROUP BY t.source_name
    ORDER BY t.source_name;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query, (slo_hours,))
            rows = cur.fetchall()
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/sources/status: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")
    # Monitoring data: short shared cache only, so a dashboard poll cannot hammer the database.
    response.headers["Cache-Control"] = "public, max-age=30, s-maxage=60"
    return [
        {
            "source_name": r[0],
            "status": "stale" if r[4] else ("degraded" if r[3] else "healthy"),
            "companies_tracked": r[1],
            "companies_ok": r[2],
            "companies_degraded": r[3],
            "companies_stale": r[4],
            "active_jobs": int(r[5]),
            "last_success_at": r[6],
            "oldest_success_at": r[7],
            "last_attempt_at": r[8],
            "freshness_slo_hours": slo_hours,
        }
        for r in rows
    ]


# Stats are aggregates over the whole public feed that only change when ingestion runs (a few times a day), and the
# dashboard requests six of them per page view. Let browsers keep them for a minute and the CDN for five, and serve a
# stale copy while revalidating, so most views never reach the function or the database.
STATS_CACHE_CONTROL = "public, max-age=60, s-maxage=300, stale-while-revalidate=600"


def _cache_stats(response: Response) -> None:
    response.headers["Cache-Control"] = STATS_CACHE_CONTROL


@router.get("/api/stats/overview", response_model=OverviewStats)
def get_overview_stats(
    response: Response,
    country: Optional[List[str]] = Query(default=None, description="Optional country scope, identical to /api/jobs (a job counts for a country when any of its locations is there)"),
):
    """
    Returns aggregate counts for postings, companies, locations, and skills,
    along with the last successful completed ingestion refresh timestamp.
    Uses active, fresh real jobs if present, falling back to sample jobs when none exist.
    Explicitly distinguishes total active postings from recently_posted_postings.
    With ?country=, every figure is scoped with the same rule /api/jobs uses, so the totals match the job list.
    """
    _cache_stats(response)
    reject_nul(country)
    countries = canonicalize_countries(country)
    if countries:
        placeholders = ", ".join(["LOWER(%s)"] * len(countries))
        cte = get_target_postings_cte(extra_columns="jp.locations") + f""",
    scoped_postings AS (
        SELECT * FROM target_postings tp
        WHERE LOWER(tp.country) IN ({placeholders})
           OR EXISTS (SELECT 1 FROM jsonb_to_recordset(tp.locations) AS jl(location text, country text) WHERE LOWER(jl.country) IN ({placeholders}))
    )
    """
        scope = "scoped_postings"
        params: List[Any] = countries * 2
    else:
        cte = get_target_postings_cte()
        scope = "target_postings"
        params = []
    query = f"""
    {cte}
    SELECT
        (SELECT COUNT(*) FROM {scope}) AS total_postings,
        (SELECT COUNT(DISTINCT company_id) FROM {scope}) AS total_companies,
        (SELECT COUNT(DISTINCT location_id) FROM {scope} WHERE location_id IS NOT NULL) AS total_locations,
        (SELECT COUNT(DISTINCT jps.skill_id)
         FROM job_posting_skills jps
         JOIN {scope} tp ON jps.job_posting_id = tp.id) AS total_skills,
        (SELECT COUNT(*) FROM {scope} WHERE posted_at IS NOT NULL AND posted_at >= NOW() - INTERVAL '{RECENTLY_POSTED_DAYS} days' AND posted_at <= NOW() + INTERVAL '1 hour') AS recently_posted_postings,
        COALESCE(
            (SELECT MAX(completed_at) FROM sync_runs WHERE status = 'success'),
            (SELECT MAX(last_seen_at) FROM job_postings WHERE is_active = TRUE),
            (SELECT MAX(updated_at) FROM job_postings)
        ) AS last_refreshed_at;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query, params or None)
            row = cur.fetchone()
            last_refreshed = None
            if row and len(row) > 5 and row[5] is not None:
                if isinstance(row[5], datetime):
                    last_refreshed = row[5]
                elif isinstance(row[5], str):
                    try:
                        last_refreshed = datetime.fromisoformat(row[5])
                    except Exception:
                        pass
            return {
                "total_postings": row[0] if row else 0,
                "total_companies": row[1] if row else 0,
                "total_locations": row[2] if row else 0,
                "total_skills": row[3] if row else 0,
                "recently_posted_postings": int(row[4]) if row and len(row) > 4 and row[4] is not None else 0,
                "last_refreshed_at": last_refreshed,
            }
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/stats/overview: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")
    except Exception as err:
        logger.error("Unexpected error in /api/stats/overview: %s", err)
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.get("/api/stats/countries", response_model=List[CountryStats])
def get_country_stats(response: Response):
    """
    Returns geographic distribution of job postings ranked by count descending.
    Operates on the identical deduplicated population as /api/jobs and /api/stats/overview.
    """
    _cache_stats(response)
    cte = get_target_postings_cte()
    query = f"""
    {cte},
    known_country_postings AS (
        SELECT DISTINCT tp.id, loc.country
        FROM target_postings tp
        JOIN job_postings jp ON jp.id = tp.id
        CROSS JOIN LATERAL jsonb_to_recordset(
            CASE WHEN jsonb_array_length(jp.locations) > 0 THEN jp.locations
                 ELSE jsonb_build_array(jsonb_build_object('country', tp.country)) END
        ) AS loc(country text)
        WHERE loc.country IN ('United States', 'Canada')
    )
    SELECT
        kcp.country,
        COUNT(kcp.id) AS postings,
        ROUND((COUNT(kcp.id)::numeric / NULLIF((SELECT COUNT(*) FROM known_country_postings), 0) * 100), 1) AS share_pct
    FROM known_country_postings kcp
    GROUP BY kcp.country
    ORDER BY postings DESC, LOWER(kcp.country) ASC;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
            return [
                {
                    "country": row[0],
                    "postings": row[1],
                    "share_pct": float(row[2]) if row[2] is not None else 0.0,
                }
                for row in rows
            ]
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/stats/countries: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")
    except Exception as err:
        logger.error("Unexpected error in /api/stats/countries: %s", err)
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.get("/api/stats/skills", response_model=List[SkillStats])
def get_skill_stats(response: Response):
    """
    Returns ranked skills by posting mentions and frequency percentage.
    Operates on the identical deduplicated population as /api/jobs and /api/stats/overview.
    """
    _cache_stats(response)
    cte = get_target_postings_cte()
    query = f"""
    {cte}
    SELECT
        ROW_NUMBER() OVER (ORDER BY COUNT(jps.job_posting_id) DESC, LOWER(s.name) ASC) AS rank,
        s.name AS skill,
        COUNT(jps.job_posting_id) AS mentions,
        ROUND((COUNT(jps.job_posting_id)::numeric / NULLIF((SELECT COUNT(*) FROM target_postings), 0) * 100), 1) AS frequency_pct
    FROM skills s
    JOIN job_posting_skills jps ON s.id = jps.skill_id
    JOIN target_postings tp ON jps.job_posting_id = tp.id
    GROUP BY s.name
    ORDER BY mentions DESC, LOWER(s.name) ASC;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
            return [
                {
                    "rank": int(row[0]),
                    "skill": row[1],
                    "mentions": int(row[2]),
                    "frequency_pct": float(row[3]) if row[3] is not None else 0.0,
                }
                for row in rows
            ]
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/stats/skills: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")
    except Exception as err:
        logger.error("Unexpected error in /api/stats/skills: %s", err)
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.get("/api/stats/roles", response_model=List[BreakdownItem])
def get_role_stats(response: Response):
    """
    Returns breakdown of active SWE postings by role type.
    Operates on the identical deduplicated population as /api/jobs and /api/stats/overview.
    """
    _cache_stats(response)
    cte = get_target_postings_cte()
    query = f"""
    {cte},
    grouped AS (
        SELECT
            COALESCE(NULLIF(TRIM(tp.role_type), ''), 'unspecified') AS role_type,
            COUNT(tp.id) AS count
        FROM target_postings tp
        GROUP BY COALESCE(NULLIF(TRIM(tp.role_type), ''), 'unspecified')
    )
    SELECT
        g.role_type,
        g.count,
        ROUND((g.count::numeric / NULLIF((SELECT COUNT(*) FROM target_postings), 0) * 100), 1) AS share_pct
    FROM grouped g
    ORDER BY g.count DESC, g.role_type ASC;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
            return [
                {
                    "category": row[0],
                    "count": int(row[1]),
                    "share_pct": float(row[2]) if row[2] is not None else 0.0,
                }
                for row in rows
            ]
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/stats/roles: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")
    except Exception as err:
        logger.error("Unexpected error in /api/stats/roles: %s", err)
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.get("/api/stats/workplace", response_model=List[BreakdownItem])
def get_workplace_stats(response: Response):
    """
    Returns breakdown of active SWE postings by workplace type.
    Operates on the identical deduplicated population as /api/jobs and /api/stats/overview.
    """
    _cache_stats(response)
    cte = get_target_postings_cte()
    query = f"""
    {cte},
    grouped AS (
        SELECT
            COALESCE(NULLIF(TRIM(tp.workplace_type), ''), 'unspecified') AS workplace_type,
            COUNT(tp.id) AS count
        FROM target_postings tp
        GROUP BY COALESCE(NULLIF(TRIM(tp.workplace_type), ''), 'unspecified')
    )
    SELECT
        g.workplace_type,
        g.count,
        ROUND((g.count::numeric / NULLIF((SELECT COUNT(*) FROM target_postings), 0) * 100), 1) AS share_pct
    FROM grouped g
    ORDER BY g.count DESC, g.workplace_type ASC;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
            return [
                {
                    "category": row[0],
                    "count": int(row[1]),
                    "share_pct": float(row[2]) if row[2] is not None else 0.0,
                }
                for row in rows
            ]
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/stats/workplace: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")
    except Exception as err:
        logger.error("Unexpected error in /api/stats/workplace: %s", err)
        raise HTTPException(status_code=500, detail="Internal server error.")


@router.get("/api/stats/companies", response_model=List[BreakdownItem])
def get_company_stats(response: Response):
    """
    Returns top 10 hiring companies by active SWE postings.
    Operates on the identical deduplicated population as /api/jobs and /api/stats/overview.
    """
    _cache_stats(response)
    cte = get_target_postings_cte()
    query = f"""
    {cte}
    SELECT
        c.name AS company,
        COUNT(tp.id) AS count,
        ROUND((COUNT(tp.id)::numeric / NULLIF((SELECT COUNT(*) FROM target_postings), 0) * 100), 1) AS share_pct
    FROM target_postings tp
    JOIN companies c ON tp.company_id = c.id
    GROUP BY c.name
    ORDER BY count DESC, LOWER(c.name) ASC
    LIMIT 10;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
            return [
                {
                    "category": row[0],
                    "count": int(row[1]),
                    "share_pct": float(row[2]) if row[2] is not None else 0.0,
                }
                for row in rows
            ]
    except psycopg2.Error as err:
        logger.error("Database query failed in /api/stats/companies: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")
    except Exception as err:
        logger.error("Unexpected error in /api/stats/companies: %s", err)
        raise HTTPException(status_code=500, detail="Internal server error.")
