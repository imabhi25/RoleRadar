"""PostgreSQL integration tests for the API hardening in migration 017 / fix/api-perf-health-ranking:

- /api/health returns 503 when the database is unreachable or its schema is behind the code;
- no migrations run on application startup;
- /api/sources/status never calls a source "healthy" outside the freshness SLO;
- postings whose employer source has not synced successfully for 7 days are not served;
- the default Recommended order puts Canadian internship / co-op / entry-level roles above senior and staff roles;
- skill search over descriptions uses the precomputed search_words column, with whole-word semantics;
- stats responses carry Cache-Control;
- the connection pool reuses connections, ends every transaction and drops broken connections.

Everything runs against a real PostgreSQL (the CI service or a local server). Fixture rows are written inside one
transaction that is rolled back, so the tests leave nothing behind. There are deliberately no skips: if PostgreSQL is
missing these tests fail, and CI also fails on any skipped test.
"""
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg2
import psycopg2.pool
import pytest
from fastapi.testclient import TestClient
from psycopg2.extras import Json

import api.database as database
import api.main as main
from api.job_filters import RECOMMENDED_RANK_SQL
from api.routes import stats
from api.database import get_db_connection
from api.main import app
from ingestion.normalizer import is_user_facing_location_eligible, normalize_job_locations

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- fixtures / helpers

@pytest.fixture
def conn():
    connection = get_db_connection()  # no skip on failure: a missing database must fail the run
    yield connection
    connection.rollback()
    connection.close()


@pytest.fixture
def fresh_pool():
    """A clean pool before and after, so environment changes in one test never leak into another."""
    database.close_pool()
    yield
    database.close_pool()


@contextmanager
def _api(conn):
    """TestClient whose requests read through `conn` (sees this test's uncommitted rows)."""
    @contextmanager
    def cursor():
        with conn.cursor() as cur:
            yield cur
    with patch("api.database.get_db_cursor", cursor):
        yield TestClient(app)


def _company(conn, prefix="Fresh"):
    name = f"{prefix} {uuid4().hex[:10]}"
    with conn.cursor() as cur:
        cur.execute("INSERT INTO companies(name) VALUES (%s) RETURNING id", (name,))
        return name, cur.fetchone()[0]


def _job(cur, cid, key, *, title="Software Engineer", location="Toronto, ON", role="full_time", days_old=1,
         seen_days_ago=0.0, description="<p>Build things.</p>", source_job_id=None, source_url=None):
    locs = normalize_job_locations(location)
    primary = next((l for l in locs if is_user_facing_location_eligible(l["location"], l["country"])), locs[0])
    cur.execute(
        "INSERT INTO locations(location,country) VALUES (%s,%s) ON CONFLICT (location,country) "
        "DO UPDATE SET country=EXCLUDED.country RETURNING id",
        (primary["location"], primary["country"]),
    )
    lid = cur.fetchone()[0]
    cur.execute(
        """INSERT INTO job_postings(job_id,company_id,location_id,title,source_name,source_job_id,source_url,posted_at,
               is_active,description,locations,role_type,workplace_type,last_seen_at,created_at)
           VALUES (%s,%s,%s,%s,'greenhouse',%s,%s,NOW() - make_interval(days => %s),TRUE,%s,%s,%s,'unspecified',
                   NOW() - make_interval(secs => %s), NOW() - make_interval(days => %s))""",
        (key, cid, lid, title, source_job_id or key, source_url or "https://example.com/" + key, days_old, description,
         Json(locs), role, int(seen_days_ago * 86400), days_old),
    )


def _ids(client, name, **params):
    data = client.get("/api/jobs", params={"company": name, "limit": 100, **params}).json()
    return [j["job_id"][len(name):] for j in data["jobs"]], data["total"]


# --------------------------------------------------------------------------- health + startup

def test_required_schema_version_is_the_newest_migration():
    newest = sorted(p.name for p in (PROJECT_ROOT / "db" / "migrations").glob("*.sql"))[-1]
    assert main.REQUIRED_SCHEMA_VERSION == newest


