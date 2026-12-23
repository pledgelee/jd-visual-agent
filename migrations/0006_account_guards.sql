-- Writers of later work items must lock the recipient against concurrent disablement.
CREATE INDEX ON account_assignments(store_id,user_id) WHERE completed_at IS NULL;
CREATE FUNCTION require_active_assignee() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.completed_at IS NULL THEN
        PERFORM 1 FROM users WHERE store_id=NEW.store_id AND id=NEW.user_id AND status='active' FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'assignee must be active' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER active_assignee BEFORE INSERT OR UPDATE ON account_assignments
    FOR EACH ROW EXECUTE FUNCTION require_active_assignee();

-- Restricted to the host recovery role. Never export the host identity as an account actor.
CREATE TABLE owner_recoveries (
    request_id uuid PRIMARY KEY,
    store_id uuid NOT NULL,
    user_id uuid NOT NULL,
    operator_name varchar(64) NOT NULL,
    database_role text NOT NULL DEFAULT current_user,
    reason text NOT NULL CHECK (reason IN ('forgotten_password','security_incident')),
    occurred_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (store_id,user_id) REFERENCES users(store_id,id)
);
CREATE TRIGGER owner_recoveries_immutable BEFORE UPDATE OR DELETE ON owner_recoveries
    FOR EACH ROW EXECUTE FUNCTION reject_event_mutation();
