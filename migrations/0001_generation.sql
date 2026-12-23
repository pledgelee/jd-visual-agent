CREATE TABLE IF NOT EXISTS generation_jobs (
    id text PRIMARY KEY,
    project_id text NOT NULL,
    status text NOT NULL,
    request jsonb NOT NULL,
    idempotency_key text UNIQUE NOT NULL,
    fingerprint text NOT NULL,
    remote_id text,
    usage jsonb NOT NULL DEFAULT '{}',
    error text,
    claimed_by text,
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS generation_jobs_status_created ON generation_jobs(status, created_at);
CREATE TABLE IF NOT EXISTS generation_assets (
    id text PRIMARY KEY,
    job_id text REFERENCES generation_jobs(id),
    object_key text UNIQUE NOT NULL,
    mime text NOT NULL,
    byte_size bigint NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
