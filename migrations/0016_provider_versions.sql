-- A published version is immutable. The last version of each provider is active.
CREATE TABLE provider_config_versions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL REFERENCES account_instance(store_id),
    provider_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    configuration jsonb NOT NULL,
    credential_configured boolean NOT NULL,
    activated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (store_id, provider_id, version)
);

ALTER TABLE execution_authorizations ADD COLUMN provider_version_id uuid REFERENCES provider_config_versions;
ALTER TABLE generation_jobs ADD COLUMN provider_version_id uuid REFERENCES provider_config_versions;
