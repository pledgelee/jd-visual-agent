ALTER TABLE generation_provider_attempts
    ADD COLUMN denial_code text CHECK (denial_code IN ('authorization_invalid', 'storage_unavailable')),
    ADD COLUMN denied_authorization_id uuid REFERENCES execution_authorizations(id),
    ADD COLUMN denied_image_count integer CHECK (denied_image_count BETWEEN 1 AND 4),
    ADD CHECK ((denied_authorization_id IS NULL) = (denied_image_count IS NULL)),
    ADD CHECK (denied_authorization_id IS NULL OR denial_code IS NOT NULL),
    ADD CHECK (denial_code IS NULL OR (
        kind = 'submit' AND attempt_no IS NOT NULL AND handed_off_at IS NULL AND receipt_status IS NULL
    ));
