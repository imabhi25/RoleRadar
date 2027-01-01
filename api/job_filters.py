"""Job search building blocks: parameter parsing, location/skill matching and recommended ranking."""

import re
from typing import Any, Dict, List, Optional, Tuple, Union

from fastapi import HTTPException

from ingestion.normalizer import (
    EARLY_CAREER_ROLE_TYPES,
    SUPPORTED_TERM_SEASONS,
)


VALID_WORKPLACE_TYPES = {"remote", "hybrid", "on_site", "onsite", "unspecified"}
# "recent" (default, alias "45d") is the public 45-day visibility window; "all" is the unbounded
# internal/debug view of every source-active job; the others narrow the public window further.
VALID_FRESHNESS_FILTERS = {"recent", "all", "today", "week", "14d", "30d", "90d"}
FRESHNESS_WINDOW_DAYS = {"week": 7, "14d": 14}   # "30d" IS the default public window (see below)
# "90d" follows the public-window rules (undated jobs included) over a longer period. The site's Early-Career Canada view
# uses it: campus and new-grad postings open months before they close.
EXTENDED_VISIBILITY_DAYS = 90
ROLE_NORMALIZATION_MAP = {
    "fulltime": "full_time",
    "full_time": "full_time",
    "intern": "internship",
    "internship": "internship",
    "coop": "co_op",
    "co_op": "co_op",
    "newgrad": "new_grad",
    "new_grad": "new_grad",
    "entrylevel": "entry_level",
    "entry_level": "entry_level",
    "entry": "entry_level",
}

# Search words that mean an early-career role type: matched on role_type first, title text second.
EARLY_CAREER_SEARCH_TOKENS = {
    "coop": ("co_op", r"\yco[ -]?ops?\y"),
    "newgrad": ("new_grad", r"\ynew[ -]?grad(?:uate)?s?\y"),
    "entrylevel": ("entry_level", r"\yentry[ -]?level\y"),
}

VALID_SORTS = "^(recommended|newest|oldest|company|title)$"

CANADIAN_METROS: Dict[str, str] = {
    "toronto": r"\y(?:toronto|gta|greater toronto area|mississauga|brampton|markham|vaughan|richmond hill|oakville|burlington|milton|pickering|ajax|whitby|oshawa|newmarket|aurora|king|halton hills|caledon|scarborough|north york|etobicoke|(?<!new\s)york|east york)\y",
    "gta": r"\y(?:toronto|gta|greater toronto area|mississauga|brampton|markham|vaughan|richmond hill|oakville|burlington|milton|pickering|ajax|whitby|oshawa|newmarket|aurora|king|halton hills|caledon|scarborough|north york|etobicoke|(?<!new\s)york|east york)\y",
    "vancouver": r"\y(?:vancouver|greater vancouver|metro vancouver|burnaby|richmond|surrey|coquitlam|north vancouver|west vancouver|delta|langley|new westminster|port coquitlam|port moody)\y",
    "montreal": r"\y(?:montreal|montréal|greater montreal|grand montréal|laval|longueuil|brossard|kirkland|dorval|pointe claire|pointe-claire|westmount|saint laurent|saint-laurent|boucherville|terrebonne)\y",
    "ottawa": r"\y(?:ottawa|gatineau|national capital region|kanata|nepean|gloucester|orleans)\y",
    "waterloo": r"\y(?:waterloo|kitchener|kitchener-waterloo|kw|cambridge|guelph)\y",
    "calgary": r"\y(?:calgary|greater calgary|airdrie|cochrane|okotoks|chestermere)\y",
    "edmonton": r"\y(?:edmonton|greater edmonton|st albert|st\. albert|sherwood park|spruce grove|leduc)\y",
}

