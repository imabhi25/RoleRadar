from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ingestion.clients.shopify import parse_partner_feed
from ingestion.http_client import HardenedHttpClient, HostBudget, RateLimited, retry_after_seconds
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


def test_shopify_feed_must_match_board_before_closing():
    key = "4931fbca-d2b7-47a8-b87a-287c344153f6"
    role = {"id": key, "href": "/careers/software-engineer_" + key, "title": "Software Engineer",
            "locations": ["Canada"], "location": "Toronto"}
    feed = f"""<source><lastBuildDate>Tue, 01 Dec 2026</lastBuildDate><job>
        <partnerJobId>{key}</partnerJobId><description><![CDATA[<p>Build APIs</p>]]></description>
        <listDate>11/30/2026</listDate><alternateLocations><alternateLocation>Canada</alternateLocation>
        </alternateLocations></job></source>"""
    result = parse_partner_feed("Shopify", [role], feed)
    assert result.fetch_complete and result.jobs[0].raw_description == "<p>Build APIs</p>"
    assert result.jobs[0].source_job_id == key and result.jobs[0].posted_at.day == 30
    assert not parse_partner_feed("Shopify", [], feed).fetch_complete
    assert not parse_partner_feed("Shopify", [role], "<source><lastBuildDate/></source>").fetch_complete


def test_schedule_rotates_tenants_and_alerts_on_ratio_or_provider_staleness():
    targets = [{"ats": "workday", "identifier": str(i), "name": str(i)} for i in range(12)]
    other = {"ats": "shopify", "identifier": "shopify", "name": "Shopify"}
    groups = [scheduled_targets(targets + [other], run) for run in (1, 2, 3)]
    assert all(len(group) == 5 and other in group for group in groups)
    assert sorted(t["identifier"] for group in groups for t in group if t != other) == sorted(t["identifier"] for t in targets)
    now = datetime.now(timezone.utc)
    targets.append(other)
    times = {(t["ats"], t["identifier"]): now for t in targets}
    results = [{"status": "failed"}] * 3 + [{"status": "success"}] * 7
    assert not assess(targets, results, times, now)[0]  # exactly 30% is allowed
    results[3] = {"status": "cooldown"}
    assert assess(targets, results, times, now)[0]
    results = [{"status": "success"}] * 10
    assert not assess(targets, results, {**times, ("shopify", "shopify"): now - timedelta(days=2)}, now)[0]
    assert any("workday" in msg for msg in assess(targets, results, {}, now)[0])
