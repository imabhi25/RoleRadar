"""Production batch policy. Single-company replays retain the CLI's strict exit status."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
import json
import logging
import math
import os
import sys

from api.database import get_db_connection
from ingestion.cli import load_target_companies
from ingestion.pipeline import sync_company


SCOPES = ("all", "workday", "non-workday")


def scoped_targets(targets, scope):
    """Restrict a run to Workday employers, everything else, or all of them.

    The scope decides which employers the run syncs and is accountable for: staleness and
    breaches are judged only over these, so a Workday-only run does not alert on other
    providers. A non-Workday run additionally watches for a silent Workday runner (assess_watched).
    """
    if scope == "all":
        return list(targets)
    if scope == "workday":
        return [t for t in targets if t["ats"] == "workday"]
    if scope == "non-workday":
        return [t for t in targets if t["ats"] != "workday"]
    raise ValueError(f"Unknown scope {scope!r}; expected one of {', '.join(SCOPES)}")


def scheduled_targets(targets, attempts):
    """Every non-Workday employer, plus the third of the Workday employers that has waited longest.

    Waiting is measured from the last recorded attempt, not the last success, so employers that
    keep failing cannot crowd out the rest. A run that dies partway records nothing for the
    employers it missed, which puts them first in the next run.
    """
    never = datetime.min.replace(tzinfo=timezone.utc)
    workday = sorted((t["identifier"] for t in targets if t["ats"] == "workday"),
                     key=lambda identifier: (attempts.get(("workday", identifier), never), identifier))
    due = set(workday[:math.ceil(len(workday) / 3)])
    return [t for t in targets if t["ats"] != "workday" or t["identifier"] in due]


def last_attempts():
    """When each Workday employer was last tried. One in cooldown counts from when it may be retried."""
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute("""SELECT source_name, company_identifier, max(attempted_at) FROM (
                           SELECT source_name, company_identifier, started_at AS attempted_at FROM sync_runs
                           UNION ALL
                           SELECT source_name, company_identifier, retry_at FROM ingestion_cooldowns
                       ) attempts WHERE source_name = 'workday' GROUP BY 1, 2""")
        return {(source, identifier): stamp for source, identifier, stamp in cur}


def last_successes():
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute("""SELECT source_name, company_identifier, max(completed_at)
                       FROM sync_runs WHERE status = 'success' GROUP BY 1, 2""")
        return {(source, identifier): stamp for source, identifier, stamp in cur}


def assess(targets, results, successes, now, known_degraded=()):
    cutoff = now - timedelta(hours=36)
    degraded_cutoff = now - timedelta(days=7)
    never = datetime.min.replace(tzinfo=timezone.utc)
    stale = [t for t in targets if (successes.get((t["ats"], t["identifier"])) or never) < cutoff]
    degraded = Counter(r["ats"] for r in results if r["status"] != "success")
    stale_counts = Counter(t["ats"] for t in stale)
    counts = Counter(t["ats"] for t in targets)
    expired_known = {
        provider for provider in known_degraded
        if provider in counts and all(
            (successes.get((t["ats"], t["identifier"])) or never) < degraded_cutoff
            for t in targets if t["ats"] == provider
        )
    }
    warnings = [
        f"{provider}: {degraded[provider]} degraded due, {stale_counts[provider]} stale configured (known degradation)."
        for provider in sorted(set(known_degraded) - expired_known) if degraded[provider] or stale_counts[provider]
    ]

    # Exclude known providers from both sides of each ratio so they cannot trigger or dilute an incident.
    breaches = {}
    if not targets or (not results and any(t["ats"] not in known_degraded for t in targets)):
        breaches["empty-batch"] = "No configured or due employers."
    for metric, affected, population in (
        ("degraded", degraded, results), ("stale", stale_counts, targets)
    ):
        eligible = sum(t["ats"] not in known_degraded for t in population)
        affected_count = sum(n for p, n in affected.items() if p not in known_degraded)
        if affected_count * 10 > eligible * 3:
            for provider in sorted(affected.keys() - known_degraded):
                breaches[f"{metric}-ratio/{provider}"] = (
                    f"{provider}: {affected[provider]} {metric}; total {affected_count}/{eligible} exceeds 30%."
                )
    for provider, total in counts.items():
        if provider not in known_degraded and stale_counts[provider] == total:
            breaches[f"provider-stale/{provider}"] = f"{provider}: all {total} employers stale for 36 hours."
        elif provider in expired_known:
            breaches[f"provider-stale/{provider}"] = (
                f"{provider}: all {total} employers stale for over 7 days (known degradation expired)."
            )
    return breaches, warnings, stale


def assess_watched(targets, successes, now):
    """Breaches for Workday employers that a separate runner syncs and this run only watches.

    That runner cannot report its own absence, so the hosted run checks the results it leaves in the database.
    72 hours allows a few missed daily refreshes and still warns days before the API stops serving unconfirmed
    jobs (STALE_SOURCE_DAYS, 7 by default). More than 30% stale is a breach, as for the providers a run syncs.
    """
    cutoff = now - timedelta(hours=72)
    never = datetime.min.replace(tzinfo=timezone.utc)
    stale = [t["name"] for t in targets if (successes.get((t["ats"], t["identifier"])) or never) < cutoff]
    if len(stale) * 10 <= len(targets) * 3:
        return {}
    return {"runner-stale/workday": (
        f"workday: {len(stale)}/{len(targets)} employers without a successful sync for 72 hours; "
        f"check the self-hosted runner. Affected: {', '.join(stale)}."
    )}


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Scheduled production ingestion batch.")
    parser.add_argument(
        "--scope", choices=SCOPES, default="all",
        help="Employers this run syncs and alerts on: all (default), workday, or non-workday. "
             "Each run syncs the third of the Workday employers that has waited longest.",
    )
    return parser.parse_args(argv)


def main(argv=()):
    # argv defaults to no arguments (scope "all") so direct calls never read the caller's sys.argv.
    scope = parse_args(list(argv)).scope
    registry = load_target_companies()
    targets = scoped_targets(registry, scope)
    due = scheduled_targets(targets, last_attempts() if any(t["ats"] == "workday" for t in targets) else {})
    results = []
    for target in due:
        try:
            result = sync_company(target)
        except Exception as err:
            logging.exception("Could not finish sync for %s", target["name"])
            result = {"company": target["name"], "status": "failed", "error_message": str(err)}
        results.append({**result, "ats": target["ats"]})
    known = {p.strip().lower() for p in os.getenv("KNOWN_DEGRADED_PROVIDERS", "").split(",") if p.strip()}
    successes, now = last_successes(), datetime.now(timezone.utc)
    breaches, warnings, stale = assess(targets, results, successes, now, known)
    if scope == "non-workday":
        breaches.update(assess_watched(scoped_targets(registry, "workday"), successes, now))
    for warning in warnings:
        print(f"::warning::{warning}")
    if output := os.getenv("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as out:
            print("breaches=" + json.dumps(sorted(breaches)), file=out)
    lines = [f"Scope: {scope}. Employers due: {len(due)}/{len(targets)}. Outcomes: {dict(Counter(r['status'] for r in results))}."]
    for result in results:
        if result["status"] != "success":
            reason = " ".join((result.get("error_message") or "Unknown failure").splitlines())
            lines.append(f"{result['company']} ({result['status']}): {reason[:500]}")
    if stale:
        lines.append("No full success within 36 hours: " + ", ".join(t["name"] for t in stale))
    lines.extend(warnings)
    lines.extend(breaches.values())
    print("\n".join(lines))
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write("<pre>" + escape("\n".join(lines)) + "</pre>\n")
    return int(bool(breaches))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
