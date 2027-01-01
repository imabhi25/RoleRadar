"""Company directory, company detail and logo endpoints."""

import logging
from typing import List

from fastapi import APIRouter, HTTPException, Response

from api import database
from api.job_filters import (
    reject_nul,
)
from api.schemas import (
    CompanyInfo,
)
from api.visibility import (
    get_target_postings_cte,
)

logger = logging.getLogger("api")
router = APIRouter()


@router.get("/api/companies", response_model=List[CompanyInfo])
def get_companies_list():
    """
    Returns list of hiring companies with their verified company branding,
    logo status, source provenance, and active jobs count.
    """
    query = f"""
    {get_target_postings_cte()}
    SELECT 
        c.id,
        c.name,
        c.logo_url,
        c.logo_source_url,
        c.logo_status,
        c.website_url,
        COUNT(jp.id) AS active_jobs_count
    FROM companies c
    JOIN target_postings jp ON c.id = jp.company_id
    GROUP BY c.id, c.name, c.logo_url, c.logo_source_url, c.logo_status, c.website_url
    ORDER BY c.name ASC;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
            return [
                {
                    "id": r[0],
                    "name": r[1],
                    "logo_url": r[2],
                    "logo_source_url": r[3],
                    "logo_status": r[4] or "unresolved",
                    "website_url": r[5],
                    "active_jobs_count": r[6] or 0,
                }
                for r in rows
            ]
    except Exception as err:
        logger.error("Error fetching companies: %s", err)
        raise HTTPException(status_code=500, detail="Database query error.")


@router.get("/api/companies/{company_name}", response_model=CompanyInfo)
def get_company_detail(company_name: str):
    """
    Returns verified company branding, logo status, and active job statistics
    for a specific company.
    """
    reject_nul(company_name)
    query = f"""
    {get_target_postings_cte()}
    SELECT 
        c.id,
        c.name,
        c.logo_url,
        c.logo_source_url,
        c.logo_status,
        c.website_url,
        COUNT(jp.id) AS active_jobs_count
    FROM companies c
    LEFT JOIN target_postings jp ON c.id = jp.company_id
    WHERE LOWER(c.name) = LOWER(%s)
    GROUP BY c.id, c.name, c.logo_url, c.logo_source_url, c.logo_status, c.website_url;
    """
    try:
        with database.get_db_cursor() as cur:
            cur.execute(query, (company_name,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"Company '{company_name}' not found.")
            return {
                "id": row[0],
                "name": row[1],
                "logo_url": row[2],
                "logo_source_url": row[3],
                "logo_status": row[4] or "unresolved",
                "website_url": row[5],
                "active_jobs_count": row[6] or 0,
            }
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Error fetching company '%s': %s", company_name, err)
        raise HTTPException(status_code=500, detail="Database query error.")


@router.get("/api/company-logos/{company_id}")
def get_company_logo(company_id: int):
    with database.get_db_cursor() as cur:
        cur.execute("SELECT logo_data, logo_content_type FROM companies WHERE id = %s AND logo_status = 'verified'", (company_id,))
        row = cur.fetchone()
    if not row or not row[0]:
        raise HTTPException(status_code=404, detail="Logo not found")
    return Response(bytes(row[0]), media_type=row[1], headers={
        "Cache-Control": "public, max-age=3600",
        "X-Content-Type-Options": "nosniff",
        # Inline styles are allowed so brand SVGs that colour their paths with style attributes render
        # correctly; scripts, network, embedding and everything else stay denied by default-src 'none'.
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    })
