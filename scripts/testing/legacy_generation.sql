-- Frozen from backend/store.py at bc644f7 with synthetic rows and object key.
BEGIN;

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

INSERT INTO generation_jobs
    (id, project_id, status, request, idempotency_key, fingerprint, remote_id, usage, error)
VALUES
    ('qa-legacy-success', 'qa-project', 'succeeded', '{"project_id":"qa-project"}',
     'qa-request-success', 'qa-success-fingerprint', 'qa-remote-success', '{"images":1}', NULL),
    ('qa-legacy-uncertain', 'qa-project', 'uncertain', '{"project_id":"qa-project"}',
     'qa-request-uncertain', 'qa-uncertain-fingerprint', 'qa-remote-uncertain', '{}', 'qa-synthetic-timeout')
ON CONFLICT (id) DO NOTHING;

INSERT INTO generation_assets (id, job_id, object_key, mime, byte_size, metadata)
VALUES ('qa-legacy-asset', 'qa-legacy-success', 'qa/legacy.txt', 'text/plain', 23, '{"synthetic":true}')
ON CONFLICT (id) DO NOTHING;

COMMIT;
