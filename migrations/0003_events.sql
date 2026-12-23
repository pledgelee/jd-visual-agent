-- The three record kinds share a sequence for cursor pagination.
-- References survive deletion and do not depend on later identity/project migrations.
CREATE SEQUENCE event_ids AS bigint;

CREATE TABLE events (
    kind text NOT NULL,
    id bigint NOT NULL DEFAULT nextval('event_ids'),
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    request_id uuid NOT NULL,
    store_id uuid,
    project_id uuid,
    actor_id uuid,
    object_type text,
    object_id uuid,
    object_version integer CHECK (object_version > 0),
    action text NOT NULL,
    result text NOT NULL,
    error_code text,
    attempt_no integer CHECK (attempt_no > 0),
    charge_record_id uuid,
    usage jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY (kind, id),
    CHECK (project_id IS NULL OR store_id IS NOT NULL),
    CHECK (object_id IS NULL OR object_type IS NOT NULL),
    CHECK (object_version IS NULL OR object_id IS NOT NULL),
    CHECK (kind <> 'job' OR (object_type IS NOT DISTINCT FROM 'job' AND object_id IS NOT NULL)),
    CHECK (kind <> 'system_error' OR error_code IS NOT NULL)
) PARTITION BY LIST (kind);

CREATE TABLE audit_events PARTITION OF events FOR VALUES IN ('audit');
CREATE TABLE job_events PARTITION OF events FOR VALUES IN ('job');
CREATE TABLE system_errors PARTITION OF events FOR VALUES IN ('system_error');

ALTER SEQUENCE event_ids OWNED BY events.id;

CREATE INDEX ON events (store_id, id DESC);
CREATE INDEX ON events (store_id, request_id, id DESC);
CREATE INDEX ON audit_events (store_id, project_id, id DESC);
CREATE INDEX ON job_events (store_id, object_id, id DESC);

CREATE FUNCTION reject_event_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'events are append-only' USING ERRCODE = '55000';
END;
$$;

CREATE TRIGGER events_immutable BEFORE UPDATE OR DELETE ON events
    FOR EACH ROW EXECUTE FUNCTION reject_event_mutation();
CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION reject_event_mutation();
CREATE TRIGGER job_events_no_truncate BEFORE TRUNCATE ON job_events
    FOR EACH STATEMENT EXECUTE FUNCTION reject_event_mutation();
CREATE TRIGGER system_errors_no_truncate BEFORE TRUNCATE ON system_errors
    FOR EACH STATEMENT EXECUTE FUNCTION reject_event_mutation();
