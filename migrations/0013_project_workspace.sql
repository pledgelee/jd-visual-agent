-- Extend T-03 in place. An old archive carries no proof of delivery.
ALTER TABLE projects
    DROP CONSTRAINT projects_status_check,
    ADD COLUMN owner_id uuid,
    ADD COLUMN category text NOT NULL DEFAULT '' CHECK (length(category) <= 120),
    ADD COLUMN specification text NOT NULL DEFAULT '' CHECK (length(specification) <= 200),
    ADD COLUMN stage text NOT NULL DEFAULT 'input'
        CHECK (stage IN ('input','shoot','facts','creative','batch','review','delivery')),
    ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN creation_key uuid,
    ADD COLUMN creation_parameters jsonb,
    ADD UNIQUE(store_id, created_by, creation_key),
    ADD FOREIGN KEY(store_id, owner_id) REFERENCES users(store_id,id),
    ADD CHECK (status IN ('active','waiting_material','blocked_conflict','processing','completed','cancelled','archived'));

UPDATE projects p SET owner_id=u.id, updated_at=coalesce(p.archived_at,p.created_at),
    archived_at=CASE WHEN p.status='archived' THEN coalesce(p.archived_at,p.created_at) END
FROM users u WHERE u.store_id=p.store_id AND u.role='owner';
ALTER TABLE projects ALTER COLUMN owner_id SET NOT NULL,
    ADD CHECK ((status IN ('completed','cancelled','archived')) = (archived_at IS NOT NULL));
CREATE INDEX projects_recent ON projects(store_id, updated_at DESC, id DESC);

ALTER TABLE account_assignments ADD COLUMN project_id uuid,
    ADD FOREIGN KEY(store_id,project_id) REFERENCES projects(store_id,id);
-- Before 0013 kind was free text. A matching target alone does not prove a project link.
-- Validate new or retargeted assignments, leaving legacy reassignment and completion possible.
CREATE FUNCTION require_project_input_target() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind='project_input' AND NEW.project_id IS DISTINCT FROM NEW.target_id THEN
        RAISE EXCEPTION 'project_input requires its project as target' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER project_input_target BEFORE INSERT OR UPDATE OF kind,project_id,target_id ON account_assignments
    FOR EACH ROW EXECUTE FUNCTION require_project_input_target();
CREATE UNIQUE INDEX project_initial_assignment ON account_assignments(project_id)
    WHERE kind='project_input' AND project_id IS NOT NULL;
CREATE INDEX project_pending ON account_assignments(store_id,project_id,user_id)
    WHERE completed_at IS NULL AND project_id IS NOT NULL;

CREATE TABLE project_stage_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    project_id uuid NOT NULL,
    actor_id uuid,
    action text NOT NULL,
    stage text NOT NULL,
    status text NOT NULL,
    version integer NOT NULL CHECK(version>0),
    changed_fields text[] NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(project_id,version),
    FOREIGN KEY (store_id,project_id) REFERENCES projects(store_id,id),
    FOREIGN KEY (store_id,actor_id) REFERENCES users(store_id,id)
);
INSERT INTO project_stage_events(store_id,project_id,action,stage,status,version,created_at)
SELECT store_id,id,'imported',stage,status,version,updated_at FROM projects;
CREATE TRIGGER project_stage_events_immutable BEFORE UPDATE OR DELETE ON project_stage_events
    FOR EACH ROW EXECUTE FUNCTION reject_event_mutation();
