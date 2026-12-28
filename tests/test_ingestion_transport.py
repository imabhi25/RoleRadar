from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ingestion import scheduled
from ingestion.clients.shopify import ShopifyClient, parse_partner_feed
from ingestion.http_client import HardenedHttpClient, HostBudget, IngestionFetchError, RateLimited, retry_after_seconds
from ingestion.scheduled import assess, scheduled_targets


def response(status, content_type, wait=None):
    headers = {"Content-Type": content_type}
    if wait:
        headers["Retry-After"] = wait
    return SimpleNamespace(status_code=status, headers=headers, text="", json=lambda: {"total": 0})


def test_retry_after_and_host_budget_replay(monkeypatch):
    elapsed = [0.0]
    clock = lambda: elapsed[0]

    def sleep(seconds):
        elapsed[0] += seconds

    session = Mock(headers={})
    calls = []
    replies = iter([response(429, "application/json", "7"), response(503, "text/plain"),
                    response(200, "application/json"), response(200, "application/json"),
                    response(200, "application/json")])

    def request(method, url, **kwargs):
        calls.append(clock())
        return next(replies)

    session.request.side_effect = request
    monkeypatch.setattr("ingestion.http_client.random.uniform", lambda low, high: 0.5)
    client = HardenedHttpClient(session=session, budget=HostBudget(1, clock, sleep))
    url = "https://rbc.wd3.myworkdayjobs.com/jobs"
    assert client.post_json(url, {}) == {"total": 0}
    client.post_json("https://other.test/jobs", {})
    client.get(url)
    assert calls == [0, 7, 9.5, 9.5, 10.5]


def test_retry_after_http_date_and_html_first_request():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    assert retry_after_seconds(format_datetime(now + timedelta(seconds=75), usegmt=True), now) == 75
    assert retry_after_seconds("invalid", now) == 0
    session = Mock(headers={})
    session.request.return_value = response(429, "text/html", "86400")
    with pytest.raises(RateLimited) as caught:
        HardenedHttpClient(session=session, budget=HostBudget()).post_json("https://test.invalid/list", {})
    assert session.request.call_count == 1
    assert caught.value.until >= now + timedelta(days=1)


BOARD_ID = "4931fbca-d2b7-47a8-b87a-287c344153f6"
OTHER_ID = "4931fbca-d2b7-47a8-b87a-287c344153f7"


def board_role(key):
    return {"id": key, "href": "/careers/software-engineer_" + key, "title": "Software Engineer",
            "location": "Toronto", "locations": ["Canada"], "description": "Board summary"}


def feed_for(key):
    return f"""<source><job><partnerJobId>{key}</partnerJobId><description><![CDATA[<p>Build APIs</p>]]></description>
        <listDate>11/30/2026</listDate><alternateLocations><alternateLocation>Elsewhere</alternateLocation>
        </alternateLocations></job></source>"""


def test_shopify_board_ahead_of_feed_publishes_both_roles(caplog):
    result = parse_partner_feed("Shopify", [board_role(BOARD_ID), board_role(OTHER_ID)], feed_for(BOARD_ID))
    enriched, pending = result.jobs
    assert result.fetch_complete and result.parse_error_count == 0 and result.total_raw_records == 2
    assert enriched.posted_at == datetime(2026, 11, 30, tzinfo=timezone.utc)
    assert enriched.raw_description == "<p>Build APIs</p>"
    assert enriched.raw_locations == [{"location": "Toronto"}, {"location": "Canada"}]
    assert pending.source_job_id == OTHER_ID and pending.raw_description == "Board summary"
    assert pending.posted_at is None and OTHER_ID in caplog.text


@pytest.mark.parametrize("board", [[], [board_role(BOARD_ID)]])
def test_shopify_xml_only_role_does_not_block_closures_or_get_published(board):
    result = parse_partner_feed("Shopify", board, feed_for(OTHER_ID))
    assert result.fetch_complete and result.parse_error_count == 0
    assert [j.source_job_id for j in result] == [r["id"] for r in board]
    assert result.total_raw_records == len(board)


@pytest.mark.parametrize("feed", [SimpleNamespace(text="<broken"), IngestionFetchError("feed offline")])
def test_shopify_feed_outage_preserves_valid_board(monkeypatch, feed):
    http = Mock()
    http.get.side_effect = [SimpleNamespace(text="board"), feed]
    monkeypatch.setattr("ingestion.clients.shopify.shopify_loader", lambda *_: {"roles": [board_role(BOARD_ID)]})
    result = ShopifyClient(http).fetch_jobs("Shopify", "shopify")
    assert result.fetch_complete and result.parse_error_count == 0
    assert [j.source_job_id for j in result] == [BOARD_ID]


def test_shopify_malformed_or_duplicate_board_rows_block_closures():
    result = parse_partner_feed("Shopify", [board_role(BOARD_ID), {}, board_role(BOARD_ID)], feed_for(BOARD_ID))
    assert not result.fetch_complete and result.parse_error_count == 2
    assert result.total_raw_records == 3 and [j.source_job_id for j in result] == [BOARD_ID]


