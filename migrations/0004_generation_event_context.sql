ALTER TABLE generation_jobs ADD COLUMN event_request_id uuid NOT NULL DEFAULT gen_random_uuid();
