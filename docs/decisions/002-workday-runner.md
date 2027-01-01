# Why Workday runs on a self-hosted runner

**Status** — Implemented

## Context

Workday returned HTTP 429 block pages from GitHub-hosted runners,
even during a single-request diagnostic. The same request
succeeded from my home Mac.

This affects 12 of RoleRadar's 98 configured employers.

## Decision

Move Workday ingestion to a self-hosted Mac runner registered
to a separate private repository.

Keep the other 86 employers and public pull request checks on
GitHub-hosted runners.

Pin ingestion code to a reviewed commit, use restricted database
credentials and retain existing request limits and cooldowns.

## Alternatives considered

- **Cloud VPS:** Always available, but another datacenter IP may
  encounter the same blocking.
- **Paid proxy:** Adds recurring costs and another service that
  must be trusted with network traffic.

## Trade-off

The Mac avoids additional hosting costs, but Workday refreshes
depend on it being awake and online. A private repository limits
which workflows can execute on the machine.

A runner that is off cannot report its own absence, so the hosted
ingestion run watches its results: if more than 30% of Workday
employers go 72 hours without a successful sync, it opens an
incident. The site stops showing unconfirmed jobs after 7 days.

## Evidence

[Hosted runner diagnostic](https://github.com/imabhi25/RoleRadar/actions/runs/46711547930) ·
[Workday client](../../ingestion/clients/workday.py) ·
[Runner watch](../../ingestion/scheduled.py)