def test_schedule_rotates_tenants_and_alerts_on_ratio_or_provider_staleness():
    targets = [{"ats": "workday", "identifier": str(i), "name": str(i)} for i in range(12)]
    other = {"ats": "shopify", "identifier": "shopify", "name": "Shopify"}
    now = datetime.now(timezone.utc)
    groups, attempts = [], {}
    for _ in range(3):
        groups.append(scheduled_targets(targets + [other], attempts))
        attempts.update({(t["ats"], t["identifier"]): now for t in groups[-1]})
    assert all(len(group) == 5 and other in group for group in groups)
    assert sorted(t["identifier"] for group in groups for t in group if t != other) == sorted(t["identifier"] for t in targets)
    targets.append(other)
    times = {(t["ats"], t["identifier"]): now for t in targets}
    results = [{"ats": "workday", "status": "failed"}] * 3 + [{"ats": "workday", "status": "success"}] * 7
    assert not assess(targets, results, times, now)[0]  # exactly 30% is allowed
    results[3] = {"ats": "workday", "status": "cooldown"}
    assert assess(targets, results, times, now)[0]
    results = [{"ats": "workday", "status": "success"}] * 10
    assert set(assess(targets, results, {**times, ("shopify", "shopify"): now - timedelta(days=2)}, now)[0]) == {"provider-stale/shopify"}
    assert any("workday" in msg for msg in assess(targets, results, {}, now)[0])


@pytest.mark.parametrize(("ashby_status", "exit_code", "expected_keys"), [
    ("success", 0, '[]'), ("failed", 1, '["degraded-ratio/ashby"]')
])
def test_hosted_schedule_warns_for_workday_without_diluting_new_outages(
        monkeypatch, tmp_path, capsys, ashby_status, exit_code, expected_keys):
    targets = [{"ats": "workday", "identifier": f"tenant{i}", "name": f"Workday{i}"} for i in range(12)]
    for provider in ("ashby", "greenhouse"):
        targets.append({"ats": provider, "identifier": provider, "name": provider})
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(scheduled, "load_target_companies", lambda: targets)
    monkeypatch.setattr(
        scheduled,
        "last_successes",
        lambda: {("ashby", "ashby"): now, ("greenhouse", "greenhouse"): now, ("workday", "tenant0"): now - timedelta(days=2)},
    )
    statuses = {"workday": "cooldown", "greenhouse": "success", "ashby": ashby_status}
    monkeypatch.setattr(scheduled, "sync_company", lambda t: {"company": t["name"], "status": statuses[t["ats"]]})
    output = tmp_path / "job-output"
    monkeypatch.setattr(scheduled, "last_attempts", dict)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("KNOWN_DEGRADED_PROVIDERS", " Workday, ")
    assert scheduled.main() == exit_code
    assert "::warning::workday: 4 degraded due, 12 stale" in capsys.readouterr().out
    assert output.read_text().strip() == "breaches=" + expected_keys


def test_only_known_provider_with_no_results_stays_warning_only():
    targets = [{"ats": "workday", "identifier": "tenant", "name": "Tenant"}]
    now = datetime.now(timezone.utc)
    breaches, warnings, stale = assess(targets, [], {("workday", "tenant"): now - timedelta(days=2)}, now, {"workday"})
    assert breaches == {} and warnings and stale == targets
    assert "empty-batch" in assess([], [], {}, now, {"workday"})[0]


def test_known_degraded_provider_breaches_after_seven_days_without_success(monkeypatch, tmp_path):
    targets = [{"ats": "workday", "identifier": "tenant0", "name": "Workday0"}]
    now = datetime.now(timezone.utc)

    breaches, warnings, stale = assess(targets, [], {("workday", "tenant0"): now - timedelta(days=7)}, now, {"workday"})
    assert breaches == {} and warnings and stale == targets

    for successes in ({("workday", "tenant0"): now - timedelta(days=7, seconds=1)}, {}):
        breaches, warnings, stale = assess(targets, [], successes, now, {"workday"})
        assert set(breaches) == {"provider-stale/workday"}
        assert not warnings
        assert stale == targets

    full_targets = targets + [{"ats": "greenhouse", "identifier": "gh", "name": "Greenhouse"}]
    monkeypatch.setattr(scheduled, "load_target_companies", lambda: full_targets)
    monkeypatch.setattr(
        scheduled,
        "last_successes",
        lambda: {("greenhouse", "gh"): now, ("workday", "tenant0"): now - timedelta(days=7, minutes=1)},
    )
    monkeypatch.setattr(
        scheduled,
        "sync_company",
        lambda t: {"company": t["name"], "status": "cooldown" if t["ats"] == "workday" else "success"},
    )
    output = tmp_path / "job-output"
    monkeypatch.setattr(scheduled, "last_attempts", dict)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("KNOWN_DEGRADED_PROVIDERS", "workday")
    assert scheduled.main() == 1
    assert output.read_text().strip() == 'breaches=["provider-stale/workday"]'
