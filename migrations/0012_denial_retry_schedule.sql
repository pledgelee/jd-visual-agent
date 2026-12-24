ALTER TABLE generation_provider_attempts
    ADD COLUMN denial_retry_at timestamptz,
    ADD CHECK (denial_retry_at IS NULL OR denial_code IS NOT NULL);