US_METROS: Dict[str, str] = {
    "san francisco, ca": r"\y(?:san francisco|sf|south san francisco)\y",
    "san francisco": r"\y(?:san francisco|sf|south san francisco)\y",
    "sf": r"\y(?:san francisco|sf)\y",
    "new york, ny": r"\y(?:new york|nyc|new york city|manhattan|brooklyn)\y",
    "new york": r"\y(?:new york|nyc|new york city|manhattan|brooklyn)\y",
    "nyc": r"\y(?:new york|nyc|new york city|manhattan|brooklyn)\y",
    "seattle, wa": r"\y(?:seattle|bellevue|redmond)\y",
    "seattle": r"\y(?:seattle|bellevue|redmond)\y",
}

POSITIVE_SPONSORSHIP_REGEX = (
    r"\y(?:"
    r"visa sponsorship (?:is )?(?:available|provided|offered|supported)|"
    r"(?:will|can|able to)\s+sponsor (?:(?:work |employment )?visas?|candidates?|foreign nationals?|work authorization)|"
    r"offers? (?:visa |work )?sponsorship|"
    r"eligible for (?:visa |work )?sponsorship|"
    r"(?:h-?1b|tn|work permit) sponsorship (?:is )?(?:available|provided|offered)"
    r")\y"
)

NEGATION_SPONSORSHIP_REGEX = (
    r"\y(?:"
    r"(?:do(?:es)?\s+not|not|cannot|can\s+not|won'?t|will\s+not|unable\s+to|not\s+able\s+to)\s+(?:offer|provide|support|give|sponsor)\s+(?:[a-z0-9_-]+\s+){0,3}(?:visas?|sponsorship)|"
    r"(?:no|without|not\s+requiring)\s+(?:[a-z0-9_-]+\s+){0,2}(?:visa\s+)?sponsorship|"
    r"not\s+(?:currently\s+)?offering\s+(?:visa\s+)?sponsorship|"
    r"not\s+eligible\s+for\s+(?:visa\s+)?sponsorship"
    r")\y"
)

GENERAL_NOT_REQUIRED_REGEX = (
    r"\y(?:"
    r"no\s+(?:visa\s+)?sponsorship\s+(?:available|provided|offered|required)|"
    r"(?:do(?:es)?\s+not|not|cannot|can\s+not|won'?t|will\s+not|unable\s+to|not\s+able\s+to)\s+(?:offer|provide|support|give|sponsor)\s+(?:[a-z0-9_-]+\s+){0,3}(?:visas?|sponsorship)|"
    r"not\s+(?:currently\s+)?offering\s+(?:visa\s+)?sponsorship|"
    r"not\s+eligible\s+for\s+(?:visa\s+)?sponsorship|"
    r"without\s+(?:requiring\s+)?(?:employer\s+|company\s+)?(?:visa\s+)?sponsorship"
    r")\y"
)

CANADA_NOT_REQUIRED_REGEX = (
    r"\y(?:"
    r"(?:authorized|authorised|entitled)\s+to\s+work\s+in\s+canada\s+without\s+(?:requiring\s+)?(?:employer\s+|company\s+)?(?:visa\s+)?sponsorship|"
    r"canadian\s+citizen(?:ship)?(?:\s+or\s+permanent\s+residen(?:t|cy))?\s+required|"
    r"requires\s+canadian\s+citizenship"
    r")\y"
)

US_NOT_REQUIRED_REGEX = (
    r"(?:\y(?:authorized|authorised|entitled)\s+to\s+work\s+in\s+(?:the\s+)?(?:u\.?s\.?|united\s+states)\s+without\s+(?:requiring\s+)?(?:employer\s+|company\s+)?(?:visa\s+)?sponsorship|"
    r"(?:\y|(?<=\s))(?:u\.?s\.?|us)\s+citizen(?:ship)?(?:\s+or\s+permanent\s+residen(?:t|cy))?\s+required|"
    r"\yrequires\s+(?:u\.?s\.?|us)\s+citizenship)"
)


