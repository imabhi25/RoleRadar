"""--scope for the scheduled batch: which employers a run syncs and which it alerts on."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from api.database import get_db_connection
from ingestion import scheduled
from ingestion.scheduled import parse_args, scheduled_targets, scoped_targets

WORKDAY = [{"ats": "workday", "identifier": f"tenant{i:02d}", "name": f"Workday{i:02d}"} for i in range(12)]
OTHERS = [
    {"ats": "greenhouse", "identifier": "gh", "name": "Greenhouse Co"},
    {"ats": "shopify", "identifier": "shopify", "name": "Shopify"},
]
TARGETS = WORKDAY + OTHERS


def run_batch(monkeypatch, tmp_path, argv, attempts=None, statuses=None, successes=None, known=""):
    """Runs scheduled.main() with fakes; returns (exit code, synced employer names, breach keys)."""
    now = datetime.now(timezone.utc)
    synced = []

    def fake_sync(target):
        synced.append(target["name"])
        return {"company": target["name"], "status": (statuses or {}).get(target["ats"], "success")}

    monkeypatch.setattr(scheduled, "load_target_companies", lambda: TARGETS)
    monkeypatch.setattr(scheduled, "sync_company", fake_sync)
    monkeypatch.setattr(scheduled, "last_attempts", lambda: attempts or {})
    monkeypatch.setattr(scheduled, "last_successes",
                        lambda: successes if successes is not None else {(t["ats"], t["identifier"]): now for t in TARGETS})
    output = tmp_path / "job-output"
    output.write_text("")  # main() appends, as GitHub's step output file does; keep runs within one test apart
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("KNOWN_DEGRADED_PROVIDERS", known)
    code = scheduled.main(argv)
    return code, synced, output.read_text().strip()


def test_scope_defaults_to_all_and_rejects_unknown_values(capsys):
    assert parse_args([]).scope == "all"
    for scope in ("all", "workday", "non-workday"):
        assert parse_args(["--scope", scope]).scope == scope
    with pytest.raises(SystemExit):
        parse_args(["--scope", "greenhouse"])
    assert "invalid choice" in capsys.readouterr().err
    with pytest.raises(ValueError):
        scoped_targets(TARGETS, "greenhouse")


def test_scoped_targets_partition_the_registry():
    assert scoped_targets(TARGETS, "all") == TARGETS
    assert scoped_targets(TARGETS, "workday") == WORKDAY
    assert scoped_targets(TARGETS, "non-workday") == OTHERS


NOW = datetime(2026, 12, 21, tzinfo=timezone.utc)


def names(targets):
    return [t["name"] for t in targets]


def test_the_longest_waiting_third_of_workday_is_due_in_every_scope_that_includes_it():
    attempts = {("workday", t["identifier"]): NOW - timedelta(hours=i) for i, t in enumerate(WORKDAY)}
    del attempts[("workday", "tenant02")]  # never attempted: goes first
    expected = ["Workday02", "Workday09", "Workday10", "Workday11"]
    assert names(scheduled_targets(WORKDAY, attempts)) == expected
    assert names(scheduled_targets(TARGETS, attempts)) == expected + names(OTHERS)
    assert scheduled_targets(OTHERS, attempts) == OTHERS


def test_three_consecutive_workday_runs_cover_every_tenant_once():
    attempts, due = {}, []
    for run in range(3):
        batch = scheduled_targets(WORKDAY, attempts)
        attempts.update({("workday", t["identifier"]): NOW + timedelta(hours=run) for t in batch})
        due += names(batch)
    assert sorted(due) == names(WORKDAY)


def test_a_time_slot_that_always_fails_does_not_starve_the_same_employers():
    # Three runs a day, and the runner is asleep for every morning one: it records nothing.
    attempts, synced = {}, []
    for run in range(9):
        batch = scheduled_targets(WORKDAY, attempts)
        if run % 3 != 1:
            attempts.update({("workday", t["identifier"]): NOW + timedelta(hours=8 * run) for t in batch})
            synced += names(batch)
    assert {name: synced.count(name) for name in synced} == dict.fromkeys(names(WORKDAY), 2)


def test_last_attempts_counts_failures_and_puts_cooldowns_last():
    try:
        conn = get_db_connection()
    except Exception:
        pytest.skip("PostgreSQL unavailable")
    prefix = "attempts-" + uuid4().hex[:10]
    failed, cooling = prefix + "-failed", prefix + "-cooling"
    retry_at = NOW + timedelta(hours=12)
    try:
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO sync_runs (source_name, company_identifier, status, started_at)
                               VALUES ('workday', %s, %s, %s)""",
                            [(failed, "success", NOW - timedelta(days=2)), (failed, "failed", NOW), (cooling, "failed", NOW)])
            cur.execute("INSERT INTO ingestion_cooldowns VALUES ('workday', %s, %s)", (cooling, retry_at))
        conn.commit()
        attempts = scheduled.last_attempts()
        assert attempts[("workday", failed)] == NOW and attempts[("workday", cooling)] == retry_at
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            for table in ("ingestion_cooldowns", "sync_runs"):
                cur.execute(f"DELETE FROM {table} WHERE company_identifier LIKE %s", (prefix + "%",))
        conn.commit()
        conn.close()


