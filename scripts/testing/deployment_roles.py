"""Verify the documented PostgreSQL grants using separate fixture logins."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg2.errors import InsufficientPrivilege

from backend.store import StorageUnavailable, Store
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
    provider_config = Path(os.environ["JD_QA_ROOT"]) / "deployment.toml"
    provider_config.write_text("""
[[providers]]
id = "fixture-provider"
name = "Fixture"
base_url = "https://127.0.0.1:1"
adapter = "openai_images"
api_key_env = "FIXTURE_ONLY"
discover = false
terms_status = "verified"
models = ["fixture-model"]
[providers.model_options."fixture-model"]
manual_authorized = true
""", encoding="utf-8")
    config = {"JD_RUNTIME_MODE": "server", "JD_PUBLIC_ORIGIN": ORIGIN,
              "JD_PROVIDER_CONFIG": str(provider_config), "FIXTURE_ONLY": uuid4().hex,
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
        project = checked_json(owner.post("/api/projects", headers=headers, json={"name": "权限夹具项目"}), 201)["project"]
        checked_json(owner.post(f"/api/projects/{project['id']}/members", headers=headers,
                                json={"user_id": active["id"]}), 201)
        operator_identity = public_write(operator, "/api/auth/login", {
            "username": "operator", "password": "fixture-member-password",
        })
        operator_headers = {"X-JD-Session": operator_identity["csrf_token"]}
        draft = checked_json(operator.post("/api/projects", headers=operator_headers,
                              json={"name": "运营草稿", "idempotency_key": str(uuid4())}), 201)["project"]
        draft_path = f"/api/projects/{draft['id']}"
        checked_json(operator.patch(draft_path, headers=operator_headers,
                                    json={"category": "合成类目", "expected_version": 1}))
        sku = checked_json(operator.post(draft_path + "/skus", headers=operator_headers, json={
            "expected_version": 2, "idempotency_key": str(uuid4()), "code": "S1",
            "color": "蓝", "specification": "大号"}), 201)["sku"]
        item = draft_path + "/skus/" + sku["id"]
        checked_json(operator.patch(item, headers=operator_headers, json={
            "expected_version": 3, "idempotency_key": str(uuid4()), "color": "浅蓝"}))
        source = checked_json(operator.post(draft_path + "/parameter-drafts", headers=operator_headers, json={
            "expected_version": 4, "idempotency_key": str(uuid4()), "field_name": "长度", "unit": "mm",
            "sku_ids": [sku["id"]], "raw_value": "约 10", "normalized_value": "10",
            "source_type": "manual", "source_ref": "样品记录"}), 201)["parameter_draft"]
        impact = checked_json(owner.get(item + "/impact?expected_version=5"))
        assert impact["parameter_draft_ids"] == [source["id"]] and not impact["can_disable"]
        checked_json(owner.post(draft_path + "/cancel", headers=headers, json={"expected_version": 5}))
        assert checked_json(operator.get("/api/me/tasks?view=history"))["total"] == 1
        assert [p["id"] for p in checked_json(owner.get("/api/projects"))["projects"]] == [project["id"]]
        checked_json(owner.delete(draft_path + "/members/" + active["id"], headers=headers))
        assert checked_json(operator.get("/api/me/tasks?view=history"))["total"] == 0
        target_id = str(uuid4())
        review = checked_json(operator.post(f"/api/projects/{project['id']}/approvals", headers=operator_headers,
                                            json={"approval_type": "operator_review", "target_type": "asset",
                                                  "target_id": target_id, "target_version": 1}), 201)
        checked_json(owner.post(f"/api/projects/{project['id']}/approvals", headers=headers, json={
            "approval_type": "owner_adoption", "target_type": "asset", "target_id": target_id,
            "target_version": 1, "source_approval_id": review["approval"]["id"], "decision": "approved",
        }), 201)
        authorization = checked_json(owner.post(f"/api/projects/{project['id']}/authorizations", headers=headers, json={
            "provider_id": "fixture-provider", "model": "fixture-model", "modality": "image",
            "operation": "generate", "size": "1024x1024", "quality": "low", "max_calls": 2,
            "max_images": 2, "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }), 201)["authorization"]
        store = Store()
        version = store.execution_authorization(authorization["id"])[0]["provider_version_id"]
        assert version and checked_json(owner.get("/api/models"))["providers"][0]["version"] == 1
        job, created = store.create_job({
            "provider_version_id": version,
            "project_id": project["id"], "project_id_uuid": project["id"],
            "authorization_id": str(authorization["id"]), "provider_id": "fixture-provider",
            "model": "fixture-model", "modality": "image", "operation": "generate",
            "prompt": "synthetic", "size": "1024x1024", "quality": "low", "count": 1,
        }, str(uuid4()), "permission-authorization")
        assert created and store.claim("permission-worker")["id"] == job["id"]
        assert store.consume_execution_authorization(job["id"], "permission-worker")[0]
        checked_json(owner.post(f"/api/projects/{project['id']}/authorizations/{authorization['id']}/revoke",
                                headers=headers, json={}), 200)
        assert store.consume_execution_authorization(job["id"], "permission-worker") == (False, "authorization_invalid")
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


def check_provider_receipts():
    store = Store()
    worker = "fixture-worker"
    remote_id = "fixture-remote-job"
    job, created = store.create_job({"project_id": "fixture"}, str(uuid4()), "fixture-payload")
    job_id = job["id"]
    assert created and store.claim(worker)["id"] == job_id
    store.prepare_job_submission(job_id, worker)
    dispatch_id = store.begin_job_dispatch(job_id, worker)
    with store.dispatch_handoff(job_id, worker, dispatch_id) as enter_adapter:
        enter_adapter()
    store.record_submission_receipt(job_id, dispatch_id, "pending", remote_id, {"images": 1})
    job = store.job(job_id)
    assert job["dispatch_receipt_status"] == "pending"
    assert job["remote_id"] == remote_id and job["remote_pollable"] and job["usage"] == {"images": 1}

    assert store.update_job(job_id, "waiting", worker_id=worker)
    with store.database() as connection, connection.cursor() as cursor:
        cursor.execute("UPDATE generation_jobs SET lease_until=now() WHERE id=%s", (job_id,))
    assert store.claim(worker)["id"] == job_id
    poll_id = store.begin_job_poll(job_id, worker, remote_id)
    store.record_poll_receipt(job_id, poll_id, "succeeded", {"images": 1})
    assert store.update_job(job_id, "succeeded", worker_id=worker)

    with store.database() as connection, connection.cursor() as cursor:
        cursor.execute("""
            SELECT id::text, kind, receipt_status, attempt_no, handed_off_at IS NOT NULL
            FROM generation_provider_attempts WHERE job_id=%s ORDER BY kind
        """, (job_id,))
        assert cursor.fetchall() == [(poll_id, "poll", "succeeded", 2, False),
                                     (dispatch_id, "submit", "pending", 1, True)]
        cursor.execute("""
            SELECT action FROM events WHERE object_id=%s AND action IN ('submitted', 'responded') ORDER BY id
        """, (job_id,))
        assert cursor.fetchall() == [("submitted",), ("responded",), ("responded",)]

    denied, _ = store.create_job({"project_id": "fixture"}, str(uuid4()), "fixture-denial")
    denied_id = denied["id"]
    assert store.claim(worker)["id"] == denied_id
    dispatch_id = store.begin_job_dispatch(denied_id, worker)
    store.deny_job_submission(denied_id, worker, reservation=None)
    assert store.job(denied_id)["status"] == "failed"
    with store.database() as connection, connection.cursor() as cursor:
        cursor.execute("UPDATE generation_provider_attempts SET denial_retry_at=now() WHERE id=%s", (dispatch_id,))
        cursor.execute("""
            SELECT denial_code, denied_authorization_id, denied_image_count, handed_off_at, denial_retry_at=now()
            FROM generation_provider_attempts WHERE id=%s
        """, (dispatch_id,))
        assert cursor.fetchone() == ("authorization_invalid", None, None, None, True)


def check_asset_intent(private):
    store = Store()
    asset_id = str(uuid4())
    object_key = f"qa/{asset_id}.txt"
    content = b"synthetic asset pending reconciliation\n"
    mime = "text/plain"
    with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": f"{private}-missing"}):
        try:
            store.save_asset(asset_id, object_key, mime, content)
        except StorageUnavailable:
            pass
        else:
            raise AssertionError("Expected the initial asset write to fail")

    with (
        patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": private}),
        closing(store.s3()) as s3,
    ):
        assert store.asset(asset_id) is None
        with store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT check_after FROM generation_asset_intents WHERE id=%s", (asset_id,))
            original_check, = cursor.fetchone()

        store.reconcile_asset_intent()
        with store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT check_after FROM generation_asset_intents WHERE id=%s", (asset_id,))
            next_check, = cursor.fetchone()
            assert next_check > original_check
            cursor.execute("UPDATE generation_asset_intents SET check_after=now() WHERE id=%s", (asset_id,))

        # Model a completed object write whose asset transaction did not commit.
        s3.put_object(Bucket=private, Key=object_key, Body=content, ContentType=mime)
        store.reconcile_asset_intent()
        asset = store.asset(asset_id)
        assert (asset["storage_location"], asset["object_key"]) == ("private", object_key)
        assert store.read_asset(asset) == content
        with store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM generation_asset_intents WHERE id=%s", (asset_id,))
            assert cursor.fetchone() is None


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
    endpoint = urlsplit(os.environ.get("MINIO_ENDPOINT", ""))
    if not (__debug__ and os.environ.get("JD_QA_ROOT") and os.environ.get("PGHOST") == LOOPBACK
            and os.environ.get("PGDATABASE") == DATABASE and os.environ.get("PGUSER") == RUNTIME_ROLE
            and endpoint.scheme == "http" and endpoint.port and endpoint.netloc == f"{LOOPBACK}:{endpoint.port}"
            and os.environ.get("JD_QA_PRIVATE_BUCKET")):
        raise RuntimeError("Run through local_services.py --deployment-roles with S3Proxy and assertions enabled")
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
    deny("DELETE FROM project_skus WHERE false")
    deny("UPDATE parameter_drafts SET unit='mm' WHERE false")
    deny("DELETE FROM parameter_draft_skus WHERE false")
    deny("UPDATE product_write_receipts SET result='{}' WHERE false")
    deny("SELECT * FROM audit_events")
    deny("UPDATE provider_config_versions SET version=version")
    deny("DELETE FROM provider_config_versions")
    deny("SELECT setval('event_ids', 1)")
    with patch.dict(os.environ, recovery_env, clear=True):
        verify_role(RECOVERY_ROLE, can_create=False)
        deny("SELECT action FROM events")
        deny("SELECT * FROM generation_jobs")
        deny("SELECT * FROM parameter_drafts")
        deny("SELECT id FROM generation_provider_attempts")
        deny("SELECT id FROM generation_asset_intents")
        deny("UPDATE users SET role = role WHERE false")

    check_provider_receipts()
    check_asset_intent(os.environ["JD_QA_PRIVATE_BUCKET"])
    deny("DELETE FROM generation_provider_attempts WHERE false")
    deny("UPDATE generation_asset_intents SET content_digest = content_digest WHERE false")
    check_accounts(recovery_env)
    check_heartbeat()
    with patch.dict(os.environ, migration_env, clear=True), Store().database() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT database_role, reason FROM owner_recoveries")
            assert cursor.fetchall() == [(RECOVERY_ROLE, "forgotten_password")]
    print("Restricted PostgreSQL grants passed for provider receipts, asset reconciliation, accounts, "
          "audit, owner recovery and heartbeat.")


if __name__ == "__main__":
    main()
