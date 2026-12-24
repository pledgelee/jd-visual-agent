-- T-25. Membership and assignment changes do not revise the project brief.
ALTER TABLE projects ADD COLUMN brief_version integer NOT NULL DEFAULT 1 CHECK (brief_version > 0),
    ADD COLUMN reviewed_version integer CHECK (reviewed_version = brief_version);
UPDATE projects SET brief_version=version;

-- T-02 remains the only source of the current assignee and open assignment count.
ALTER TABLE account_assignments ADD UNIQUE (store_id,project_id,id,target_id,kind);
CREATE TABLE work_items (
    id uuid PRIMARY KEY,
    store_id uuid NOT NULL,
    project_id uuid NOT NULL,
    kind text NOT NULL,
    target_type text NOT NULL,
    target_id uuid NOT NULL,
    target_version integer NOT NULL CHECK (target_version > 0),
    target_digest text NOT NULL CHECK (target_digest ~ '^[0-9a-f]{64}$'),
    snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot)='object'),
    impact text NOT NULL,
    submitted_by uuid NOT NULL,
    reason text NOT NULL,
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','in_progress','done','cancelled','superseded')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (store_id,project_id,id),
    FOREIGN KEY (store_id,project_id,id,target_id,kind)
        REFERENCES account_assignments(store_id,project_id,id,target_id,kind),
    FOREIGN KEY (store_id,submitted_by) REFERENCES users(store_id,id)
);
CREATE UNIQUE INDEX one_active_work_item ON work_items(project_id,kind,target_type,target_id)
    WHERE status IN ('open','in_progress');
CREATE INDEX project_work_history ON work_items(project_id,created_at DESC);

-- Keep T-03 history intact. Legacy records without a frozen target cannot be acted on.
ALTER TABLE approvals DROP CONSTRAINT approvals_approval_type_check,
    ADD CHECK (approval_type IN ('operator_review','owner_adoption','fact_final','creative_final',
        'budget_final','artifact_final','conflict_resolution','optional_exclusion','project_review',
        'revision_extension','deletion')),
    ADD COLUMN work_item_id uuid,
    ADD COLUMN target_digest text,
    ADD FOREIGN KEY (store_id,project_id,work_item_id) REFERENCES work_items(store_id,project_id,id),
    ADD CHECK (work_item_id IS NULL OR (target_version IS NOT NULL AND target_digest IS NOT NULL
        AND target_digest ~ '^[0-9a-f]{64}$' AND (decision <> 'rejected' OR nullif(btrim(reason),'') IS NOT NULL)));
CREATE UNIQUE INDEX work_approval ON approvals(work_item_id,approval_type) WHERE work_item_id IS NOT NULL;

CREATE TABLE work_item_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    project_id uuid NOT NULL,
    work_item_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    assignee_id uuid NOT NULL,
    action text NOT NULL CHECK (action IN ('submit','approve','reject','withdraw','supersede',
        'start','complete','cancel','reassign')),
    reason text NOT NULL,
    audit_id bigint NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    operation text,
    idempotency_key uuid,
    parameters_digest text,
    result jsonb,
    FOREIGN KEY (store_id,project_id,work_item_id) REFERENCES work_items(store_id,project_id,id),
    FOREIGN KEY (store_id,actor_id) REFERENCES users(store_id,id),
    FOREIGN KEY (store_id,assignee_id) REFERENCES users(store_id,id),
    CHECK ((operation IS NULL AND idempotency_key IS NULL AND parameters_digest IS NULL AND result IS NULL)
        OR (operation IS NOT NULL AND idempotency_key IS NOT NULL AND parameters_digest IS NOT NULL
            AND result IS NOT NULL)),
    UNIQUE (store_id,actor_id,operation,idempotency_key)
);
CREATE INDEX work_item_history ON work_item_events(work_item_id,audit_id);