# Description matching for synonym searches, as to_tsquery() text over jp.search_words (migration 017). Each entry is
# the lexeme form of the regex it replaces in `synonyms` below: an alternative is "|", a multi-word alternative is
# words joined with "&" (search_words keeps word membership, not order, so "software engineer" matches when both
# words occur in the description; titles and skills still use the exact regex).
SYNONYM_TSQUERIES: Dict[str, Tuple[str, Optional[str]]] = {
    # token: (single-word alternatives, multi-word alternatives or None)
    "swe": ("swe", "software & (engineer | engineering | developer)"),
    "sre": ("sre", "site & reliability"),
    "ml": ("ml", "machine & learning"),
    "ai": ("ai", "artificial & intelligence"),
    "k8s": ("k8s | kubernetes", None),
    "kubernetes": ("k8s | kubernetes", None),
    "postgres": ("postgres | postgresql", None),
    "postgresql": ("postgres | postgresql", None),
    "js": ("js | javascript", None),
    "javascript": ("js | javascript", None),
    "ts": ("ts | typescript", None),
    "typescript": ("ts | typescript", None),
    "backend": ("backend", "back & end"),
    "frontend": ("frontend", "front & end"),
    "fullstack": ("fullstack", "full & stack"),
}

# The description with HTML tags replaced by spaces. Only ever evaluated as a re-check on rows a search_words
# pre-filter already matched, never across the whole table.
STRIPPED_DESCRIPTION_SQL = "regexp_replace(COALESCE(jp.description, ''), '<[^>]*>', ' ', 'g')"


def synonym_description_clause(token: str, pattern: str) -> Tuple[str, List[Any]]:
    """SQL + params matching a synonym search (swe, k8s, backend, ...) in the job description.

    Single-word alternatives are an exact lexeme match on search_words. Multi-word alternatives can only be
    pre-filtered there (search_words knows which words occur, not their order or distance: "back office through year
    end" contains both "back" and "end"), so those rows are re-checked with the original word-boundary regex against
    the tag-stripped description.
    """
    singles, phrases = SYNONYM_TSQUERIES[token]
    sql = "jp.search_words @@ to_tsquery('simple', %s)"
    params: List[Any] = [singles]
    if phrases:
        sql = f"({sql} OR (jp.search_words @@ to_tsquery('simple', %s) AND {STRIPPED_DESCRIPTION_SQL} ~* %s))"
        params += [phrases, pattern]
    return sql, params


_NON_WORD = re.compile(r"[^0-9a-z]+")


def description_word_clause(aliases: List[str], pattern: str) -> Tuple[str, List[Any]]:
    """SQL + params matching a skill word (any of its aliases) in the job description.

    Uses the precomputed jp.search_words tsvector: no HTML stripping and no regex over ~7 KB of text per row at request
    time. search_words splits text on every non-alphanumeric character, so an alias is split the same way here.

    Plain words (python, kubernetes, rust) are an exact lexeme match: whole-word semantics. Aliases with symbols
    (c++, c#, .net, node.js) lose those symbols in a tsvector ("c++" -> "c"), so for them the lexeme test is only a
    cheap pre-filter and the original whole-word regex re-checks the tag-stripped description of the rows that pass it.
    """
    words = [_NON_WORD.sub(" ", alias.lower()).strip() for alias in aliases]
    words = [w for w in words if w]
    tsquery_sql = " || ".join(["plainto_tsquery('simple', %s)"] * len(words)) or "''::tsquery"
    lexeme_sql = f"jp.search_words @@ ({tsquery_sql})"
    if all(re.fullmatch(r"[0-9a-z]+", alias.lower()) for alias in aliases):
        return lexeme_sql, list(words)
    # Re-check against the tag-stripped text, never the raw HTML: <span title="C++">C</span> is not about C++.
    return f"({lexeme_sql} AND {STRIPPED_DESCRIPTION_SQL} ~* %s)", [*words, pattern]


def resolve_metro_regex(term: str) -> Optional[str]:
    """Returns regex pattern if term refers to a recognized Canadian metro region."""
    cleaned = term.strip().lower()
    cleaned = re.sub(r"\s*\([^)]*\)", "", cleaned).strip()
    return CANADIAN_METROS.get(cleaned)


