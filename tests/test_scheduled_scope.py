"""--scope for the scheduled batch: which employers a run syncs and which it alerts on."""
from datetime import datetime, timedelta, timezone

import pytest

from ingestion import scheduled
from ingestion.scheduled import parse_args, scheduled_targets, scoped_targets

WORKDAY = [{"ats": "workday", "identifier": f"tenant{i:02d}", "name": f"Workday{i:02d}"} for i in range(12)]
OTHERS = [
    {"ats": "greenhouse", "identifier": "gh", "name": "Greenhouse Co"},
    {"ats": "shopify", "identifier": "shopify", "name": "Shopify"},
]
TARGETS = WORKDAY + OTHERS


def run_batch(monkeypatch, tmp_path, argv, run_number=1, statuses=None, successes=None, known=""):
    """Runs scheduled.main() with fakes; returns (exit code, synced employer names, breach keys)."""
    now = datetime.now(timezone.utc)
    synced = []

    def fake_sync(target):
        synced.append(target["name"])
        return {"company": target["name"], "status": (statuses or {}).get(target["ats"], "success")}

    monkeypatch.setattr(scheduled, "load_target_companies", lambda: TARGETS)
    monkeypatch.setattr(scheduled, "sync_company", fake_sync)
    monkeypatch.setattr(scheduled, "last_successes",
                        lambda: successes if successes is not None else {(t["ats"], t["identifier"]): now for t in TARGETS})
    output = tmp_path / "job-output"
    output.write_text("")  # main() appends, as GitHub's step output file does; keep runs within one test apart
    monkeypatch.setenv("GITHUB_RUN_NUMBER", str(run_number))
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


@pytest.mark.parametrize("run_number", [1, 2, 3, 4, 7, 100])
def test_workday_rotation_is_the_same_four_tenants_with_or_without_other_providers(run_number):
    rotated_all = [t for t in scheduled_targets(scoped_targets(TARGETS, "all"), run_number) if t["ats"] == "workday"]
    rotated_workday = scheduled_targets(scoped_targets(TARGETS, "workday"), run_number)
    assert len(rotated_workday) == 4
    assert rotated_workday == rotated_all


def test_three_consecutive_workday_runs_cover_every_tenant_once():
    due = [t["identifier"] for run in (1, 2, 3) for t in scheduled_targets(scoped_targets(TARGETS, "workday"), run)]
    assert sorted(due) == sorted(t["identifier"] for t in WORKDAY)


def test_non_workday_scope_runs_every_other_employer_on_every_run():
    for run in (1, 2, 3):
        assert scheduled_targets(scoped_targets(TARGETS, "non-workday"), run) == OTHERS


@pytest.mark.parametrize(("argv", "expected"), [
    ([], {"Workday00", "Workday03", "Workday06", "Workday09", "Greenhouse Co", "Shopify"}),
    (["--scope", "all"], {"Workday00", "Workday03", "Workday06", "Workday09", "Greenhouse Co", "Shopify"}),
    (["--scope", "workday"], {"Workday00", "Workday03", "Workday06", "Workday09"}),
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


def test_non_workday_run_ignores_failing_and_stale_workday(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    successes = {(t["ats"], t["identifier"]): now for t in OTHERS}
    code, synced, breaches = run_batch(monkeypatch, tmp_path, ["--scope", "non-workday"],
                                       statuses={"workday": "failed"}, successes=successes)
    assert code == 0 and breaches == "breaches=[]"
    assert not any(name.startswith("Workday") for name in synced)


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
