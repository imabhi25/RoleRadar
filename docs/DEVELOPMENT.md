# Development guide

Prerequisites: **Python 3.12+, Node.js 22 and PostgreSQL 16**. Commands below use bash/zsh and a local PostgreSQL installation that your current user can access.

## 1. Install backend dependencies

```bash
git clone https://github.com/imabhi25/RoleRadar.git
cd RoleRadar
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## 2. Initialize a fresh local database

```bash
createdb roleradar
export PGDATABASE=roleradar
psql -v ON_ERROR_STOP=1 -d roleradar -f db/schema.sql
python -m db.migrate
```

The API and ingestion scripts accept `DATABASE_URL` or PostgreSQL's `PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD` and `PGDATABASE` variables. If you use a connection URI, export it for Python and use that same URI with `psql` when applying the schema. The root [`.env.example`](../.env.example) documents configuration; backend variables must be exported into the shell.

## 3. Fetch official job postings

```bash
# Preview one configured source without database writes.
python -m ingestion.cli --company Figma --dry-run

# Populate the local job feed from that source.
python -m ingestion.cli --company Figma

# Optional: sync all configured companies.
python -m ingestion.cli --all
```

These commands require network access; availability and results depend on the employer's source. The included `data/sample_jobs.csv` contains fictional examples for the original CLI and database loader. Sample rows are excluded from the public job-search feed.

## 4. Start the API and frontend

In the backend terminal:

```bash
python -m uvicorn api.main:app --reload
```

In another terminal, from the repository root:

```bash
cd frontend
npm ci
npm run dev
```

Open [http://localhost:5173](http://localhost:5173). Development requests default to the API at `http://127.0.0.1:8000`. Interactive API documentation is available at [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs).

To change the frontend API target, set `VITE_API_BASE_URL` in `frontend/.env.local` and restart Vite. Production cross-origin API URLs must use HTTPS; backend CORS origins are configured with `FRONTEND_ORIGIN`.

## 5. Run the checks

Initialize a separate local database for backend tests:

```bash
python -m pip install pytest httpx
createdb roleradar_test
export PGDATABASE=roleradar_test
psql -v ON_ERROR_STOP=1 -d roleradar_test -f db/schema.sql
python -m db.migrate
TESTING=1 python -m pytest -q -rs
```

If you configured `DATABASE_URL`, point it to this test database as well; it takes precedence over `PGDATABASE`.

Frontend checks, from `frontend/`:

```bash
npm test
npm run lint
npm run build
```

`npm run build` performs TypeScript checking before building. Backend integration tests may skip if PostgreSQL or migrations are missing; CI explicitly rejects skipped tests.