def resolve_us_metro_regex(term: str) -> Optional[str]:
    """Returns regex pattern if term refers to a recognized US metro region."""
    cleaned = term.strip().lower()
    return US_METROS.get(cleaned)


_CANADA_LOCATION_SQL = (
    "(l.country = 'Canada' OR EXISTS (SELECT 1 FROM jsonb_to_recordset(jp.locations) "
    "AS jl(location text, country text) WHERE jl.country = 'Canada'))"
)
_EARLY_CAREER_SQL = "jp.role_type IN (" + ", ".join(f"'{r}'" for r in EARLY_CAREER_ROLE_TYPES) + ")"
def _posted_within(days: int) -> str:
    return f"(jp.posted_at IS NOT NULL AND jp.posted_at >= NOW() - INTERVAL '{days} days')"


_SENIOR_TITLE_REGEX = r"\y(?:senior|sr|staff|principal|lead|director|head|manager|architect|distinguished|vp)\y"
# A verified internship / co-op classification (role type from the source, or the experience level derived from the
# title/description by jobber_experience_level, migration 020) is the strongest signal and wins over any seniority word
# in the title: "Technical Program Manager Intern" is an internship, not a manager role — unless the posting requires
# 2+ years of experience (reclassified to mid/senior).
_INTERNSHIP_RANK_SQL = (
    "(COALESCE(jp.experience_level, '') = 'internship' OR "
    "(jp.role_type IN ('internship', 'co_op') AND COALESCE(jp.experience_level, '') NOT IN ('mid', 'senior')))"
)
# Senior = derived level "senior", or a seniority word in the title, unless the posting is a verified internship/co-op.
_SENIOR_RANK_SQL = (
    f"(NOT {_INTERNSHIP_RANK_SQL} AND "
    f"(COALESCE(jp.experience_level, '') = 'senior' OR jp.title ~* '{_SENIOR_TITLE_REGEX}'))"
)
# Early career = internship/co-op, or a new-grad / entry-level classification that no mid/senior signal contradicts.
_EARLY_CAREER_RANK_SQL = (
    f"({_INTERNSHIP_RANK_SQL} OR "
    f"(({_EARLY_CAREER_SQL} OR COALESCE(jp.experience_level, '') = 'entry') "
    f"AND COALESCE(jp.experience_level, '') NOT IN ('mid', 'senior') AND NOT {_SENIOR_RANK_SQL}))"
)

# Recommended ordering for RoleRadar's audience (students and new grads, Canada first). Lower bucket ranks first;
# inside a bucket, newest first. Seniority is checked before location, so a Staff Engineer role never outranks an
# internship however recent or Canadian it is:
#   1 Canada early-career (internship / co-op / new grad / entry level)
#   2 early-career elsewhere (US, remote)
#   3 Canada, not senior (mid / unspecified level), posted within 7 days
#   4 Canada, not senior, older
#   5 remote, not senior
#   6 everything else that is not senior
#   7 senior / staff / principal / lead / manager roles in Canada
#   8 senior, elsewhere
RECOMMENDED_RANK_SQL = f"""CASE
        WHEN {_EARLY_CAREER_RANK_SQL} AND {_CANADA_LOCATION_SQL} THEN 1
        WHEN {_EARLY_CAREER_RANK_SQL} THEN 2
        WHEN {_SENIOR_RANK_SQL} AND {_CANADA_LOCATION_SQL} THEN 7
        WHEN {_SENIOR_RANK_SQL} THEN 8
        WHEN {_CANADA_LOCATION_SQL} AND {_posted_within(7)} THEN 3
        WHEN {_CANADA_LOCATION_SQL} THEN 4
        WHEN jp.workplace_type = 'remote' OR l.location ~* '\\yremote\\y' THEN 5
        ELSE 6
    END"""


def format_academic_term(season: Optional[str], year: Optional[int]) -> Optional[str]:
    return f"{season.title()} {year}" if season in SUPPORTED_TERM_SEASONS and year else None


