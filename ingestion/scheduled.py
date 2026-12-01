"""Production batch policy. Single-company replays retain the CLI's strict exit status."""
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
import logging
import os

from api.database import get_db_connection
from ingestion.cli import load_target_companies
from ingestion.pipeline import sync_company


def scheduled_targets(targets, run_number):
    workday = sorted(t["identifier"] for t in targets if t["ats"] == "workday")
    due = set(workday[(run_number - 1) % 3::3])
    return [t for t in targets if t["ats"] != "workday" or t["identifier"] in due]


def last_successes():
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute("""SELECT source_name, company_identifier, max(completed_at)
                       FROM sync_runs WHERE status = 'success' GROUP BY 1, 2""")
        return {(source, identifier): stamp for source, identifier, stamp in cur}


def assess(targets, results, successes, now):
    # Count outright failures, partial snapshots and open circuits among employers due this run.
    degraded = sum(r["status"] != "success" for r in results)
    cutoff = now - timedelta(hours=36)
    stale = [t for t in targets if (successes.get((t["ats"], t["identifier"])) or
                                    datetime.min.replace(tzinfo=timezone.utc)) < cutoff]
    counts = Counter(t["ats"] for t in targets)
    stale_counts = Counter(t["ats"] for t in stale)
    breaches = []
    if not results or degraded * 10 > len(results) * 3:
        breaches.append(f"Degraded employers: {degraded}/{len(results)} due (threshold >30%).")
    if not targets or len(stale) * 10 > len(targets) * 3:
        breaches.append(f"Stale employers: {len(stale)}/{len(targets)} configured (threshold >30%).")
    for provider, total in sorted(counts.items()):
        if total >= 3 and stale_counts[provider] == total:
            breaches.append(f"{provider}: all {total} employers lack a successful refresh within 36 hours.")
    return breaches, stale


def main():
    targets = load_target_companies()
    due = scheduled_targets(targets, int(os.environ["GITHUB_RUN_NUMBER"]))
    results = []
    for target in due:
        try:
            result = sync_company(target)
        except Exception as err:
            logging.exception("Could not finish sync for %s", target["name"])
            result = {"company": target["name"], "status": "failed", "error_message": str(err)}
        results.append(result)
    breaches, stale = assess(targets, results, last_successes(), datetime.now(timezone.utc))
    lines = [f"Employers due: {len(due)}/{len(targets)}. Outcomes: {dict(Counter(r['status'] for r in results))}."]
    for result in results:
        if result["status"] != "success":
            reason = " ".join((result.get("error_message") or "Unknown failure").splitlines())
            lines.append(f"{result['company']} ({result['status']}): {reason[:500]}")
    if stale:
        lines.append("No full success within 36 hours: " + ", ".join(t["name"] for t in stale))
    lines.extend(breaches)
    print("\n".join(lines))
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write("<pre>" + escape("\n".join(lines)) + "</pre>\n")
    return int(bool(breaches))


if __name__ == "__main__":
    raise SystemExit(main())