def test_health_is_200_with_a_reachable_database_and_current_schema(fresh_pool):
    # Real pool, real database: nothing patched.
    response = TestClient(app).get("/api/health")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "healthy" and body["database"] == "connected" and body["schema"] == "ok"
    assert response.headers["cache-control"] == "no-store"


def test_health_is_503_when_the_database_is_unreachable(fresh_pool, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PGHOST", "127.0.0.1")
    monkeypatch.setenv("PGPORT", "1")           # nothing listens here: connection refused
    monkeypatch.setenv("DB_CONNECT_TIMEOUT", "2")
    response = TestClient(app).get("/api/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unhealthy" and body["database"] == "unavailable"
    assert "refused" not in response.text.lower()     # driver error text is logged, never returned


def test_health_is_503_when_the_required_migration_is_missing(conn):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM schema_migrations WHERE version = %s", (main.REQUIRED_SCHEMA_VERSION,))
    with _api(conn) as client:
        response = client.get("/api/health")
    assert response.status_code == 503
    assert response.json()["database"] == "connected" and response.json()["schema"] == "outdated"


def test_health_is_503_when_a_required_column_is_missing(conn):
    with conn.cursor() as cur:
        cur.execute("ALTER TABLE job_postings DROP COLUMN search_words")   # rolled back with the fixture
    with _api(conn) as client:
        response = client.get("/api/health")
    assert response.status_code == 503 and response.json()["schema"] == "outdated"


def test_application_startup_runs_no_migrations(fresh_pool):
    with patch("db.migrate.run_migrations") as run_migrations:
        with TestClient(app) as client:          # the context manager runs the lifespan (startup + shutdown)
            client.get("/api/health")
    run_migrations.assert_not_called()


# --------------------------------------------------------------------------- /api/sources/status freshness SLO

def _sync(cur, source, ident, status, hours_ago):
    cur.execute(
        """INSERT INTO sync_runs(source_name, company_identifier, status, started_at, completed_at)
           VALUES (%s, %s, %s, NOW() - make_interval(secs => %s), NOW() - make_interval(secs => %s))""",
        (source, ident, status, int(hours_ago * 3600) + 60, int(hours_ago * 3600)),
    )


def _status(conn, source):
    with _api(conn) as client:
        response = client.get("/api/sources/status")
    assert response.status_code == 200
    return next(r for r in response.json() if r["source_name"] == source)


def test_source_with_only_old_successes_is_stale_not_healthy(conn):
    # The production failure: the cron died, so every employer's LATEST run is still an old "success".
    source = "slo" + uuid4().hex[:8]
    with conn.cursor() as cur:
        _sync(cur, source, "a", "success", hours_ago=24 * 30)
        _sync(cur, source, "b", "success", hours_ago=24 * 30 + 5)
    row = _status(conn, source)
    assert row["status"] == "stale"
    assert row["companies_ok"] == 2 and row["companies_degraded"] == 0 and row["companies_stale"] == 2
    assert row["freshness_slo_hours"] == stats.SOURCE_FRESHNESS_SLO_HOURS == 24


def test_one_employer_outside_the_slo_makes_the_whole_source_stale(conn):
    source = "slo" + uuid4().hex[:8]
    with conn.cursor() as cur:
        _sync(cur, source, "fresh", "success", hours_ago=1)
        _sync(cur, source, "late", "success", hours_ago=25)
    row = _status(conn, source)
    assert row["status"] == "stale" and row["companies_stale"] == 1
    assert row["oldest_success_at"] < row["last_success_at"]


def test_employer_that_never_succeeded_is_stale(conn):
    source = "slo" + uuid4().hex[:8]
    with conn.cursor() as cur:
        _sync(cur, source, "ok", "success", hours_ago=1)
        _sync(cur, source, "never", "failed", hours_ago=1)
    row = _status(conn, source)
    assert row["status"] == "stale" and row["oldest_success_at"] is None


def test_source_inside_the_slo_is_healthy_or_degraded_by_latest_run(conn):
    healthy, degraded = "slo" + uuid4().hex[:8], "slo" + uuid4().hex[:8]
    with conn.cursor() as cur:
        _sync(cur, healthy, "a", "success", hours_ago=2)
        _sync(cur, healthy, "b", "success", hours_ago=23)
        _sync(cur, degraded, "a", "success", hours_ago=3)        # succeeded inside the SLO...
        _sync(cur, degraded, "a", "partial_success", hours_ago=1)  # ...but the latest run only partly worked
    assert _status(conn, healthy)["status"] == "healthy"
    assert _status(conn, degraded)["status"] == "degraded"


def test_the_slo_threshold_is_configurable(conn, monkeypatch):
    source = "slo" + uuid4().hex[:8]
    with conn.cursor() as cur:
        _sync(cur, source, "a", "success", hours_ago=13)
    assert _status(conn, source)["status"] == "healthy"          # 13h < 24h default
    monkeypatch.setattr(stats, "SOURCE_FRESHNESS_SLO_HOURS", 12)
    row = _status(conn, source)
    assert row["status"] == "stale" and row["freshness_slo_hours"] == 12


# --------------------------------------------------------------------------- stale-source job exclusion

def test_jobs_from_a_source_not_synced_for_7_days_are_not_served_anywhere(conn):
    name, cid = _company(conn)
    with conn.cursor() as cur:
        _job(cur, cid, name + "live", days_old=10, seen_days_ago=0.1)
        _job(cur, cid, name + "six_days", days_old=10, seen_days_ago=6)
        # posted 2 days ago, so inside the 30-day window, but its employer has not synced successfully for 8 days
        _job(cur, cid, name + "stale_new", days_old=2, seen_days_ago=8)
        _job(cur, cid, name + "stale_old", days_old=29, seen_days_ago=31)
    with _api(conn) as client:
        visible = {"live", "six_days"}
        for freshness in ("recent", "30d", "all"):
            ids, total = _ids(client, name, freshness=freshness)
            assert set(ids) == visible and total == 2, freshness
        assert _ids(client, name, freshness="week") == ([], 0)   # stale_new is the only job posted <= 7 days ago: hidden
        assert set(_ids(client, name, q="Software")[0]) == visible
        assert client.get(f"/api/companies/{name}").json()["active_jobs_count"] == 2
        assert {c["name"]: c["active_jobs_count"] for c in client.get("/api/companies").json()}[name] == 2
        assert client.get("/api/stats/overview", params={"country": "Canada"}).status_code == 200
        # detail pages stay reachable by direct link (they show the source and dates); only listings hide them
        assert client.get(f"/api/jobs/{name}stale_new").status_code == 200


def test_overview_total_excludes_stale_source_jobs(conn):
    with _api(conn) as client:
        before = client.get("/api/stats/overview").json()["total_postings"]
    name, cid = _company(conn)
    with conn.cursor() as cur:
        _job(cur, cid, name + "live", seen_days_ago=0)
        _job(cur, cid, name + "stale", seen_days_ago=9)
    with _api(conn) as client:
        assert client.get("/api/stats/overview").json()["total_postings"] - before == 1


def test_a_hidden_stale_duplicate_does_not_suppress_the_live_copy(conn):
    name, cid = _company(conn)
    url = "https://example.com/same-posting-" + uuid4().hex[:8]
    with conn.cursor() as cur:
        _job(cur, cid, name + "live", source_url=url, seen_days_ago=0)         # lower id: the one dedup would drop...
        _job(cur, cid, name + "stale_dup", source_url=url, seen_days_ago=10)   # ...if this hidden copy still counted
    with _api(conn) as client:
        assert _ids(client, name) == (["live"], 1)


def test_an_old_higher_id_duplicate_does_not_hide_the_recent_copy(conn):
    """Regression: the dedup winner is chosen among candidates inside the requested window, not before it."""
    with _api(conn) as client:
        before = client.get("/api/stats/overview").json()["total_postings"]
    name, cid = _company(conn)
    url = "https://example.com/reposted-" + uuid4().hex[:8]
    with conn.cursor() as cur:
        _job(cur, cid, name + "yesterday", source_url=url, days_old=1, seen_days_ago=0)   # lower id
        _job(cur, cid, name + "old_dup", source_url=url, days_old=40, seen_days_ago=0)    # higher id, outside 30 days
    with _api(conn) as client:
        for freshness in (None, "recent", "30d", "week"):
            params = {"freshness": freshness} if freshness else {}
            assert _ids(client, name, **params) == (["yesterday"], 1), freshness
        assert _ids(client, name, q="Software") == (["yesterday"], 1)
        assert client.get("/api/stats/overview").json()["total_postings"] - before == 1
        assert client.get(f"/api/companies/{name}").json()["active_jobs_count"] == 1
        # the unbounded view still shows the group once, as its newest-id copy
        assert _ids(client, name, freshness="all") == (["old_dup"], 1)


# --------------------------------------------------------------------------- Recommended ranking

def test_recommended_puts_canadian_early_career_above_senior_and_staff(conn):
    name, cid = _company(conn)
    with conn.cursor() as cur:
        # (key, title, location, role, days_old)
        rows = [
            ("staff_ca_today", "Staff Software Engineer", "Toronto, ON", "full_time", 0),
            ("senior_ca_today", "Senior Backend Engineer", "Vancouver, BC", "full_time", 0),
            ("principal_us_today", "Principal Engineer", "Seattle, WA", "full_time", 0),
            ("ca_intern_20d", "Software Engineering Intern", "Toronto, ON", "internship", 20),
            ("ca_coop_5d", "Software Developer Co-op", "Waterloo, ON", "co_op", 5),
            ("ca_newgrad_9d", "Software Engineer, New Grad", "Montreal, QC", "new_grad", 9),
            ("ca_entry_3d", "Junior Software Developer", "Ottawa, ON", "entry_level", 3),
            ("us_intern_1d", "Software Engineer Intern", "New York, NY", "internship", 1),
            ("ca_mid_2d", "Software Engineer", "Calgary, AB", "full_time", 2),
            ("ca_mid_15d", "Software Engineer", "Toronto, ON", "full_time", 15),
            ("us_mid_1d", "Software Engineer", "Austin, TX", "full_time", 1),
        ]
        for key, title, loc, role, days in rows:
            _job(cur, cid, name + key, title=title, location=loc, role=role, days_old=days)
    expected = [
        "ca_entry_3d", "ca_coop_5d", "ca_newgrad_9d", "ca_intern_20d",   # 1 Canada early-career, newest first
        "us_intern_1d",                                                  # 2 early-career elsewhere
        "ca_mid_2d",                                                     # 3 Canada, not senior, <= 7 days
        "ca_mid_15d",                                                    # 4 Canada, not senior, older
        "us_mid_1d",                                                     # 6 everything else not senior
        "senior_ca_today", "staff_ca_today",                             # 7 senior in Canada (same timestamp: newer id first)
        "principal_us_today",                                            # 8 senior elsewhere
    ]
    with _api(conn) as client:
        assert _ids(client, name)[0] == expected
        assert _ids(client, name, sort="recommended")[0] == expected
        first = client.get("/api/jobs", params={"company": name, "limit": 1}).json()["jobs"][0]
        assert first["role_type"] == "entry_level" and first["country"] == "Canada"
        # an explicit sort still overrides the ranking
        assert set(_ids(client, name, sort="newest")[0][:3]) == {"staff_ca_today", "senior_ca_today", "principal_us_today"}
        # pagination walks the same order without gaps or repeats
        pages = [j for offset in (0, 4, 8)
                 for j in _ids(client, name, limit=4, offset=offset)[0]]
        assert pages == expected


def test_a_verified_internship_outranks_senior_words_in_its_title(conn):
    """Regression: "Technical Program Manager Intern" is an internship (bucket 1), not a manager role (bucket 7)."""
    name, cid = _company(conn)
    with conn.cursor() as cur:
        _job(cur, cid, name + "tpm_intern", title="Technical Program Manager Intern", role="internship", days_old=20)
        _job(cur, cid, name + "lead_coop", title="Lead Developer Co-op", location="Waterloo, ON", role="co_op", days_old=15)
        _job(cur, cid, name + "senior_mgr", title="Senior Engineering Manager", role="full_time", days_old=0)
        _job(cur, cid, name + "ca_mid", title="Software Engineer", role="full_time", days_old=1)
        _job(cur, cid, name + "newgrad_lead", title="Tech Lead, New Grad", role="new_grad", days_old=0)
        cur.execute(f"SELECT jp.job_id, {RECOMMENDED_RANK_SQL} FROM job_postings jp "
                    "JOIN locations l ON l.id = jp.location_id WHERE jp.company_id = %s", (cid,))
        buckets = {job_id[len(name):]: bucket for job_id, bucket in cur.fetchall()}
    assert buckets == {"tpm_intern": 1, "lead_coop": 1, "ca_mid": 3, "senior_mgr": 7,
                       # new_grad is not a verified internship: a seniority word still sends it to the senior bucket
                       "newgrad_lead": 7}
    with _api(conn) as client:
        assert _ids(client, name)[0] == ["lead_coop", "tpm_intern", "ca_mid", "newgrad_lead", "senior_mgr"]


# --------------------------------------------------------------------------- search over descriptions

def test_skill_search_matches_description_words_via_search_words(conn):
    name, cid = _company(conn)
    with conn.cursor() as cur:
        _job(cur, cid, name + "plain", title="Backend Developer", description="<p>We use <b>Python</b> daily.</p>")
        _job(cur, cid, name + "host", title="Backend Developer", description="<p>Docs at python.org and python/django</p>")
        _job(cur, cid, name + "hyphen", title="Backend Developer", description="<li>Python-based services</li>")
        _job(cur, cid, name + "pythonic", title="Backend Developer", description="<p>Pythonic code, python3 only</p>")
        _job(cur, cid, name + "in_tag", title="Backend Developer", description='<span class="python">Go</span>')
        _job(cur, cid, name + "cpp", title="Backend Developer", description="<p>Modern C++ and C</p>")
        _job(cur, cid, name + "c_only", title="Backend Developer", description="<p>Plain C and C#</p>")
    with _api(conn) as client:
        assert set(_ids(client, name, q="python")[0]) == {"plain", "host", "hyphen"}
        assert set(_ids(client, name, q="Python")[0]) == {"plain", "host", "hyphen"}
        # symbol aliases: the tsvector is a pre-filter, the whole-word regex decides
        assert set(_ids(client, name, q="c++")[0]) == {"cpp"}
        # synonym search over descriptions ("k8s" also finds "kubernetes")
    with conn.cursor() as cur:
        _job(cur, cid, name + "k8s", title="Platform Developer", description="<p>We run Kubernetes clusters</p>")
    with _api(conn) as client:
        assert set(_ids(client, name, q="k8s")[0]) == {"k8s"}


def test_phrase_and_symbol_rechecks_ignore_markup_and_distant_words(conn):
    """Regressions: "back & end" must be a phrase, and C++/C# must not match inside HTML attributes."""
    name, cid = _company(conn)
    with conn.cursor() as cur:
        _job(cur, cid, name + "back_office", title="Analyst", description="<p>Back office support through year end.</p>")
        _job(cur, cid, name + "back_end", title="Developer", description="<p>Own our back-end services.</p>")
        _job(cur, cid, name + "backend", title="Developer", description="<p>Backend APIs in Go.</p>")
        _job(cur, cid, name + "attr_cpp", title="Developer", description='<span title="C++">C</span> and Go')
        _job(cur, cid, name + "attr_csharp", title="Developer", description='<a data-lang="C#">docs</a> in C')
        _job(cur, cid, name + "real_cpp", title="Developer", description="<p>Write <b>C++</b> daily</p>")
        _job(cur, cid, name + "real_csharp", title="Developer", description="<p>.NET and C# services</p>")
    with _api(conn) as client:
        assert set(_ids(client, name, q="backend")[0]) == {"back_end", "backend"}
        assert set(_ids(client, name, q="c++")[0]) == {"real_cpp"}
        assert set(_ids(client, name, q="c#")[0]) == {"real_csharp"}


def test_search_words_is_maintained_by_the_database(conn):
    name, cid = _company(conn)
    with conn.cursor() as cur:
        _job(cur, cid, name + "x", title="Engineer", description="<p>Rust</p>")
        cur.execute("UPDATE job_postings SET description = '<p>Elixir &amp; Erlang</p>' WHERE job_id = %s", (name + "x",))
        cur.execute("SELECT search_words @@ to_tsquery('simple', 'elixir'), search_words @@ to_tsquery('simple', 'rust') "
                    "FROM job_postings WHERE job_id = %s", (name + "x",))
        assert cur.fetchone() == (True, False)


# --------------------------------------------------------------------------- caching headers

@pytest.mark.parametrize("path", [
    "/api/stats/overview", "/api/stats/countries", "/api/stats/skills",
    "/api/stats/roles", "/api/stats/workplace", "/api/stats/companies",
])
def test_stats_endpoints_are_cacheable(conn, path):
    with _api(conn) as client:
        response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == stats.STATS_CACHE_CONTROL
    assert "s-maxage=" in stats.STATS_CACHE_CONTROL and "stale-while-revalidate=" in stats.STATS_CACHE_CONTROL


def test_failed_stats_responses_are_not_cached():
    @contextmanager
    def broken():
        raise psycopg2.OperationalError("down")
        yield  # pragma: no cover
    with patch("api.database.get_db_cursor", broken):
        response = TestClient(app).get("/api/stats/skills")
    assert response.status_code == 500
    assert stats.STATS_CACHE_CONTROL != response.headers.get("cache-control")


def test_job_list_is_not_given_a_shared_cache_policy(conn):
    with _api(conn) as client:
        response = client.get("/api/jobs", params={"limit": 1})
    assert "s-maxage" not in response.headers.get("cache-control", "")


# --------------------------------------------------------------------------- connection pool

def _backend_pid():
    with database.get_db_cursor() as cur:
        cur.execute("SELECT pg_backend_pid(), current_setting('statement_timeout')")
        return cur.fetchone()


def test_pool_reuses_one_connection_and_ends_every_transaction(fresh_pool):
    pid, timeout = _backend_pid()
    assert _backend_pid()[0] == pid                    # same server session: no reconnect per request
    assert timeout == "10s"                            # SET LOCAL statement_timeout applied inside the transaction
    observer = get_db_connection()
    try:
        with observer.cursor() as cur:
            cur.execute("SELECT state, current_setting('statement_timeout') FROM pg_stat_activity WHERE pid = %s", (pid,))
            state, _ = cur.fetchone()
        assert state == "idle"                         # not "idle in transaction": safe for PgBouncer transaction mode
    finally:
        observer.close()
    with database.get_db_cursor() as cur:
        cur.execute("SHOW statement_timeout")
        assert cur.fetchone()[0] == "10s"
    with database._pool.connection() as raw:           # outside get_db_cursor the LOCAL setting is gone
        with raw.cursor() as cur:
            cur.execute("SHOW statement_timeout")
            assert cur.fetchone()[0] == "0"


def _kill(pid):
    killer = get_db_connection()
    try:
        killer.autocommit = True
        with killer.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
    finally:
        killer.close()


def test_pool_discards_a_connection_the_server_killed(fresh_pool, monkeypatch):
    monkeypatch.setenv("DB_POOL_MAX_IDLE_SECONDS", "3600")   # still "fresh": the dead socket is only found by using it
    pid, _ = _backend_pid()
    _kill(pid)
    with pytest.raises(psycopg2.OperationalError):     # the request that hits the dead socket fails...
        _backend_pid()
    new_pid, _ = _backend_pid()                        # ...and is not returned to the pool: the next one reconnects
    assert new_pid != pid


class _UnprobeableConnection:
    """Stands in for an idle connection whose socket would hang: any use of it fails the test."""
    closed = 0

    def __init__(self):
        self.close_calls = 0

    def cursor(self, *args, **kwargs):
        raise AssertionError("an idle connection was probed while holding a pool slot")

    def rollback(self):
        raise AssertionError("an idle connection was used while holding a pool slot")

    def close(self):
        self.close_calls += 1


def test_pool_replaces_a_long_idle_connection_without_probing_it(fresh_pool, monkeypatch):
    monkeypatch.setenv("DB_POOL_MAX_IDLE_SECONDS", "60")
    _backend_pid()                                      # create the current pool generation
    gen = database._pool._gen
    stale = _UnprobeableConnection()
    with database._pool._lock:
        gen.idle.append((stale, database.time.monotonic() - 3600))   # returned an hour ago
    pid, timeout = _backend_pid()                       # served from a new connection, no error, no probe
    assert stale.close_calls == 1
    assert timeout == "10s"
    assert all(conn is not stale for conn, _ in gen.idle)


def test_pool_new_connections_are_bounded_by_connect_timeout(fresh_pool):
    assert database._connect_kwargs()["connect_timeout"] == 5


def test_a_connection_checked_out_before_reconfiguration_never_joins_the_new_pool(fresh_pool, monkeypatch):
    with database._pool.connection() as old_conn:
        old_gen = database._pool._gen
        monkeypatch.setenv("DB_POOL_MAX", "2")          # settings change while the connection is checked out
        with database._pool.connection() as new_conn:   # this checkout starts the new generation
            new_gen = database._pool._gen
            assert new_gen is not old_gen and old_gen.retired
            assert new_conn is not old_conn
    assert old_conn.closed                              # returned to its retired generation: closed, not pooled
    assert all(conn is not old_conn for conn, _ in new_gen.idle)
    assert [conn for conn, _ in new_gen.idle] == [new_conn] and not new_conn.closed
    # each checkout released the slot of the semaphore it was taken from
    assert old_gen.slots.acquire(blocking=False) and new_gen.slots.acquire(blocking=False)


def test_a_connection_checked_out_across_close_pool_is_closed_on_return(fresh_pool):
    with database._pool.connection() as conn:
        database.close_pool()                           # shutdown while a request is still running
    assert conn.closed
    pid, _ = _backend_pid()                             # the pool still works afterwards, with a new generation
    assert pid


def test_pool_rolls_back_writes_left_by_a_request(fresh_pool):
    marker = "pool-" + uuid4().hex
    with database.get_db_cursor() as cur:
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS pool_probe(v text)")   # temp table lives for the session
        cur.execute("INSERT INTO pool_probe VALUES (%s)", (marker,))
    with database.get_db_cursor() as cur:
        cur.execute("SELECT to_regclass('pg_temp.pool_probe')")
        assert cur.fetchone()[0] is None               # the whole transaction, CREATE included, was rolled back


def test_pool_size_bounds_concurrent_checkouts(fresh_pool, monkeypatch):
    monkeypatch.setenv("DB_POOL_MAX", "1")
    monkeypatch.setenv("DB_POOL_ACQUIRE_TIMEOUT", "1")
    with database.get_db_cursor():
        with pytest.raises(psycopg2.pool.PoolError):
            with database.get_db_cursor():
                pass
