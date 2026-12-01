"""Ingestion-owned state. Install lazily for scheduled and standalone CLI invocations."""

def ensure_state(cur):
    # Each table is additive. Serialize first-time setup across independent workers.
    cur.execute("""
        DO $$ BEGIN
            IF to_regclass('ingestion_absences') IS NULL OR to_regclass('ingestion_cooldowns') IS NULL THEN
                PERFORM pg_advisory_xact_lock(721451809);
                CREATE TABLE IF NOT EXISTS ingestion_absences (
                    run_id INTEGER REFERENCES sync_runs(id) ON DELETE CASCADE,
                    source_job_id TEXT NOT NULL,
                    PRIMARY KEY (run_id, source_job_id)
                );
                CREATE TABLE IF NOT EXISTS ingestion_cooldowns (
                    source_name TEXT NOT NULL, company_identifier TEXT NOT NULL,
                    retry_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (source_name, company_identifier)
                );
            END IF;
        END $$
    """)
