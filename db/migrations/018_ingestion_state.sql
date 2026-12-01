-- Existing installations may already have these tables from the previous ingester.
CREATE TABLE IF NOT EXISTS ingestion_absences (
    run_id INTEGER REFERENCES sync_runs(id) ON DELETE CASCADE,
    source_job_id TEXT NOT NULL,
    PRIMARY KEY (run_id, source_job_id)
);

CREATE TABLE IF NOT EXISTS ingestion_cooldowns (
    source_name TEXT NOT NULL,
    company_identifier TEXT NOT NULL,
    retry_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (source_name, company_identifier)
);
