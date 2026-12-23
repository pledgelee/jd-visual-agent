ALTER TABLE generation_jobs
    ADD COLUMN dispatch_id uuid UNIQUE,
    ADD COLUMN dispatch_receipt_status text CHECK (dispatch_receipt_status IN ('pending', 'succeeded')),
    ADD COLUMN remote_pollable boolean NOT NULL DEFAULT false,
    ADD CHECK (NOT remote_pollable OR remote_id IS NOT NULL),
    ADD CHECK (dispatch_receipt_status IS NULL OR dispatch_id IS NOT NULL);

-- Upgrade with old processes stopped. A save failure or interrupted cache recovery
-- is not evidence of an async submission, even if a synchronous request ID exists.
WITH previous AS (
    SELECT id, status IN ('running', 'waiting') AND NOT recover_only
        AND COALESCE(btrim(remote_id), '') <> '' AND octet_length(remote_id) <= 1024
        AND COALESCE(request->>'adapter', '') NOT IN ('', 'openai_images') AS pollable
    FROM generation_jobs WHERE status IN ('running', 'waiting', 'save_failed')
)
UPDATE generation_jobs AS job
SET status=CASE WHEN previous.pollable THEN 'waiting' ELSE 'uncertain' END,
    remote_pollable=previous.pollable, claimed_by=NULL, lease_until=NULL
FROM previous WHERE job.id=previous.id;

ALTER TABLE generation_jobs ADD CHECK (status <> 'waiting' OR remote_pollable);

CREATE TABLE generation_provider_attempts (
    id uuid PRIMARY KEY,
    job_id text NOT NULL REFERENCES generation_jobs(id),
    kind text NOT NULL CHECK (kind IN ('submit', 'poll')),
    remote_id text CHECK (octet_length(remote_id) <= 1024),
    receipt_status text CHECK (receipt_status IN ('pending', 'succeeded')),
    usage jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(usage) = 'object'),
    CHECK (kind <> 'poll' OR remote_id IS NOT NULL)
);
