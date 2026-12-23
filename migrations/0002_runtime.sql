ALTER TABLE generation_jobs ADD COLUMN recover_only boolean NOT NULL DEFAULT false;
ALTER TABLE generation_jobs ADD COLUMN output_storage text CHECK (output_storage IN ('public', 'private'));
-- The old workbench did not distinguish a requeued recovery from a fresh job.
UPDATE generation_jobs SET recover_only=true
WHERE status='queued' AND (updated_at <> created_at OR remote_id IS NOT NULL);

ALTER TABLE generation_assets ADD COLUMN storage_location text NOT NULL DEFAULT 'public'
    CHECK (storage_location IN ('public', 'private'));
ALTER TABLE generation_assets DROP CONSTRAINT generation_assets_object_key_key;
ALTER TABLE generation_assets ADD UNIQUE (storage_location, object_key);

CREATE TABLE generation_worker_heartbeats (
    worker_id text PRIMARY KEY,
    seen_at timestamptz NOT NULL DEFAULT now()
);
