# RoleRadar

**One search for software jobs from 98 Canadian and US employers, with Canadian co-ops, internships and entry-level roles first.**

I built it as a co-op student because finding openings for my next work term meant checking dozens of separate career pages.

**[Live site](https://roleradar-jobs.vercel.app)** · **[Market dashboard](https://roleradar-jobs.vercel.app/stats)** · [![CI](https://github.com/imabhi25/RoleRadar/actions/workflows/ci.yml/badge.svg)](https://github.com/imabhi25/RoleRadar/actions/workflows/ci.yml)

![RoleRadar live demo: Early-Career Canada view, opening a job, and switching filters](docs/screenshots/demo.gif)

**98 employers** · **9 hiring platforms** · **2,000+ automated tests** · React, TypeScript, FastAPI, PostgreSQL

## The interesting problems

- **A failed fetch must not delete real jobs.** Only complete, validated refreshes can close a listing, and suspicious drops need three matching observations. [Decision record](docs/decisions/001-failed-fetches.md) · [Pipeline](ingestion/pipeline.py)
- **Nine platforms, nine formats.** Provider adapters map each one into a [shared model](ingestion/base.py), then a [normalizer](ingestion/normalizer.py) extracts role, location, skills and pay.
- **Workday blocks cloud servers.** Its 12 employers sync from a self-hosted runner, and the hosted job raises an alert if that runner goes quiet. [Decision record](docs/decisions/002-workday-runner.md)
- **Summaries must be checkable.** They are [excerpts of the original posting](frontend/src/utils/postingSummary.ts), not generated text, so eligibility rules stay in the employer's own words.
- **Employer HTML is untrusted.** Descriptions are [sanitized](frontend/src/utils/sanitizeDescription.ts) before display.

## Architecture

```mermaid
flowchart LR
    ATS["8 hiring platforms<br/>86 employers"] --> GHA["GitHub Actions<br/>adapters → normalize → upsert"] --> DB[(PostgreSQL)]
    WD["Workday<br/>12 employers"] --> Runner["Self-hosted runner<br/>same pipeline"] --> DB
    DB --> API["FastAPI<br/>on Vercel"] --> UI["React + TypeScript<br/>on Vercel"]
```

**How fresh is the data?** The hosted sync is scheduled every 3 hours, but GitHub often starts scheduled jobs late or skips them, so gaps of 6–9 hours are common. Each Workday employer refreshes about once a day while the runner, my Mac, is on. Jobs that no sync has confirmed for 7 days are hidden.

## Testing

[CI](.github/workflows/ci.yml) runs the backend tests against a real PostgreSQL 16 database and fails if any are skipped. The frontend job runs component and behavior tests, ESLint, TypeScript and a production build.

## How I used AI

I built this project with AI coding assistants, mainly Claude Code. Commits it contributed to generally carry a `Co-Authored-By` line, so the history shows where it was used. Changes go through the test suite above, and the reasoning behind key tradeoffs is in the [decision records](docs/decisions/).

## Market dashboard

![RoleRadar market dashboard: posting, employer and location counts, jobs by country and the most requested skills](docs/screenshots/stats.png)

## Quickstart

Prerequisites: Python 3.12+, Node.js 22 and PostgreSQL 16. Run the API and the UI in two terminals.

```bash
# 1. Backend and database
git clone https://github.com/imabhi25/RoleRadar.git && cd RoleRadar
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
createdb roleradar && export PGDATABASE=roleradar
psql -v ON_ERROR_STOP=1 -d roleradar -f db/schema.sql && python -m db.migrate

# 2. Load real postings from one employer, then start the API (http://127.0.0.1:8000/docs)
python -m ingestion.cli --company Figma
python -m uvicorn api.main:app --reload

# 3. In a second terminal, start the UI (http://localhost:5173)
cd frontend && npm ci && npm run dev
```

Full setup, all employers and the test commands are in the [development guide](docs/DEVELOPMENT.md).

## Repository guide

| Path | Purpose |
| --- | --- |
| [`frontend/`](frontend/) | React app and its tests |
| [`api/`](api/) | FastAPI app: [routes](api/routes/), [search filters](api/job_filters.py), [visibility rules](api/visibility.py) |
| [`ingestion/`](ingestion/) | Platform adapters, normalization and sync pipeline |
| [`db/`](db/) | Schema and versioned SQL migrations |
| [`tests/`](tests/) | Backend and ingestion tests |
| [`docs/`](docs/) | [Development guide](docs/DEVELOPMENT.md), decision records, design notes and past audits |

RoleRadar links to employers' own application pages and does not submit applications.

## License

[MIT](LICENSE)
