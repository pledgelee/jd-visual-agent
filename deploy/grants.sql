-- Run as jd_visual_migration after applying migrations. The DBA grants database
-- CONNECT and schema USAGE separately and restricts CREATE before migration.
BEGIN;

GRANT USAGE ON SEQUENCE public.event_ids TO jd_visual_runtime, jd_visual_recovery;

GRANT SELECT ON public.migration_history TO jd_visual_runtime;
GRANT SELECT, INSERT ON public.provider_config_versions TO jd_visual_runtime;
GRANT SELECT, INSERT, UPDATE ON public.generation_jobs TO jd_visual_runtime;
GRANT SELECT (id, job_id, kind, receipt_status, attempt_no, handed_off_at,
              denial_code, denied_authorization_id, denied_image_count, denial_retry_at),
    INSERT (id, job_id, kind, remote_id, attempt_no),
    UPDATE (receipt_status, remote_id, usage, handed_off_at, denial_code,
            denied_authorization_id, denied_image_count, denial_retry_at)
    ON public.generation_provider_attempts TO jd_visual_runtime;
GRANT SELECT, INSERT ON public.generation_assets TO jd_visual_runtime;
GRANT SELECT, DELETE, INSERT (id, job_id, project_id_uuid, storage_location, object_key, mime, byte_size, content_digest, metadata),
    UPDATE (check_after)
    ON public.generation_asset_intents TO jd_visual_runtime;
GRANT SELECT, INSERT, DELETE ON public.generation_worker_heartbeats TO jd_visual_runtime;
GRANT UPDATE (seen_at) ON public.generation_worker_heartbeats TO jd_visual_runtime;
-- Callers access event partitions through the parent table.
GRANT SELECT, INSERT ON public.events TO jd_visual_runtime;

-- PostgreSQL requires UPDATE on at least one column for SELECT FOR UPDATE.
GRANT SELECT (store_id), UPDATE (singleton) ON public.account_instance
    TO jd_visual_runtime, jd_visual_recovery;
GRANT SELECT, INSERT ON public.stores TO jd_visual_runtime;
-- T-03 project scope and authorization policy. The runtime role can only mutate
-- state through the authenticated API and Worker paths.
GRANT SELECT, INSERT, UPDATE ON public.projects TO jd_visual_runtime;
GRANT SELECT, INSERT, UPDATE ON public.project_members TO jd_visual_runtime;
GRANT SELECT, INSERT, UPDATE ON public.approvals TO jd_visual_runtime;
GRANT SELECT, INSERT, UPDATE (used_calls, used_images, status, revoked_at)
    ON public.execution_authorizations TO jd_visual_runtime;
GRANT SELECT, INSERT ON public.users, public.sessions, public.invitations,
    public.password_reset_tokens, public.owner_transfer_requests TO jd_visual_runtime;
GRANT UPDATE (role, status, password_hash, version) ON public.users TO jd_visual_runtime;
GRANT UPDATE (last_seen_at, verified_at, revoked_at) ON public.sessions TO jd_visual_runtime;
GRANT UPDATE (used_at, revoked_at)
    ON public.invitations, public.password_reset_tokens TO jd_visual_runtime;
GRANT UPDATE (status, resolved_at) ON public.owner_transfer_requests TO jd_visual_runtime;
GRANT SELECT, INSERT, UPDATE (user_id, completed_at) ON public.account_assignments TO jd_visual_runtime;
GRANT SELECT, INSERT ON public.project_stage_events TO jd_visual_runtime;
GRANT SELECT, INSERT, UPDATE (code, color, specification, supplier, enabled)
    ON public.project_skus TO jd_visual_runtime;
GRANT SELECT, INSERT ON public.product_write_receipts, public.parameter_drafts,
    public.parameter_draft_skus TO jd_visual_runtime;
GRANT SELECT, INSERT, UPDATE (status) ON public.work_items TO jd_visual_runtime;
GRANT SELECT, INSERT ON public.work_item_events TO jd_visual_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.login_attempts TO jd_visual_runtime;

-- The maintenance command reads the owner row, revokes credentials and appends
-- an audit event. It reads only the event ID returned by the insert.
GRANT SELECT, UPDATE (password_hash, version) ON public.users TO jd_visual_recovery;
GRANT SELECT (user_id, revoked_at), UPDATE (revoked_at) ON public.sessions TO jd_visual_recovery;
GRANT SELECT (user_id, used_at, revoked_at), UPDATE (revoked_at)
    ON public.password_reset_tokens TO jd_visual_recovery;
GRANT SELECT (attempt_key), DELETE ON public.login_attempts TO jd_visual_recovery;
GRANT SELECT (owner_id, status), UPDATE (status, resolved_at)
    ON public.owner_transfer_requests TO jd_visual_recovery;
GRANT INSERT (request_id, store_id, user_id, operator_name, reason)
    ON public.owner_recoveries TO jd_visual_recovery;
GRANT INSERT (kind, request_id, store_id, project_id, actor_id, action, result,
    object_type, object_id, object_version, error_code, attempt_no, charge_record_id, usage),
    SELECT (id) ON public.events TO jd_visual_recovery;

COMMIT;
