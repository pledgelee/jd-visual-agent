-- Reserve an audit scope before a store exists, including for rejected setup attempts.
CREATE TABLE account_instance (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    store_id uuid UNIQUE NOT NULL DEFAULT gen_random_uuid()
);
INSERT INTO account_instance DEFAULT VALUES;

CREATE TABLE stores (
    id uuid PRIMARY KEY REFERENCES account_instance(store_id),
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL REFERENCES stores,
    username text NOT NULL,
    username_key text NOT NULL,
    display_name text NOT NULL,
    password_hash text,
    role text NOT NULL CHECK (role IN ('owner','operator')),
    status text NOT NULL CHECK (status IN ('invited','active','disabled')),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((status = 'invited') = (password_hash IS NULL)),
    CHECK (role <> 'owner' OR status = 'active'),
    UNIQUE (store_id,username_key),
    UNIQUE (store_id,id),
    owner_store uuid GENERATED ALWAYS AS (CASE WHEN role = 'owner' THEN store_id END) STORED UNIQUE
);
-- Unique owner_store prevents two owners. Check the lower bound at commit so roles can swap.
ALTER TABLE stores ADD FOREIGN KEY (id) REFERENCES users(owner_store) DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE sessions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    user_id uuid NOT NULL,
    token_hash bytea UNIQUE NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    verified_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT now() + interval '7 days',
    revoked_at timestamptz,
    FOREIGN KEY (store_id,user_id) REFERENCES users(store_id,id)
);
CREATE INDEX ON sessions(user_id) WHERE revoked_at IS NULL;

CREATE TABLE invitations (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    user_id uuid NOT NULL,
    token_hash bytea UNIQUE NOT NULL,
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY(store_id,user_id) REFERENCES users(store_id,id)
);
CREATE UNIQUE INDEX invitation_one_live ON invitations(user_id) WHERE used_at IS NULL AND revoked_at IS NULL;
CREATE TABLE password_reset_tokens (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    user_id uuid NOT NULL,
    token_hash bytea UNIQUE NOT NULL,
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY(store_id,user_id) REFERENCES users(store_id,id)
);
CREATE UNIQUE INDEX reset_one_live ON password_reset_tokens(user_id) WHERE used_at IS NULL AND revoked_at IS NULL;
CREATE TABLE account_assignments (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL,
    user_id uuid NOT NULL,
    kind text NOT NULL,
    target_id uuid NOT NULL,
    completed_at timestamptz,
    FOREIGN KEY(store_id,user_id) REFERENCES users(store_id,id)
);
CREATE TABLE owner_transfer_requests (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    store_id uuid NOT NULL REFERENCES stores,
    owner_id uuid NOT NULL,
    target_id uuid NOT NULL,
    status text NOT NULL CHECK(status IN ('pending','accepted','cancelled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    FOREIGN KEY(store_id,owner_id) REFERENCES users(store_id,id),
    FOREIGN KEY(store_id,target_id) REFERENCES users(store_id,id)
);
CREATE UNIQUE INDEX transfer_one_pending_target ON owner_transfer_requests(store_id,target_id) WHERE status='pending';
CREATE UNIQUE INDEX transfer_one_pending_store ON owner_transfer_requests(store_id) WHERE status='pending';
CREATE TABLE login_attempts (
    attempt_key bytea PRIMARY KEY,
    attempts integer NOT NULL CHECK(attempts >= 0),
    window_at timestamptz NOT NULL
);
