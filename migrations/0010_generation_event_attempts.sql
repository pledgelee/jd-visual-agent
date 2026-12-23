-- Historical attempts lack a reliable ordinal or handoff timestamp.
-- Only newly recorded evidence receives these values.
ALTER TABLE generation_provider_attempts
    ADD COLUMN attempt_no integer CHECK (attempt_no > 0),
    ADD COLUMN handed_off_at timestamptz,
    ADD CHECK (handed_off_at IS NULL OR (kind = 'submit' AND attempt_no IS NOT NULL)),
    ADD UNIQUE (job_id, attempt_no);
