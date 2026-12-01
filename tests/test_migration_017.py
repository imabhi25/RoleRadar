"""Migration 017 must be online: no table rewrite, a backfilled and trigger-maintained search_words column, and valid
indexes built CONCURRENTLY with a bounded lock_timeout. Runs against a throwaway PostgreSQL database created here, so
the shared test database (already migrated) is not touched. No skips: a missing PostgreSQL fails the run.
"""
from pathlib import Path
import re
from unittest.mock import patch
from uuid import uuid4

import psycopg2
import pytest

import db.migrate as migrate
from api.database import _connect_kwargs, get_db_connection

MIGRATION = "017_search_words_and_sync_freshness.sql"
MIGRATION_SQL = (Path(migrate.PROJECT_ROOT) / "db" / "migrations" / MIGRATION).read_text(encoding="utf-8")
ROWS = 1_234   # more than two backfill batches of 500


@pytest.fixture
def scratch_db():
    name = "roleradar_mig_" + uuid4().hex[:10]
    admin = get_db_connection()
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}"')
    conn = psycopg2.connect(**{**_connect_kwargs(), "dbname": name})
    try:
        yield conn
    finally:
        conn.close()
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.close()


def _migrate(conn, **kwargs):
    # The branding/company-name sync after the migrations is unrelated to 017 and needs seeded companies.
    with patch.object(migrate, "seed_and_audit_all_target_companies", return_value={"verified_count": 0}), \
         patch.object(migrate, "sync_canonical_company_names", return_value=0):
        migrate.run_migrations(conn, **kwargs)


def _one(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def test_017_is_written_as_an_online_migration():
    body = "\n".join(line for line in MIGRATION_SQL.splitlines() if not line.lstrip().startswith("--"))
    assert MIGRATION_SQL.startswith(migrate.NO_TRANSACTION_MARKER)
    assert "GENERATED" not in body.upper()                       # a STORED generated column rewrites the table
    assert "SET lock_timeout" in body
    assert body.count("CREATE INDEX CONCURRENTLY") == 3 and not re.search(r"CREATE INDEX (?!CONCURRENTLY)", body)
    assert "COMMIT;" in body                                     # backfill commits per batch


def test_017_adds_search_words_without_rewriting_job_postings(scratch_db):
    conn = scratch_db
    with conn.cursor() as cur:
        cur.execute((Path(migrate.PROJECT_ROOT) / "db" / "schema.sql").read_text(encoding="utf-8"))
    conn.commit()
    _migrate(conn, defer_versions={MIGRATION})
    assert _one(conn, "SELECT count(*) FROM schema_migrations WHERE version = %s", (MIGRATION,)) == (0,)

    # Rows written by the currently deployed code, before 017.
    with conn.cursor() as cur:
        cur.execute("INSERT INTO companies(name) VALUES ('Mig Co') RETURNING id")
        cid = cur.fetchone()[0]
        cur.execute("INSERT INTO locations(location, country) VALUES ('Toronto, ON', 'Canada') RETURNING id")
        lid = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO job_postings(job_id, company_id, location_id, title, description, source_name, source_job_id)
               SELECT 'mig-' || g, %s, %s, 'Engineer ' || g, '<p>Python and <b>Rust</b> #' || g || '</p>',
                      'greenhouse', 'mig-' || g
                 FROM generate_series(1, %s) g""",
            (cid, lid, ROWS),
        )
    conn.commit()
    relfilenode_before = _one(conn, "SELECT pg_relation_filenode('job_postings')")[0]

    _migrate(conn)

    assert _one(conn, "SELECT pg_relation_filenode('job_postings')")[0] == relfilenode_before   # no rewrite
    assert _one(conn, "SELECT count(*) FROM schema_migrations WHERE version = %s", (MIGRATION,)) == (1,)
    assert _one(conn, "SELECT is_nullable, is_generated FROM information_schema.columns "
                      "WHERE table_name = 'job_postings' AND column_name = 'search_words'") == ("YES", "NEVER")
    # every pre-existing row was backfilled
    assert _one(conn, "SELECT count(*) FILTER (WHERE search_words IS NULL), "
                      "count(*) FILTER (WHERE search_words @@ to_tsquery('simple', 'rust & python')) "
                      "FROM job_postings") == (0, ROWS)
    # indexes were built and are usable (a failed CONCURRENTLY build would leave indisvalid = false)
    with conn.cursor() as cur:
        cur.execute("""SELECT c.relname, i.indisvalid, i.indisready FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                        WHERE c.relname IN ('idx_job_postings_search_words', 'idx_job_postings_active_last_seen',
                                            'idx_sync_runs_last_success') ORDER BY 1""")
        assert cur.fetchall() == [("idx_job_postings_active_last_seen", True, True),
                                  ("idx_job_postings_search_words", True, True),
                                  ("idx_sync_runs_last_success", True, True)]
    # session settings were reset: nothing leaks into later use of the connection
    assert _one(conn, "SHOW lock_timeout") == ("0",)
    assert conn.autocommit is False

    # The trigger keeps the column current for writers that do not know about it (the deployed ingestion code).
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO job_postings(job_id, company_id, location_id, title, description)
                       VALUES ('mig-new', %s, %s, 'Elixir Developer', '<p>Phoenix</p>')""", (cid, lid))
        cur.execute("UPDATE job_postings SET description = '<p>Go &amp; gRPC</p>' WHERE job_id = 'mig-1'")
        cur.execute("UPDATE job_postings SET is_active = FALSE WHERE job_id = 'mig-2'")   # unrelated column
        cur.execute("""SELECT job_id, search_words @@ to_tsquery('simple', 'phoenix'),
                              search_words @@ to_tsquery('simple', 'grpc'),
                              search_words @@ to_tsquery('simple', 'rust')
                         FROM job_postings WHERE job_id IN ('mig-new', 'mig-1', 'mig-2') ORDER BY job_id""")
        assert cur.fetchall() == [("mig-1", False, True, False), ("mig-2", False, False, True),
                                  ("mig-new", True, False, False)]
    conn.rollback()

    # Re-running is a no-op, and a retry after a partial failure is safe (every step is idempotent).
    with conn.cursor() as cur:
        cur.execute("DELETE FROM schema_migrations WHERE version = %s", (MIGRATION,))
    conn.commit()
    _migrate(conn)
    assert _one(conn, "SELECT pg_relation_filenode('job_postings')")[0] == relfilenode_before
    assert _one(conn, "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                      "WHERE c.relname = 'idx_job_postings_search_words' AND i.indisvalid") == (1,)


def test_online_migrations_use_the_direct_endpoint_instead_of_the_pooler():
    # Session settings (lock_timeout) do not survive PgBouncer transaction pooling, so the runner switches Neon's
    # "-pooler" host for the direct one; anything else is left alone.
    pooled = "postgresql://user:p%40ss@ep-cool-name-123-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
    assert migrate.direct_database_url(pooled) == \
        "postgresql://user:p%40ss@ep-cool-name-123.us-east-2.aws.neon.tech/neondb?sslmode=require"
    assert migrate.direct_database_url("postgresql://user:pw@ep-cool-name-123.us-east-2.aws.neon.tech/neondb") is None
    assert migrate.direct_database_url("postgresql://localhost:5432/jobber") is None
    assert migrate.direct_database_url(None) is None
