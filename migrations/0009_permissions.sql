-- T-03 durable project membership, review separation and execution authorization.
-- The legacy text project_id is retained for compatibility. Formal APIs use the UUID
-- association below and fail closed when it is absent.
CREATE TABLE projects (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL REFERENCES stores,
    name text NOT NULL CHECK (btrim(name) <> ''),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_by uuid NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz,
    UNIQUE (store_id, id),
    FOREIGN KEY (store_id, created_by) REFERENCES users(store_id, id)
);

CREATE TABLE project_members (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    project_id uuid NOT NULL,
    user_id uuid NOT NULL,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'removed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    removed_at timestamptz,
    UNIQUE (store_id, project_id, user_id),
    FOREIGN KEY (store_id, project_id) REFERENCES projects(store_id, id),
    FOREIGN KEY (store_id, user_id) REFERENCES users(store_id, id)
);
CREATE INDEX project_members_user_scope ON project_members(store_id, user_id, project_id)
    WHERE status = 'active';

-- A review submitted by an operator and a final owner decision are separate rows.
CREATE TABLE approvals (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    project_id uuid NOT NULL,
    approval_type text NOT NULL CHECK (approval_type IN (
        'operator_review', 'owner_adoption', 'fact_final', 'creative_final',
        'budget_final', 'artifact_final', 'conflict_resolution', 'optional_exclusion'
    )),
    target_type text NOT NULL,
    target_id uuid NOT NULL,
    target_version integer CHECK (target_version > 0),
    submitted_by uuid NOT NULL,
    decided_by uuid,
    source_approval_id uuid,
    adopted_by uuid,
    adopted_at timestamptz,
    decision text NOT NULL DEFAULT 'pending' CHECK (decision IN ('pending', 'approved', 'rejected', 'revoked')),
    reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    decided_at timestamptz,
    FOREIGN KEY (store_id, project_id) REFERENCES projects(store_id, id),
    FOREIGN KEY (store_id, submitted_by) REFERENCES users(store_id, id),
    FOREIGN KEY (store_id, decided_by) REFERENCES users(store_id, id),
    FOREIGN KEY (source_approval_id) REFERENCES approvals(id),
    FOREIGN KEY (store_id, adopted_by) REFERENCES users(store_id, id)
);
CREATE INDEX approvals_project_target ON approvals(store_id, project_id, target_type, target_id, created_at DESC);

CREATE TABLE execution_authorizations (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    project_id uuid NOT NULL,
    provider_id text NOT NULL CHECK (btrim(provider_id) <> ''),
    model text NOT NULL CHECK (btrim(model) <> ''),
    modality text NOT NULL CHECK (modality IN ('image', 'video')),
    operation text NOT NULL CHECK (operation IN ('generate', 'edit')),
    size text NOT NULL,
    quality text NOT NULL,
    scope jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(scope) = 'object'),
    max_calls bigint NOT NULL CHECK (max_calls > 0),
    max_images bigint NOT NULL CHECK (max_images > 0),
    used_calls bigint NOT NULL DEFAULT 0 CHECK (used_calls >= 0),
    used_images bigint NOT NULL DEFAULT 0 CHECK (used_images >= 0),
    status text NOT NULL DEFAULT 'approved' CHECK (status IN ('approved', 'revoked', 'expired')),
    approved_by uuid NOT NULL,
    approved_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (store_id, project_id) REFERENCES projects(store_id, id),
    FOREIGN KEY (store_id, approved_by) REFERENCES users(store_id, id),
    CHECK (used_calls <= max_calls AND used_images <= max_images)
);
CREATE INDEX execution_authorizations_active ON execution_authorizations(store_id, project_id, status, expires_at);

ALTER TABLE generation_jobs
    ADD COLUMN project_id_uuid uuid,
    ADD COLUMN authorization_id uuid,
    ADD COLUMN requested_by uuid,
    ADD COLUMN authorization_consumed boolean NOT NULL DEFAULT false;
ALTER TABLE generation_jobs
    ADD CONSTRAINT generation_jobs_project_fk FOREIGN KEY (project_id_uuid) REFERENCES projects(id),
    ADD CONSTRAINT generation_jobs_authorization_fk FOREIGN KEY (authorization_id) REFERENCES execution_authorizations(id),
    ADD CONSTRAINT generation_jobs_requested_by_fk FOREIGN KEY (requested_by) REFERENCES users(id);
CREATE INDEX generation_jobs_project_scope ON generation_jobs(project_id_uuid, created_at DESC);

ALTER TABLE generation_assets ADD COLUMN project_id_uuid uuid;
ALTER TABLE generation_assets ADD CONSTRAINT generation_assets_project_fk FOREIGN KEY (project_id_uuid) REFERENCES projects(id);
ALTER TABLE generation_asset_intents ADD COLUMN project_id_uuid uuid;
ALTER TABLE generation_asset_intents ADD CONSTRAINT generation_asset_intents_project_fk FOREIGN KEY (project_id_uuid) REFERENCES projects(id);

CREATE OR REPLACE FUNCTION require_owner_authorization() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM users WHERE store_id = NEW.store_id AND id = NEW.approved_by
          AND role = 'owner' AND status = 'active'
    ) THEN
        RAISE EXCEPTION 'execution authorization requires an active owner' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER execution_authorization_owner
    BEFORE INSERT OR UPDATE OF approved_by ON execution_authorizations
    FOR EACH ROW EXECUTE FUNCTION require_owner_authorization();
