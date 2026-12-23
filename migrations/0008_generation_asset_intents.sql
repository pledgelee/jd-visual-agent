CREATE TABLE generation_asset_intents (
    id text PRIMARY KEY,
    job_id text REFERENCES generation_jobs(id),
    storage_location text NOT NULL CHECK (storage_location IN ('public', 'private')),
    object_key text NOT NULL,
    mime text NOT NULL,
    byte_size bigint NOT NULL,
    content_digest text NOT NULL,
    metadata jsonb NOT NULL,
    check_after timestamptz NOT NULL DEFAULT now(),
    UNIQUE (storage_location, object_key)
);
CREATE INDEX generation_asset_intents_due ON generation_asset_intents(check_after);
