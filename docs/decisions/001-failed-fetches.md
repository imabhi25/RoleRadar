# Why failed fetches never deactivate jobs

**Status** — Implemented

## Context

An employer has 12 active jobs. A network failure interrupts the
next refresh after five postings. Treating the seven missing jobs
as closed would hide opportunities that applicants could still
apply for.

## Decision

Only complete, validated refreshes can deactivate missing jobs.

- Failed fetches preserve existing listings.
- Partial fetches can update valid records without removing others.
- Empty results and suspiciously large drops (at least 3 jobs and at
  least half of an employer's active jobs) need three trustworthy
  observations before removal: the current refresh plus two earlier
  ones completed in the previous 24 hours. Workday employers refresh
  about once a day, so theirs may be up to 96 hours old.
- Smaller drops from a complete refresh are applied immediately.

A listing that reappears resets its absence count.

## Trade-off

Some expired jobs may remain visible longer. I accepted this
delay because a single provider outage could otherwise remove
an employer's entire job feed.

## Implementation

[Ingestion pipeline](../../ingestion/pipeline.py) ·
[Regression tests](../../tests/test_ingestion_safety.py) ·
[12-to-5 scenario](../../tests/test_ingestion_safety.py#L148-L158)
