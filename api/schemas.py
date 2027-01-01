"""Response models for the public API."""

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field

from api.visibility import SOURCE_FRESHNESS_SLO_HOURS


class OverviewStats(BaseModel):
    total_postings: int
    total_companies: int
    total_locations: int
    total_skills: int
    recently_posted_postings: Optional[int] = None
    last_refreshed_at: Optional[datetime] = None


class CountryStats(BaseModel):
    country: str
    postings: int
    share_pct: float


class SkillStats(BaseModel):
    rank: int
    skill: str
    mentions: int
    frequency_pct: float


class BreakdownItem(BaseModel):
    category: str
    count: int
    share_pct: float


class JobSummary(BaseModel):
    job_id: str
    title: str
    company: str
    company_logo_url: Optional[str] = None
    company_logo_status: Optional[str] = None
    location: str
    country: str
    workplace_type: str
    role_type: str = "unknown"
    experience_level: Optional[str] = None
    source_name: str
    source_url: Optional[str] = None
    company_apply_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    simplify_url: Optional[str] = None
    term_season: Optional[str] = None
    term_year: Optional[int] = None
    academic_term: Optional[str] = None
    posted_at: Optional[datetime] = None
    # "date" when the employer published a calendar date only (Workday/Amazon, or an exact UTC-midnight stamp); never invent hours
    posted_at_precision: Optional[str] = None
    created_at: Optional[datetime] = None
    freshness_status: str = "recently_posted"
    recently_posted: bool = False
    skills: List[str]
    locations: List[dict] = Field(default_factory=list)
    compensation: Optional[dict] = None


class JobListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    jobs: List[JobSummary]


class JobFilterOptions(BaseModel):
    countries: List[str]
    companies: List[str]
    skills: List[str]
    workplace_types: List[str]
    role_types: List[str]
    locations: List[str] = Field(default_factory=list)
    experience_levels: List[str] = Field(default_factory=list)



class CompanyInfo(BaseModel):
    id: Optional[int] = None
    name: str
    logo_url: Optional[str] = None
    logo_source_url: Optional[str] = None
    logo_status: str = "unresolved"
    website_url: Optional[str] = None
    active_jobs_count: int = 0


class JobDetail(BaseModel):
    job_id: str
    title: str
    company: str
    company_logo_url: Optional[str] = None
    company_logo_status: Optional[str] = None
    company_website_url: Optional[str] = None
    location: str
    country: str
    workplace_type: str
    role_type: str = "unknown"
    experience_level: Optional[str] = None
    source_name: str
    source_url: Optional[str] = None
    company_apply_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    simplify_url: Optional[str] = None
    term_season: Optional[str] = None
    term_year: Optional[int] = None
    academic_term: Optional[str] = None
    posted_at: Optional[datetime] = None
    # "date" when the employer published a calendar date only (Workday/Amazon, or an exact UTC-midnight stamp); never invent hours
    posted_at_precision: Optional[str] = None
    created_at: Optional[datetime] = None
    freshness_status: str = "recently_posted"
    recently_posted: bool = False
    description: Optional[str] = None
    skills: List[str]
    locations: List[dict] = Field(default_factory=list)
    compensation: Optional[dict] = None


class SourceStatus(BaseModel):
    source_name: str
    status: str  # "healthy" | "degraded" | "stale"
    companies_tracked: int
    companies_ok: int
    companies_degraded: int
    companies_stale: int = 0
    active_jobs: int
    last_success_at: Optional[datetime] = None
    oldest_success_at: Optional[datetime] = None
    last_attempt_at: Optional[datetime] = None
    freshness_slo_hours: int = SOURCE_FRESHNESS_SLO_HOURS