# Curated Location dropdown entries (metro labels). Which of them are *offered* is decided by the data: see
# get_job_filter_options, which only lists a metro that matches at least one job in the public results population.
LOCATION_OPTIONS = (
    "Toronto (GTA)", "Vancouver", "Montreal", "Ottawa", "Waterloo", "Calgary", "Edmonton",
    "San Francisco, CA", "New York, NY", "Seattle, WA",
)


def location_filter_clause(loc_item: str) -> Tuple[str, List[str]]:
    """SQL + params matching one location filter value against `l` (primary location) and `jp.locations`.

    The single definition of what a location filter means, shared by the job list and by the filter options so an
    option can never promise results the list would not return.
    """
    metro_pattern = resolve_metro_regex(loc_item)
    us_pattern = resolve_us_metro_regex(loc_item)
    if metro_pattern:
        return (
            "((l.country = 'Canada' AND l.location ~* %s) OR EXISTS (SELECT 1 FROM jsonb_to_recordset(jp.locations) AS jl(location text, country text) WHERE jl.country = 'Canada' AND jl.location ~* %s))",
            [metro_pattern, metro_pattern],
        )
    if us_pattern:
        return (
            "((l.country = 'United States' AND l.location ~* %s) OR EXISTS (SELECT 1 FROM jsonb_to_recordset(jp.locations) AS jl(location text, country text) WHERE jl.country = 'United States' AND jl.location ~* %s))",
            [us_pattern, us_pattern],
        )
    escaped_loc = f"%{escape_like_wildcard(loc_item)}%"
    return (
        "(l.location ILIKE %s ESCAPE '\\' OR EXISTS (SELECT 1 FROM jsonb_to_recordset(jp.locations) AS jl(location text, country text) WHERE jl.location ILIKE %s ESCAPE '\\'))",
        [escaped_loc, escaped_loc],
    )


MAX_OFFSET = 100_000  # far beyond any real page; keeps absurd values from overflowing PostgreSQL integers


def reject_nul(*values: Any) -> None:
    """PostgreSQL text cannot contain NUL; reject such input up front with a client error, not a 500."""
    for value in values:
        items = value if isinstance(value, (list, tuple)) else [value]
        for item in items:
            if isinstance(item, str) and "\x00" in item:
                raise HTTPException(status_code=400, detail="Invalid characters in request parameters.")


def escape_like_wildcard(text: str) -> str:
    """
    Escapes special SQL LIKE wildcard characters (% and _) using backslash as the escape character.
    Also escapes literal backslashes so user-entered backslashes are treated literally.
    """
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def canonicalize_countries(country: Optional[Union[str, List[str]]]) -> List[str]:
    """Validated, de-duplicated canonical country names ("Canada", "United States") from a filter value."""
    cleaned: List[str] = []
    for c in parse_multi_values(country):
        c_norm = c.strip().replace("_", " ").lower()
        if c_norm in ("united states", "us", "usa"):
            canonical = "United States"
        elif c_norm in ("canada", "ca"):
            canonical = "Canada"
        else:
            raise HTTPException(status_code=400, detail=f"Invalid country '{c}'. Must be one of: Canada, United States.")
        if canonical not in cleaned:
            cleaned.append(canonical)
    return cleaned


def parse_multi_values(val: Optional[Union[str, List[str]]]) -> List[str]:
    """
    Parses single strings, comma-separated strings, or lists of strings into a distinct list of non-empty items.
    """
    if not val:
        return []
    items = [val] if isinstance(val, str) else val
    res: List[str] = []
    for item in items:
        if isinstance(item, str):
            for part in item.split(","):
                cleaned = part.strip()
                if cleaned and cleaned not in res:
                    res.append(cleaned)
    return res


def parse_locations(val: Optional[Union[str, List[str]]]) -> List[str]:
    """
    Parses location parameters preserving commas within location names.
    Supports repeated location parameters (e.g. ?location=San Francisco, CA&location=New York, NY)
    or lists of strings.
    """
    if not val:
        return []
    items = [val] if isinstance(val, str) else val
    res: List[str] = []
    for item in items:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned and cleaned not in res:
                res.append(cleaned)
    return res
