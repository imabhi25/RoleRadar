"""Which postings the public may see: age window, source freshness and deduplication."""

from datetime import datetime, timezone
import os
from typing import Callable, Optional

from ingestion.freshness import (
    get_public_visibility_sql_predicate,
)
from ingestion.normalizer import (
    get_user_facing_geography_sql_predicate,
    official_sources_sql,
)


# Freshness SLOs. A source whose employers have not all synced successfully within SOURCE_FRESHNESS_SLO_HOURS is
# never reported "healthy"; a posting its employer's ATS has not confirmed within STALE_SOURCE_DAYS is not served.
SOURCE_FRESHNESS_SLO_HOURS = int(os.getenv("SOURCE_FRESHNESS_SLO_HOURS", "24"))
STALE_SOURCE_DAYS = int(os.getenv("STALE_SOURCE_DAYS", "7"))


def get_source_sync_freshness_sql_predicate(table_alias: str = "jp", days: Optional[int] = None) -> str:
    """Hide postings whose employer source has not successfully synced within STALE_SOURCE_DAYS.

    Every successful sync that still lists a job bumps its last_seen_at (ingestion/pipeline.py), and a sync that no
    longer lists it deactivates it. So "last_seen_at older than N days" means exactly "this employer has had no
    successful sync confirming the job for N days" (the ingestion cron has been failing, the ATS is rate limiting us,
    the board moved...). Such a job may long be closed, so it must not be shown as live, whatever its posted date.
    Per posting rather than a join on sync_runs: no join, and it is served by idx_job_postings_active_last_seen.
    """
    window = int(STALE_SOURCE_DAYS if days is None else days)
    return f"{table_alias}.last_seen_at >= NOW() - INTERVAL '{window} days'"


def get_public_listing_sql_predicate(table_alias: str = "jp") -> str:
    """The public window (age, ingestion/freshness.py) AND the source-sync freshness rule above."""
    return (
        f"({get_public_visibility_sql_predicate(table_alias=table_alias)} "
        f"AND {get_source_sync_freshness_sql_predicate(table_alias)})"
    )


def _public_age_window(alias: str) -> str:
    return get_public_visibility_sql_predicate(table_alias=alias)


def get_deduplication_sql_predicate(
    table_alias: str = "jp",
    window: Optional[Callable[[str], str]] = _public_age_window,
) -> str:
    """Suppress only matching source identities or exact job URLs, never text similarity.

    The winner of a duplicate group (the highest id) is chosen only among *candidates*: copies that pass the same
    visibility rules as the row itself, including the requested age `window` (a function of the table alias, e.g. the
    30-day public window, "today", "week"; None for the unbounded view) and the source-sync freshness rule. Otherwise
    a newer-id copy that is outside the window (posted 40 days ago, still listed today) would suppress the visible
    copy (posted yesterday) and then be hidden by the window itself, so neither would be shown.

    "No later duplicate by source id OR by URL" is written as two separate NOT EXISTS terms. A single NOT EXISTS with
    an OR between the two keys cannot be hash-joined, so PostgreSQL compared every row with every other row (about
    2.5 million comparisons for 3,700 jobs, and quadratic as the inventory grows). Each equality key on its own is
    a hash anti join. The two forms are logically identical.
    """
    window_sql = f"\n          AND {window('jp2')}" if window else ""

    def later_duplicate(match: str) -> str:
        return f"""NOT EXISTS (
        SELECT 1 FROM job_postings jp2
        JOIN locations l2 ON l2.id = jp2.location_id
        WHERE jp2.is_active = TRUE
          AND jp2.is_eligible_role = TRUE
          AND {get_user_facing_geography_sql_predicate(location_alias="l2")}
          AND jp2.source_name IN {official_sources_sql()}
          AND {get_source_sync_freshness_sql_predicate("jp2")}{window_sql}
          AND jp2.id > {table_alias}.id
          AND {match}
    )"""

    # Written as plain equalities (not NULLIF(jp2.source_job_id, '') = ...) so PostgreSQL can probe the unique
    # (source_name, source_job_id) index; the NULLIF form forced a scan of every active row of the same source per
    # candidate (~470k buffer hits for one search). Same truth table: '' never matches, NULL never matches.
    same_source_id = (
        f"jp2.source_name = {table_alias}.source_name "
        f"AND jp2.source_job_id = {table_alias}.source_job_id AND jp2.source_job_id <> ''"
    )
    same_url = (
        "NULLIF(split_part(jp2.source_url, '#', 1), '') = "
        f"NULLIF(split_part({table_alias}.source_url, '#', 1), '')"
    )
    return f"({later_duplicate(same_source_id)} AND {later_duplicate(same_url)})"


DATE_ONLY_SOURCES = ("workday", "amazon", "shopify", "phenom", "successfactors")


def posted_at_precision(source_name: Optional[str], posted_at: Optional[datetime]) -> Optional[str]:
    """"date" for calendar-date-only postings (the source gave no time of day), "time" for real timestamps."""
    if posted_at is None:
        return None
    if (source_name or "").lower() in DATE_ONLY_SOURCES:
        return "date"
    stamp = posted_at.astimezone(timezone.utc) if posted_at.tzinfo else posted_at
    return "date" if (stamp.hour, stamp.minute, stamp.second, stamp.microsecond) == (0, 0, 0, 0) else "time"


def get_target_postings_cte(extra_columns: str = "") -> str:
    """
    Returns the centralized CTE for target active postings matching all visibility rules:
    - Active jobs verified by official ATS feeds
    - Eligible user-facing geography (United States and Canada)
    - Strict deduplication rules
    - The 30-day public visibility window (age hides a job from the public list; it never deactivates it).
      Active status itself is still determined solely by source presence.
    """
    geography_predicate = get_user_facing_geography_sql_predicate(location_alias="l")
    dedup_predicate = get_deduplication_sql_predicate(table_alias="jp")
    cols = f", {extra_columns}" if extra_columns else ""
    return f"""
    WITH active_real AS (
        SELECT jp.id, jp.company_id, jp.location_id, jp.posted_at, jp.created_at, jp.role_type, jp.workplace_type, l.country{cols}
        FROM job_postings jp
        JOIN locations l ON jp.location_id = l.id
        WHERE jp.source_name != 'sample' AND jp.source_name IN {official_sources_sql()} AND jp.is_eligible_role = TRUE
          AND jp.is_active = TRUE
          AND {geography_predicate}
          AND {dedup_predicate}
          AND {get_public_listing_sql_predicate("jp")}
    ),
    target_postings AS (
        SELECT * FROM active_real
    )
    """
