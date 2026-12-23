"""Verify the documented PostgreSQL grants using separate fixture logins."""

import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg2.errors import InsufficientPrivilege

from backend.store import Store
from scripts.testing.local_services import DATABASE, LOOPBACK, MIGRATION_ROLE, RECOVERY_ROLE, RUNTIME_ROLE


ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "https://accounts.example.test"
OWNER_PASSWORD = "fixture-owner-password"
RECOVERED_PASSWORD = "fixture-recovered-password"


def run_module(env, module, *args, input=None):
    subprocess.run(
        [sys.executable, "-B", "-m", module, *args], env=env,
        input=input, text=True, check=True, timeout=30,
    )


def verify_role(role, *, can_create):
    with Store().database() as connection, connection.cursor() as cursor:
        cursor.execute("""
            SELECT current_user, session_user, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
                rolbypassrls, has_schema_privilege('public', 'CREATE')
            FROM pg_roles WHERE rolname=current_user
        """)
        assert cursor.fetchone() == (role, role, False, False, False, False, False, can_create)


def deny(statement):
    try:
        with Store().database() as connection, connection.cursor() as cursor:
            cursor.execute(statement)
    except InsufficientPrivilege:
        return
    raise AssertionError(f"Expected insufficient privilege for {statement}")


def checked_json(response, expected=200):
    assert response.status_code == expected, (response.request.url.path, response.status_code)
    return response.json()


def public_write(client, path, body, expected=200):
    bootstrap = checked_json(client.get("/api/setup"))
    return checked_json(
        client.post(path, headers={"X-JD-Session": bootstrap["csrf_token"]}, json=body), expected,
    )


def login(client, password, expected=200):
    return public_write(client, "/api/auth/login", {"username": "owner", "password": password}, expected)


def check_accounts(recovery_env):
    setup_code = uuid4().hex + uuid4().hex
    config = {"JD_RUNTIME_MODE": "server", "JD_PUBLIC_ORIGIN": ORIGIN,
              "JD_SETUP_CODE": setup_code, "JD_HEALTH_TOKEN": uuid4().hex}
    with (
        patch.dict(os.environ, config),
        account_client() as owner,
        account_client() as operator,
    ):
        bootstrap = {"setup_code": setup_code, "store_name": "Fixture Store", "username": "owner",
                     "display_name": "Fixture Owner", "password": OWNER_PASSWORD}
        public_write(owner, "/api/setup", bootstrap)
        public_write(owner, "/api/setup", bootstrap, 409)
        identity = login(owner, OWNER_PASSWORD)
        headers = {"X-JD-Session": identity["csrf_token"]}
        token = uuid4().hex + uuid4().hex
        invitation = checked_json(owner.post("/api/members", headers=headers, json={
            "username": "operator", "display_name": "Fixture Operator", "token": token,
        }))
        public_write(operator, "/api/invitations/accept", {"token": token, "password": "fixture-member-password"})
        members = checked_json(owner.get("/api/members"))["members"]
        active = next(member for member in members if member["id"] == invitation["member"]["id"])
        assert active["status"] == "active"
        checked_json(owner.post("/api/owner-transfers", headers=headers, json={
            "target_id": active["id"], "expected_version": active["version"],
        }))
        events = checked_json(owner.get("/api/audit-events"))["items"]
        assert {"account_initialized", "invitation_created", "owner_transfer_requested"} <= {
            event["action"] for event in events
        }

        run_module(recovery_env, "ops.recover_owner", "--operator", "fixture-operator",
                   "--reason", "forgotten_password", "--password-stdin",
                   input=f"{RECOVERED_PASSWORD}\n{RECOVERED_PASSWORD}\n")
        checked_json(owner.get("/api/auth/session"), 401)
        login(owner, OWNER_PASSWORD, 401)
        recovered = login(owner, RECOVERED_PASSWORD)
        assert recovered["user"]["role"] == "owner" and recovered["pending_transfer"] is None
        events = checked_json(owner.get("/api/audit-events"))["items"]
        assert any(event["action"] == "owner_recovered" and event["result"] == "succeeded" for event in events)


def account_client():
    from backend.app import create_app

    return TestClient(create_app(), base_url=ORIGIN, headers={"Origin": ORIGIN})


def check_heartbeat():
    store = Store()
    store.heartbeat("fixture-worker")
    first = store.runtime_status()
    store.heartbeat("fixture-worker")
    updated = store.runtime_status()
    assert updated["schema"] == "ok" and updated["worker"] == "ok"
    assert updated["last_heartbeat_at"] > first["last_heartbeat_at"]
    store.clear_heartbeat("fixture-worker")
    assert store.runtime_status()["worker"] == "stale"


def main():
    if not (__debug__ and os.environ.get("JD_QA_ROOT") and os.environ.get("PGHOST") == LOOPBACK
            and os.environ.get("PGDATABASE") == DATABASE and os.environ.get("PGUSER") == RUNTIME_ROLE):
        raise RuntimeError("Run through local_services.py --deployment-roles with assertions enabled")
    migration_password = os.environ.pop("JD_QA_MIGRATION_PASSWORD")
    recovery_password = os.environ.pop("JD_QA_RECOVERY_PASSWORD")
    migration_env = dict(os.environ, PGUSER=MIGRATION_ROLE, PGPASSWORD=migration_password)
    recovery_env = dict(os.environ, PGUSER=RECOVERY_ROLE, PGPASSWORD=recovery_password)
    with patch.dict(os.environ, migration_env, clear=True):
        verify_role(MIGRATION_ROLE, can_create=True)
    run_module(migration_env, "ops.migrate_generation")
    with patch.dict(os.environ, migration_env, clear=True), Store().database() as connection:
        with connection.cursor() as cursor:
            cursor.execute((ROOT / "deploy/grants.sql").read_text(encoding="utf-8"))
    run_module(migration_env, "ops.migrate_generation")

    verify_role(RUNTIME_ROLE, can_create=False)
    deny("CREATE TABLE public.fixture_runtime_ddl(id integer)")
    deny("SELECT * FROM owner_recoveries")
    deny("INSERT INTO owner_recoveries DEFAULT VALUES")
    deny("UPDATE account_instance SET store_id = store_id")
    deny("DELETE FROM events WHERE false")
    deny("SELECT * FROM audit_events")
    deny("SELECT setval('event_ids', 1)")
    with patch.dict(os.environ, recovery_env, clear=True):
        verify_role(RECOVERY_ROLE, can_create=False)
        deny("SELECT action FROM events")
        deny("SELECT * FROM generation_jobs")
        deny("UPDATE users SET role = role WHERE false")

    check_accounts(recovery_env)
    check_heartbeat()
    with patch.dict(os.environ, migration_env, clear=True), Store().database() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT database_role, reason FROM owner_recoveries")
            assert cursor.fetchall() == [(RECOVERY_ROLE, "forgotten_password")]
    print("Restricted PostgreSQL login grants passed for migration, accounts, audit, owner recovery and heartbeat.")


if __name__ == "__main__":
    main()