@pytest.mark.parametrize(("argv", "expected"), [
    ([], {"Workday00", "Workday01", "Workday02", "Workday03", "Greenhouse Co", "Shopify"}),
    (["--scope", "all"], {"Workday00", "Workday01", "Workday02", "Workday03", "Greenhouse Co", "Shopify"}),
    (["--scope", "workday"], {"Workday00", "Workday01", "Workday02", "Workday03"}),
    (["--scope", "non-workday"], {"Greenhouse Co", "Shopify"}),
])
def test_main_syncs_only_the_scoped_employers(monkeypatch, tmp_path, argv, expected):
    code, synced, breaches = run_batch(monkeypatch, tmp_path, argv)
    assert code == 0 and breaches == "breaches=[]"
    assert set(synced) == expected and len(synced) == len(expected)


def test_workday_run_ignores_stale_non_workday_providers(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    successes = {(t["ats"], t["identifier"]): now for t in WORKDAY}  # Shopify and Greenhouse never succeeded
    code, synced, breaches = run_batch(monkeypatch, tmp_path, ["--scope", "workday"], successes=successes)
    assert code == 0 and breaches == "breaches=[]"
    assert all(name.startswith("Workday") for name in synced)
    # The same staleness still breaches when the run is responsible for those providers.
    code, _, breaches = run_batch(monkeypatch, tmp_path, ["--scope", "non-workday"], successes=successes)
    assert code == 1 and "provider-stale/shopify" in breaches and "provider-stale/greenhouse" in breaches


def workday_successes(stale_count, age):
    now = datetime.now(timezone.utc)
    successes = {(t["ats"], t["identifier"]): now for t in TARGETS}
    successes.update({(t["ats"], t["identifier"]): now - age for t in WORKDAY[:stale_count]})
    return successes


def test_non_workday_run_never_syncs_workday_and_tolerates_short_runner_gaps(monkeypatch, tmp_path):
    code, synced, breaches = run_batch(monkeypatch, tmp_path, ["--scope", "non-workday"],
                                       statuses={"workday": "failed"},
                                       successes=workday_successes(12, timedelta(hours=71)))
    assert code == 0 and breaches == "breaches=[]"
    assert not any(name.startswith("Workday") for name in synced)


@pytest.mark.parametrize(("stale_count", "alerts"), [(0, False), (3, False), (4, True), (12, True)])
def test_non_workday_run_alerts_when_the_workday_runner_goes_silent(monkeypatch, tmp_path, stale_count, alerts):
    code, _, breaches = run_batch(monkeypatch, tmp_path, ["--scope", "non-workday"],
                                  successes=workday_successes(stale_count, timedelta(hours=73)))
    assert code == int(alerts)
    assert breaches == ('breaches=["runner-stale/workday"]' if alerts else "breaches=[]")


def test_non_workday_run_alerts_when_workday_never_succeeded(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    successes = {(t["ats"], t["identifier"]): now for t in OTHERS}
    code, _, breaches = run_batch(monkeypatch, tmp_path, ["--scope", "non-workday"], successes=successes)
    assert code == 1 and breaches == 'breaches=["runner-stale/workday"]'


def test_workday_run_still_alerts_on_workday_unless_known_degraded(monkeypatch, tmp_path):
    long_ago = datetime.now(timezone.utc) - timedelta(days=3)
    successes = {(t["ats"], t["identifier"]): long_ago for t in TARGETS}
    code, _, breaches = run_batch(monkeypatch, tmp_path, ["--scope", "workday"],
                                  statuses={"workday": "failed"}, successes=successes)
    assert code == 1
    assert "degraded-ratio/workday" in breaches and "provider-stale/workday" in breaches
    code, _, breaches = run_batch(monkeypatch, tmp_path, ["--scope", "workday"],
                                  statuses={"workday": "failed"}, successes=successes, known="workday")
    assert code == 0 and breaches == "breaches=[]"


def test_summary_names_the_scope(monkeypatch, tmp_path, capsys):
    run_batch(monkeypatch, tmp_path, ["--scope", "non-workday"])
    assert "Scope: non-workday. Employers due: 2/2." in capsys.readouterr().out
