"""
FastAPI application for RoleRadar Career Intelligence platform.
Provides analytics and metrics endpoints backed by PostgreSQL, along with
the Job Explorer API for active SWE postings.
"""

from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import sys
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import psycopg2

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from api import database
from api.routes import companies, jobs, stats

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Schema changes are applied only by the dedicated "Migrate Database" workflow (db/migrate.py), never here: a
    # migration racing a cold start on every serverless instance, with its failure swallowed into a log line, is how a
    # deploy ends up serving a half-migrated schema while /api/health still says "healthy". Startup does no I/O.
    yield
    database.close_pool()


app = FastAPI(
    title="RoleRadar Career Intelligence API",
    description="REST API for tech market intelligence and job posting analytics.",
    version="0.3.0",
    lifespan=lifespan,
)

origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "https://roleradar-jobs.vercel.app",
]

frontend_origin_env = os.getenv("FRONTEND_ORIGIN")
if frontend_origin_env:
    for origin in frontend_origin_env.split(","):
        cleaned = origin.strip().rstrip("/")
        if cleaned and cleaned not in origins:
            origins.append(cleaned)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)



SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}


@app.middleware("http")
async def add_security_headers(request, call_next):
    """JSON API only: nothing here is meant to be framed, sniffed or rendered, so say so on every response."""
    response = await call_next(request)
    interactive_docs = request.url.path.startswith(("/docs", "/redoc"))  # Swagger UI needs its own scripts/styles
    for name, value in SECURITY_HEADERS.items():
        if interactive_docs and name == "Content-Security-Policy":
            continue
        response.headers.setdefault(name, value)
    return response


# The newest migration this code depends on (search_words, sync-freshness indexes). /api/health reports 503 until the
# database has it, so a deploy that outruns the migrate workflow is visible to monitoring instead of serving 500s.
# tests/test_health_and_freshness.py fails if this falls behind the newest file in db/migrations/.
REQUIRED_SCHEMA_VERSION = "020_ignore_age_requirements.sql"
# Columns the public queries read; a cheap LIMIT 0 select proves they exist without touching any rows.
_HEALTH_COLUMNS_SQL = "SELECT search_words, search_document, experience_level, last_seen_at FROM job_postings LIMIT 0"


@app.get("/api/health")
def health_check():
    """Liveness + readiness for monitors and load balancers.

    200 only when the database answers AND its schema is the one this code was written for; otherwise 503, so an
    uptime check, a deploy gate or a load balancer treats the instance as not ready. The body says which check failed;
    driver error text is logged, never returned.
    """
    body = {
        "status": "healthy",
        "version": "0.3.0",
        "commit": os.getenv("RENDER_GIT_COMMIT") or os.getenv("VERCEL_GIT_COMMIT_SHA"),
        "database": "connected",
        "schema": "ok",
        "required_schema_version": REQUIRED_SCHEMA_VERSION,
    }
    try:
        with database.get_db_cursor() as cur:
            cur.execute("SELECT 1;")
            try:
                cur.execute("SELECT 1 FROM schema_migrations WHERE version = %s;", (REQUIRED_SCHEMA_VERSION,))
                applied = cur.fetchone() is not None
                cur.execute(_HEALTH_COLUMNS_SQL)
            except psycopg2.Error as err:
                if isinstance(err, (psycopg2.OperationalError, psycopg2.InterfaceError)):
                    raise
                logger.error("Health schema check failed: %s", err)
                applied = False
            if not applied:
                body.update(status="unhealthy", schema="outdated")
    except Exception as err:
        logger.error("Health database check failed: %s", err)
        body.update(status="unhealthy", database="unavailable", schema="unknown")
    status_code = 200 if body["status"] == "healthy" else 503
    return JSONResponse(body, status_code=status_code, headers={"Cache-Control": "no-store"})


for routes in (stats, jobs, companies):
    app.include_router(routes.router)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("api.main:app", host="0.0.0.0", port=port, reload=False)
