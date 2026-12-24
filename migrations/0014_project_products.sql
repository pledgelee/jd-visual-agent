-- A project starts empty. Creating its first SKU enables that SKU.
CREATE TABLE project_skus (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    project_id uuid NOT NULL,
    code text NOT NULL CHECK (length(btrim(code)) BETWEEN 1 AND 80),
    color text NOT NULL CHECK (length(btrim(color)) BETWEEN 1 AND 80),
    specification text NOT NULL CHECK (length(btrim(specification)) BETWEEN 1 AND 200),
    supplier text NOT NULL DEFAULT '' CHECK (length(supplier) <= 200),
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (store_id,project_id) REFERENCES projects(store_id,id),
    UNIQUE (project_id,id)
);
CREATE UNIQUE INDEX project_sku_code ON project_skus(project_id,lower(btrim(code)));

-- T-04 will add a project-scoped asset version FK before permitting file sources.
CREATE TABLE parameter_drafts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    project_id uuid NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    field_name text NOT NULL CHECK (length(btrim(field_name)) BETWEEN 1 AND 80),
    raw_value text NOT NULL CHECK (length(raw_value) BETWEEN 1 AND 1000 AND btrim(raw_value) <> ''),
    normalized_value text NOT NULL CHECK (length(btrim(normalized_value)) BETWEEN 1 AND 200),
    unit text NOT NULL CHECK (length(btrim(unit)) BETWEEN 1 AND 32),
    source_type text NOT NULL CHECK (source_type IN ('supplier','measured','manual')),
    source_ref text NOT NULL CHECK (length(btrim(source_ref)) BETWEEN 1 AND 500),
    asset_version_id uuid CHECK (asset_version_id IS NULL),
    FOREIGN KEY (store_id,project_id) REFERENCES projects(store_id,id),
    FOREIGN KEY (store_id,created_by) REFERENCES users(store_id,id),
    UNIQUE (project_id,id)
);

CREATE TABLE parameter_draft_skus (
    project_id uuid NOT NULL,
    draft_id uuid NOT NULL,
    sku_id uuid NOT NULL,
    PRIMARY KEY (project_id,draft_id,sku_id),
    FOREIGN KEY (project_id,draft_id) REFERENCES parameter_drafts(project_id,id),
    FOREIGN KEY (project_id,sku_id) REFERENCES project_skus(project_id,id)
);
CREATE INDEX parameter_draft_impact ON parameter_draft_skus(project_id,sku_id);

CREATE TABLE product_write_receipts (
    store_id uuid NOT NULL,
    project_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    operation text NOT NULL,
    request_key uuid NOT NULL,
    request_digest text NOT NULL,
    result jsonb NOT NULL,
    PRIMARY KEY (store_id,actor_id,operation,request_key),
    FOREIGN KEY (store_id,project_id) REFERENCES projects(store_id,id),
    FOREIGN KEY (store_id,actor_id) REFERENCES users(store_id,id)
);
