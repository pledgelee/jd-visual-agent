"""T-03 permission and execution authorization seams."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
import psycopg2
from psycopg2 import sql
from psycopg2.extras import Json

from backend.app import create_app
from backend.migrations import migrate
from backend.providers.base import ModelInfo
from backend.providers.registry import ProviderRegistry
from backend.settings import ProviderConfig
from backend.store import StorageUnavailable, Store
from backend.worker import Worker
from scripts.testing.t31_provider import RecordingProvider, image_bytes


SITE = "https://permissions.example.test"
OWNER_PASSWORD = "owner-password"
PROVIDER = ProviderConfig("permissions-fixture", "Fixture", "https://permissions.invalid",
                          "permissions_fixture", "UNUSED_FIXTURE_KEY", terms_status="verified")


class PermissionProvider(RecordingProvider):
    # Exercise the paid authorization branch using an adapter with no network I/O.
    simulation_only = False

    def list_models(self):
        return [ModelInfo(PROVIDER.id, "approved-model", "image", ["generate", "edit"], ["1024x1024"], ["low"])]


@unittest.skipUnless(os.environ.get("JD_QA_ROOT"), "requires scripts/testing/local_services.py")
class ProjectApiFixture(unittest.TestCase):
    def setUp(self):
        self.schema = "permissions_" + uuid4().hex
        self.env = patch.dict(os.environ, {
            "PGHOST": "127.0.0.1", "PGHOSTADDR": "127.0.0.1", "PGSSLMODE": "disable",
            "PGGSSENCMODE": "disable", "PGOPTIONS": f"-c search_path={self.schema}",
            "JD_RUNTIME_MODE": "server", "JD_PUBLIC_ORIGIN": SITE,
            "JD_HEALTH_TOKEN": secrets.token_hex(), "JD_SETUP_CODE": secrets.token_hex(24),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = Store()
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
            migrate(cursor)
        self.addCleanup(self.drop_schema)
        self.owner = self.new_client()
        setup = {
            "username": "owner", "display_name": "店主", "store_name": "测试店",
            "password": OWNER_PASSWORD, "setup_code": os.environ["JD_SETUP_CODE"],
        }
        self.assertEqual(self.owner.post("/api/setup", json=setup).status_code, 200)
        self.login(self.owner, "owner", OWNER_PASSWORD)

    def drop_schema(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

    def new_client(self):
        client = TestClient(create_app(), base_url=SITE, headers={"Origin": SITE})
        self.addCleanup(client.close)
        setup = client.get("/api/setup")
        client.headers["X-JD-Session"] = setup.json()["csrf_token"]
        return client

    @staticmethod
    def login(client, username, password):
        response = client.post("/api/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        client.headers["X-JD-Session"] = response.json()["csrf_token"]
        return response

    def operator(self, username="operator"):
        token = secrets.token_hex(32)
        response = self.owner.post("/api/members", json={"username": username, "display_name": "运营", "token": token})
        self.assertEqual(response.status_code, 200, response.text)
        client = self.new_client()
        self.assertEqual(client.post("/api/invitations/accept", json={"token": token, "password": "operator-password"}).status_code, 200)
        self.login(client, username, "operator-password")
        return client, response.json()["member"]["id"]

    def project(self, name="项目一"):
        response = self.owner.post("/api/projects", json={"name": name})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["project"]["id"]


class PermissionApiTests(ProjectApiFixture):
    def setUp(self):
        self.enterContext(patch.dict("backend.providers.registry.ADAPTERS", {PROVIDER.adapter: PermissionProvider}))
        self.enterContext(patch("backend.app.load_providers", return_value=[PROVIDER]))
        super().setUp()

    def generation(self):
        directory = tempfile.TemporaryDirectory(dir=os.environ["JD_QA_ROOT"])
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        provider = PermissionProvider(PROVIDER)
        provider.log = root / "provider-events.jsonl"
        self.enterContext(patch.dict("backend.providers.registry.ADAPTERS", {PROVIDER.adapter: lambda _: provider}))
        self.enterContext(patch("backend.app.load_providers", return_value=[PROVIDER]))
        self.enterContext(patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": os.environ["JD_QA_PRIVATE_BUCKET"]}))
        return Worker(self.store, ProviderRegistry([PROVIDER]), root), provider

    @staticmethod
    def grant_input(*, operation="generate", scope=None):
        return {
            "provider_id": PROVIDER.id, "model": "approved-model", "modality": "image", "operation": operation,
            "size": "1024x1024", "quality": "low", "max_calls": 20, "max_images": 20,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), "scope": scope or {},
        }

    def grant(self, project, *, operation="generate", scope=None, **overrides):
        response = self.owner.post(f"/api/projects/{project}/authorizations", json=self.grant_input(
            operation=operation, scope=scope,
        ) | overrides)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["authorization"]["id"]

    def set_stored_scope(self, authorization, scope):
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE execution_authorizations SET scope=%s WHERE id=%s", (Json(scope), authorization))

    @staticmethod
    def job_input(project, authorization, **overrides):
        return {"project_id": project, "authorization_id": authorization, "provider_id": PROVIDER.id,
                "model": "approved-model", "modality": "image", "operation": "generate",
                "prompt": "synthetic", "size": "1024x1024", "quality": "low", "count": 1, **overrides}

    def queue(self, payload, project):
        version = self.store.execution_authorization(payload["authorization_id"])[0]["provider_version_id"]
        return self.store.create_job({
            "provider_version_id": version, "provider_version": 1,
            "model_snapshot": vars(PermissionProvider(PROVIDER).list_models()[0]),
            **payload, "project_id_uuid": project, "provider_base_url": PROVIDER.base_url, "adapter": PROVIDER.adapter,
        }, str(uuid4()), "fixture")[0]

    def test_formal_job_events_record_handoff_receipt_and_quota_with_current_membership(self):
        worker, provider = self.generation()
        operator, operator_id = self.operator()
        outsider, _ = self.operator("outsider")
        project = self.project()
        membership_url = f"/api/projects/{project}/members"
        added = self.owner.post(membership_url, json={"user_id": operator_id})
        self.assertEqual(added.status_code, 201, added.text)
        grant = self.grant(project)

        def events(client, job_id, request_id):
            return client.get(f"/api/jobs/{job_id}/events", params={"request_id": request_id})

        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                created = operator.post("/api/jobs", json=self.job_input(
                    project, grant, idempotency_key=str(uuid4()), prompt="synthetic-private-prompt",
                ))
                self.assertEqual(created.status_code, 202, created.text)
                job_id, request_id = created.json()["job"]["id"], created.headers["X-Request-ID"]
                initial = events(operator, job_id, request_id)
                self.assertEqual(initial.status_code, 200, initial.text)
                self.assertEqual([row["action"] for row in initial.json()["items"]], ["created"])
                self.assertEqual(events(outsider, job_id, request_id).status_code, 403)

                def submit(request, reference):
                    provider.record("submit", request.model)
                    inside = events(self.owner, job_id, request_id).json()["items"]
                    self.assertEqual((inside[0]["action"], inside[0]["attempt_no"]), ("submitted", 1))
                    if timeout:
                        raise httpx.ReadTimeout("synthetic-private-transport-detail")
                    result = provider.success("synthetic-private-receipt")
                    result.usage.update(input_tokens=12, output_tokens=True, raw="synthetic-private-usage")
                    return result

                with patch.object(provider, "submit", side_effect=submit) as call:
                    self.assertTrue(worker.run_once())
                    self.assertFalse(worker.run_once())
                    call.assert_called_once()
                history = events(operator, job_id, request_id)
                self.assertEqual(history.status_code, 200, history.text)
                rows = list(reversed(history.json()["items"]))
                self.assertEqual([row["action"] for row in rows], [
                    "created", "claimed", "prepared", "submitted",
                    *(["status_changed"] if timeout else ["responded", "saved"]),
                ])
                self.assertTrue(all(row["actor_id"] == operator_id and row["project_id"] == project for row in rows))
                self.assertEqual(rows[-1]["attempt_no"], 1)
                self.assertEqual(rows[-1]["usage"], {} if timeout else {"input_tokens": 12, "image_count": 1})
                self.assertEqual(rows[-1]["result"], "uncertain" if timeout else "succeeded")
                self.assertEqual(rows[-1]["error_code"], "provider_timeout" if timeout else None)
                self.assertNotIn("synthetic-private", history.text)
                audit = self.owner.get("/api/audit-events", params={"request_id": request_id}).json()["items"]
                self.assertEqual([(row["action"], row["object_type"], row["object_id"], row["actor_id"], row["usage"])
                                  for row in audit], [("quota_consumed", "budget_authorization", grant, operator_id,
                                                   {"image_count": 1})])

        removed = self.owner.delete(f"{membership_url}/{operator_id}")
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(events(operator, job_id, request_id).status_code, 403)
        restored = self.owner.post(membership_url, json={"user_id": operator_id})
        repeated = self.owner.post(membership_url, json={"user_id": operator_id})
        self.assertEqual(events(operator, job_id, request_id).status_code, 200)
        for response, action in ((added, "project_member_added"), (removed, "project_member_removed"),
                                 (restored, "project_member_restored"), (repeated, None)):
            audit = self.owner.get("/api/audit-events", params={"request_id": response.headers["X-Request-ID"]})
            self.assertEqual([(row["action"], row["project_id"], row["object_type"], row["object_id"])
                              for row in audit.json()["items"]], [] if action is None else [
                                  (action, project, "user", operator_id),
                              ])

    def test_health_errors_are_scoped_to_the_requesting_owner(self):
        self.enterContext(patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": os.environ["JD_QA_PRIVATE_BUCKET"]}))
        operator, _ = self.operator()
        # This fixture has a healthy database and storage, with no heartbeat.
        self.assertEqual(operator.get("/api/system/health").status_code, 403)
        self.assertEqual(operator.get("/api/system/errors").status_code, 403)
        with self.assertLogs("jdvisual.web", level="WARNING") as logs:
            owner_health = self.owner.get("/api/system/health")
        self.assertEqual(owner_health.status_code, 503, owner_health.text)
        request_id = owner_health.headers["X-Request-ID"]
        self.assertEqual(owner_health.json()["request_id"], request_id)
        self.assertIn(request_id, logs.output[0])
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO events(kind, request_id, store_id, action, result, error_code)
                VALUES ('system_error', %s, %s, 'object_storage', 'failed', 'storage_unavailable')
            """, (request_id, str(uuid4())))
        for key in ("queue", "recent_job_error", "last_heartbeat_at", "worker_heartbeats"):
            self.assertNotIn(key, owner_health.json())
        errors = self.owner.get("/api/system/errors", params={"request_id": request_id}).json()["items"]
        self.assertEqual([(row["action"], row["error_code"]) for row in errors], [("worker", "worker_unavailable")])

        probe = self.new_client().get("/api/system/health", headers={
            "Authorization": "Bearer " + os.environ["JD_HEALTH_TOKEN"],
        })
        self.assertEqual(probe.status_code, 503, probe.text)
        self.assertIn("queue", probe.json())
        self.assertEqual(self.owner.get("/api/system/errors", params={
            "request_id": probe.headers["X-Request-ID"],
        }).json()["items"], [])

    def test_quota_audit_failure_rolls_back_and_retries_without_duplicate_evidence(self):
        self.generation()
        project = self.project()
        grant = self.grant(project)
        created = self.new_owner_client().post("/api/jobs", json=self.job_input(
            project, grant, idempotency_key=str(uuid4()),
        ))
        self.assertEqual(created.status_code, 202, created.text)
        job_id = created.json()["job"]["id"]
        request_id = created.headers["X-Request-ID"]
        self.store.claim("quota-worker")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION reject_quota_audit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'synthetic quota audit fault'; END $$;
                CREATE TRIGGER reject_quota_audit BEFORE INSERT ON audit_events
                FOR EACH ROW WHEN (NEW.action = 'quota_consumed') EXECUTE FUNCTION reject_quota_audit();
            """)
        with self.assertRaises(psycopg2.Error):
            self.store.consume_execution_authorization(job_id, "quota-worker")
        self.assertFalse(self.store.job(job_id)["authorization_consumed"])
        self.assertEqual(self.owner.get("/api/audit-events", params={"request_id": request_id}).json()["items"], [])
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT used_calls, used_images FROM execution_authorizations WHERE id=%s", (grant,))
            self.assertEqual(cursor.fetchone(), (0, 0))
            cursor.execute("DROP TRIGGER reject_quota_audit ON audit_events")
        for _ in range(2):
            self.assertEqual(self.store.consume_execution_authorization(job_id, "quota-worker"), (True, None))
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT used_calls, used_images FROM execution_authorizations WHERE id=%s", (grant,))
            self.assertEqual(cursor.fetchone(), (1, 1))
        audit = self.owner.get("/api/audit-events", params={"request_id": request_id}).json()["items"]
        self.assertEqual([row["action"] for row in audit], ["quota_consumed"])

    def test_job_operations_keep_lifecycle_origin_and_audit_the_acting_owner(self):
        worker, provider = self.generation()
        self.enterContext(patch.dict(os.environ, {"JD_GENERATION_DATA": str(worker.data_dir)}))
        owner = self.new_owner_client()
        operator, operator_id = self.operator()
        owner_id = owner.get("/api/auth/session").json()["user"]["id"]
        project = self.project()
        self.assertEqual(owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        grant = self.grant(project)

        def submit(project_id, authorization_id):
            response = operator.post("/api/jobs", json=self.job_input(
                project_id, authorization_id, idempotency_key=str(uuid4()),
            ))
            self.assertEqual(response.status_code, 202, response.text)
            return response.json()["job"]["id"], response.headers["X-Request-ID"]

        def check_operation(job_id, original_request, response, action):
            self.assertEqual(response.status_code, 200, response.text)
            operation = owner.get("/api/audit-events", params={"request_id": response.headers["X-Request-ID"]})
            self.assertEqual([(row["action"], row["object_id"], row["actor_id"]) for row in operation.json()["items"]],
                             [(action, job_id, owner_id)])
            history = operator.get(f"/api/jobs/{job_id}/events", params={"request_id": original_request})
            self.assertEqual(history.status_code, 200, history.text)
            self.assertTrue(all(row["actor_id"] == operator_id for row in history.json()["items"]))
            return history.json()["items"][0]

        job_id, original = submit(project, grant)
        cancelled = check_operation(job_id, original, owner.post(f"/api/jobs/{job_id}/cancel"), "job_cancelled")
        self.assertEqual((cancelled["action"], cancelled["result"]), ("status_changed", "cancelled"))

        job_id, original = submit(project, grant)
        with patch.object(self.store, "save_asset", side_effect=StorageUnavailable("synthetic outage")):
            self.assertTrue(worker.run_once())
        recovered = check_operation(job_id, original, owner.post(f"/api/jobs/{job_id}/recover"), "job_recovered")
        self.assertEqual((recovered["action"], recovered["result"], recovered["attempt_no"]), ("recovered", "queued", 1))
        self.assertTrue(worker.run_once())
        self.assertEqual(owner.get(f"/api/jobs/{job_id}").json()["status"], "succeeded")
        self.assertEqual(len(provider.log.read_text().splitlines()), 1)

        legacy, _ = self.store.create_job({"project_id": project}, str(uuid4()), "synthetic-legacy")
        self.assertEqual(owner.get(f"/api/jobs/{legacy['id']}/events").status_code, 403)

    def new_owner_client(self):
        owner = self.new_client()
        self.login(owner, "owner", OWNER_PASSWORD)
        return owner

    def test_project_job_history_pages_only_linked_jobs_and_rechecks_membership(self):
        project = self.project()
        url = "/api/projects/" + project
        member, uid = self.operator()
        self.assertEqual(member.get(url + "/jobs").status_code, 403)
        self.assertEqual(self.owner.post(url + "/members", json={"user_id": uid}).status_code, 201)
        payload = self.job_input(project, self.grant(project))
        ids = {self.queue(payload, project)["id"] for _ in range(21)}
        self.store.create_job({"project_id": project}, str(uuid4()), "legacy-same-text")
        other = self.project("其他项目")
        self.queue(self.job_input(other, self.grant(other)), other)
        self.assertEqual(self.owner.post(url + "/cancel", json={"expected_version": 2}).status_code, 200)
        for client in (member, self.owner):
            pages = [client.get(url + "/jobs", params={"page": i}).json() for i in (1, 2)]
            self.assertEqual([p["has_more"] for p in pages], [True, False])
            rows = pages[0]["jobs"] + pages[1]["jobs"]
            self.assertCountEqual([row["id"] for row in rows], ids)
            for row in rows:
                self.assertEqual(row["status"], "cancelled")
                self.assertFalse(row["can_recover"])
                self.assertNotIn("job.create", row["allowed_actions"])
                self.assertNotIn("request", row)
        self.assertEqual(self.owner.delete(url + "/members/" + uid).status_code, 200)
        self.assertEqual(member.get(url + "/jobs").status_code, 403)
        self.assertEqual(member.post(f"/api/jobs/{next(iter(ids))}/recover").status_code, 403)

    def test_cancel_project_preserves_dispatched_usage_and_recovery_but_stops_new_work(self):
        worker, provider = self.generation()
        self.enterContext(patch.dict(os.environ, {"JD_GENERATION_DATA": str(worker.data_dir)}))
        owner = self.new_owner_client()
        project = self.project()
        url = "/api/projects/" + project
        grant = self.grant(project)
        original = self.job_input(project, grant, idempotency_key=str(uuid4()))
        job = owner.post("/api/jobs", json=original).json()["job"]["id"]
        with patch.object(self.store, "save_asset", side_effect=StorageUnavailable("synthetic outage")):
            self.assertTrue(worker.run_once())
        self.assertEqual(self.store.job(job)["status"], "save_failed")
        queued = owner.post("/api/jobs", json={**original, "idempotency_key": str(uuid4())}).json()["job"]["id"]
        self.assertEqual(owner.post(url + "/cancel", json={"expected_version": 1}).status_code, 200)
        self.assertEqual(self.store.job(queued)["status"], "cancelled")
        jobs = owner.get(url + "/jobs").json()["jobs"]
        self.assertEqual([(j["id"], j["can_recover"]) for j in jobs], [(queued, False), (job, True)])
        self.assertIn("job.recover", jobs[1]["allowed_actions"])
        self.assertTrue(jobs[1]["has_events"])
        self.assertEqual(owner.get("/api/projects").json()["projects"], [])
        self.assertEqual(owner.get(url).json()["project"]["status"], "cancelled")
        self.assertEqual(owner.post(url + "/authorizations", json=self.grant_input()).status_code, 409)
        self.assertEqual(owner.post("/api/assets?project_id=" + project, content=image_bytes(),
                                    headers={"Content-Type": "image/png"}).status_code, 409)
        self.assertEqual(owner.post("/api/jobs", json={**original, "idempotency_key": str(uuid4())}).status_code, 409)
        self.assertFalse(owner.post("/api/jobs", json=original).json()["created"])
        self.assertEqual(owner.post(f"/api/jobs/{job}/recover").status_code, 200)
        self.assertTrue(worker.run_once())
        self.assertFalse(worker.run_once())
        self.assertEqual(self.store.job(job)["status"], "succeeded")
        recovered = owner.get(url + "/jobs").json()["jobs"][1]
        self.assertEqual(recovered["id"], job)
        self.assertFalse(recovered["can_recover"])
        self.assertEqual(len(recovered["assets"]), 1)
        self.assertCountEqual(recovered["assets"][0]["allowed_actions"], ["asset.read", "asset.download"])
        self.assertEqual(owner.get(recovered["assets"][0]["url"] + "?download=true").content, image_bytes())
        self.assertEqual(len(provider.log.read_text().splitlines()), 1)
        self.assertEqual(owner.get(url + "/authorizations").json()["authorizations"][0]["used_calls"], 1)

    def test_project_cancel_after_reservation_releases_quota_before_provider(self):
        worker, provider = self.generation()
        owner = self.new_owner_client()
        project = self.project()
        grant = self.grant(project)
        response = owner.post("/api/jobs", json=self.job_input(project, grant, idempotency_key=str(uuid4())))
        job = response.json()["job"]["id"]
        begin = self.store.begin_job_dispatch

        def cancel(*args):
            dispatch = begin(*args)
            self.assertEqual(owner.post(f"/api/projects/{project}/cancel", json={"expected_version": 1}).status_code, 200)
            return dispatch

        with patch.object(self.store, "begin_job_dispatch", side_effect=cancel):
            self.assertTrue(worker.run_once())
        self.assertFalse(provider.log.exists())
        self.assertFalse(self.store.job(job)["authorization_consumed"])
        self.assertEqual(owner.get(f"/api/projects/{project}/authorizations").json()["authorizations"][0]["used_calls"], 0)

    def test_cancellation_orders_against_provider_evidence_commit(self):
        worker, provider = self.generation()
        owner = self.new_owner_client()
        database = self.store.database
        handoff = self.store.dispatch_handoff
        for cancel_first in (True, False):
            project = self.project()
            grant = self.grant(project)
            job = owner.post("/api/jobs", json=self.job_input(
                project, grant, idempotency_key=str(uuid4()))).json()["job"]["id"]
            cancellations = []

            def cancel():
                cancellations.append(owner.post(f"/api/projects/{project}/cancel",
                                                 json={"expected_version": 1}).status_code)

            @contextmanager
            def evidence_connection():
                # The Worker holds the dispatch fence. A separate API transaction
                # commits immediately before or after the handoff evidence.
                with database() as connection:
                    if cancel_first:
                        cancel()
                    yield connection
                if not cancel_first:
                    cancel()

            @contextmanager
            def intercept(*args, **kwargs):
                with handoff(*args, **kwargs) as enter:
                    def submit():
                        with patch.object(self.store, "database", evidence_connection):
                            enter()
                    yield submit

            with patch.object(self.store, "dispatch_handoff", intercept):
                self.assertTrue(worker.run_once())
            self.assertEqual(cancellations, [200])
            with database() as connection, connection.cursor() as cursor:
                cursor.execute("""SELECT handed_off_at IS NOT NULL,denial_code IS NOT NULL
                    FROM generation_provider_attempts WHERE job_id=%s""", (job,))
                self.assertEqual(cursor.fetchone(), (not cancel_first, cancel_first))
            self.assertEqual(self.store.job(job)["status"], "failed" if cancel_first else "succeeded")
            self.assertEqual(self.store.job(job)["authorization_consumed"], not cancel_first)
            self.assertEqual(len(provider.log.read_text().splitlines()) if provider.log.exists() else 0,
                             0 if cancel_first else 1)

    def test_job_authorization_denials_are_audited_in_request_scope(self):
        _, provider = self.generation()
        project = self.project()
        other = self.project("项目二")
        grant = self.grant(project)
        foreign_grant = self.grant(other)
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        store_id = self.owner.get("/api/auth/session").json()["store"]["id"]

        for fields in ({}, {"authorization_id": str(uuid4())}, {"authorization_id": foreign_grant},
                       {"authorization_id": grant, "model": "unapproved-fixture-model"}):
            with self.subTest(fields=fields):
                key = str(uuid4())
                payload = self.job_input(project, None, prompt="private fixture prompt", idempotency_key=key)
                del payload["authorization_id"]
                response = operator.post("/api/jobs", json={**payload, **fields})
                self.assertEqual(response.status_code, 403, response.text)
                self.assertIsNone(self.store.job_by_request(key))
                request_id = response.headers["X-Request-ID"]
                with self.store.database() as connection, connection.cursor() as cursor:
                    cursor.execute("""
                        SELECT store_id, project_id, actor_id, object_type, object_id, action, result, error_code,
                               usage, object_version, attempt_no, charge_record_id
                        FROM audit_events WHERE request_id=%s
                    """, (request_id,))
                    self.assertEqual(cursor.fetchall(), [
                        (store_id, project, operator_id, "project", project, "permission_denied", "denied",
                         "authorization_invalid", {}, None, None, None),
                    ])
        self.assertFalse(provider.log.exists())

    def test_scoped_job_replays_only_for_same_actor_project_and_request(self):
        _, provider = self.generation()
        project = self.project()
        other = self.project("项目二")
        grant = self.grant(project)
        alternate_grant = self.grant(project)
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        payload = self.job_input(project.upper(), grant, idempotency_key=str(uuid4()))
        created = operator.post("/api/jobs", json=payload)
        self.assertEqual(created.status_code, 202, created.text)
        self.assertTrue(created.json()["created"])
        job_id = created.json()["job"]["id"]
        record = self.store.job(job_id)
        self.assertEqual((record["project_id_uuid"], record["requested_by"], record["authorization_id"]),
                         (project, operator_id, grant))

        replay_payload = {k: v for k, v in payload.items() if k not in ("count", "size", "quality", "modality", "operation")}
        replay_payload["project_id"] = project
        for initial_lookup in (record, None):
            with self.subTest(initial_lookup_found=initial_lookup is not None):
                with patch.object(Store, "job_by_request", return_value=initial_lookup):
                    replay = operator.post("/api/jobs", json=replay_payload)
                self.assertEqual(replay.status_code, 202, replay.text)
                self.assertEqual(replay.json(), {"created": False, "job": created.json()["job"]})

        for session, changes in (
            (operator, {"prompt": "changed prompt"}), (operator, {"model": "changed-model"}),
            (operator, {"project_id": other}), (operator, {"authorization_id": alternate_grant}),
            (self.owner, {}),
        ):
            with self.subTest(changes=changes, original_actor=session is operator):
                conflict = session.post("/api/jobs", json={**payload, **changes})
                self.assertEqual(conflict.status_code, 409, conflict.text)
                self.assertNotIn(job_id, conflict.text)
                self.assertNotIn("job", conflict.json())

        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE execution_authorizations SET expires_at=clock_timestamp() WHERE id=%s", (grant,))
        expired_replay = operator.post("/api/jobs", json=payload)
        self.assertEqual(expired_replay.status_code, 202, expired_replay.text)
        self.assertEqual(expired_replay.json(), {"created": False, "job": created.json()["job"]})
        fresh = operator.post("/api/jobs", json={**payload, "idempotency_key": str(uuid4())})
        self.assertEqual(fresh.status_code, 403, fresh.text)

        revoke = self.owner.post(f"/api/projects/{project}/authorizations/{grant}/revoke")
        self.assertEqual(revoke.status_code, 200)
        self.assertEqual(operator.post("/api/jobs", json=payload).json()["job"]["id"], job_id)
        self.assertEqual(self.owner.delete(f"/api/projects/{project}/members/{operator_id}").status_code, 200)
        denied = operator.post("/api/jobs", json=payload)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertNotIn(job_id, denied.text)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM generation_jobs")
            self.assertEqual(cursor.fetchone(), (1,))
        self.assertFalse(provider.log.exists())

    def test_authorization_list_is_scoped_to_active_project_membership(self):
        self.enterContext(patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": os.environ["JD_QA_PRIVATE_BUCKET"]}))
        project = self.project()
        other = self.project("项目二")
        operator, operator_id = self.operator()
        unrelated, unrelated_id = self.operator("unrelated")
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        url = f"/api/projects/{project}/authorizations"
        self.assertEqual(self.owner.get(url).json()["authorizations"], [])
        empty = operator.get(url)
        self.assertEqual(empty.status_code, 200, empty.text)
        self.assertEqual(empty.json(), {"authorizations": [], "allowed_actions": ["authorization.read"]})
        uploaded = self.owner.post(f"/api/assets?project_id={project}", content=image_bytes())
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        reference = uploaded.json()["id"]
        approved = self.grant(project, operation="edit", scope={
            "count": 2, "reference_asset_id": reference,
        })
        revoked = self.grant(project)
        expired = self.grant(project)
        exhausted = self.grant(project, scope={"count": 2})
        foreign = self.grant(other)
        self.assertEqual(self.owner.post(f"{url}/{revoked}/revoke").status_code, 200)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE execution_authorizations SET expires_at=clock_timestamp() WHERE id=%s", (expired,))
            cursor.execute("UPDATE execution_authorizations SET used_calls=1, used_images=19 WHERE id=%s", (exhausted,))

        response = self.owner.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["allowed_actions"], ["authorization.read", "approval.budget"])
        rows = response.json()["authorizations"]
        self.assertEqual([row["id"] for row in rows], [exhausted, expired, revoked, approved])
        self.assertEqual([row["status"] for row in rows], ["exhausted", "expired", "revoked", "approved"])
        self.assertEqual((rows[0]["used_calls"], rows[0]["used_images"]), (1, 19))
        self.assertEqual(rows[-1], {
            "id": approved, "project_id": project, "provider_id": PROVIDER.id, "model": "approved-model",
            "modality": "image", "operation": "edit", "size": "1024x1024", "quality": "low",
            "max_calls": 20, "used_calls": 0, "max_images": 20, "used_images": 0, "status": "approved",
            "expires_at": rows[-1]["expires_at"], "scope": {"count": 2, "reference_asset_id": reference},
        })
        self.assertIsNotNone(datetime.fromisoformat(rows[-1]["expires_at"]).tzinfo)
        self.assertNotIn(foreign, response.text)
        self.assertEqual(self.owner.get(f"/api/projects/{uuid4()}/authorizations").status_code, 404)
        self.assertIsNone(self.store.project_authorizations(store_id=str(uuid4()), project_id=project))
        self.assertEqual(self.new_client().get(url).status_code, 401)

        joined = operator.get(url)
        self.assertEqual(joined.status_code, 200, joined.text)
        self.assertEqual(joined.json(), {"authorizations": rows, "allowed_actions": ["authorization.read"]})
        owner_project = next(row for row in self.owner.get("/api/projects").json()["projects"] if row["id"] == project)
        self.assertTrue({"job.create", "job.cancel", "asset.upload", "authorization.read"} <= set(owner_project["allowed_actions"]))
        [operator_project] = operator.get("/api/projects").json()["projects"]
        self.assertEqual(operator_project["id"], project)
        self.assertIn("authorization.read", operator_project["allowed_actions"])
        self.assertNotIn("approval.budget", operator_project["allowed_actions"])
        self.assertEqual(operator_project["denial_reasons"], {
            "project.manage": "owner_required", "approval.budget": "owner_required",
        })
        session_actions = operator.get("/api/session").json()
        self.assertNotIn("authorization.read", session_actions["allowed_actions"])
        self.assertEqual(session_actions["denial_reasons"]["authorization.read"], "project_required")

        for client, actor_id, denied_project, hidden_grant in (
            (unrelated, unrelated_id, project, approved), (operator, operator_id, other, foreign),
        ):
            with self.subTest(actor=actor_id, project=denied_project):
                denial = client.get(f"/api/projects/{denied_project}/authorizations")
                self.assertNotIn(hidden_grant, denial.text)
                self.assert_project_denial(denial, denied_project, actor_id, "project_access_denied")

        self.assertEqual(self.owner.delete(f"/api/projects/{project}/members/{operator_id}").status_code, 200)
        self.assertEqual(operator.get(url).status_code, 403)

    def assert_project_denial(self, response, project, actor_id, error_code):
        self.assertEqual(response.status_code, 403, response.text)
        request_id = response.headers["X-Request-ID"]
        events = self.owner.get("/api/audit-events", params={"request_id": request_id})
        self.assertEqual(events.status_code, 200, events.text)
        [event] = events.json()["items"]
        self.assertEqual({key: value for key, value in event.items() if key not in {"id", "occurred_at"}}, {
            "kind": "audit", "request_id": request_id, "project_id": project, "actor_id": actor_id,
            "object_type": "project", "object_id": project, "action": "permission_denied", "result": "denied",
            "error_code": error_code, "usage": {}, "object_version": None, "attempt_no": None, "charge_record_id": None,
        })

    def test_project_operator_cannot_create_or_revoke_authorizations(self):
        project = self.project()
        grant = self.grant(project)
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        url = f"/api/projects/{project}/authorizations"

        denied = operator.post(url, json=self.grant_input(scope={"count": 1}))
        self.assert_project_denial(denied, project, operator_id, "access_denied")
        denied = operator.post(f"{url}/{grant}/revoke")
        self.assert_project_denial(denied, project, operator_id, "access_denied")

        response = self.owner.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([(row["id"], row["status"]) for row in response.json()["authorizations"]], [(grant, "approved")])

    def test_worker_denies_durable_job_outside_approved_scope(self):
        worker, provider = self.generation()
        project = self.project()
        other = self.project("项目二")
        authorization = self.grant(project)
        fixed_count_authorization = self.grant(project, scope={"count": 1})
        for job_project, overrides in (
            (other, {}),
            (project, {"model": "unapproved-model"}),
            (project, {"modality": "video"}),
            (project, {"operation": "edit"}),
            (project, {"size": "1536x1024"}),
            (project, {"quality": "high"}),
            (project, {"count": 5}),
        ):
            with self.subTest(project_matches=job_project == project, overrides=overrides):
                job = self.queue(self.job_input(job_project, authorization, **overrides), job_project)
                self.assertTrue(worker.run_once())
                self.assertFalse(provider.log.exists(), "out-of-scope job reached the provider")
                self.assertEqual(self.store.job(job["id"])["status"], "failed")
                self.assertFalse(self.store.job(job["id"])["authorization_consumed"])
        job = self.queue(self.job_input(project, fixed_count_authorization, count=2), project)
        self.assertTrue(worker.run_once())
        self.assertEqual(self.store.job(job["id"])["status"], "failed")
        self.assertFalse(provider.log.exists(), "job exceeded its approved image count")

    def test_project_edit_rejects_unscoped_and_foreign_private_references(self):
        worker, provider = self.generation()
        project = self.project()
        other = self.project("项目二")
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        for asset_project in (None, other, "missing"):
            with self.subTest(asset_project=asset_project):
                asset_id = str(uuid4())
                if asset_project != "missing":
                    self.store.save_asset(asset_id, f"qa/{asset_id}.png", "image/png", image_bytes(),
                                          project_id_uuid=asset_project, storage_location="private")
                scope = {"reference_asset_id": asset_id}
                url = f"/api/projects/{project}/authorizations"
                denied = self.owner.post(url, json=self.grant_input(operation="edit", scope=scope))
                self.assertEqual(denied.status_code, 422, denied.text)

                authorization = self.grant(project)
                with self.store.database() as connection, connection.cursor() as cursor:
                    cursor.execute("UPDATE execution_authorizations SET operation='edit', scope=%s WHERE id=%s",
                                   (Json(scope), authorization))
                listed = next(row for row in operator.get(url).json()["authorizations"] if row["id"] == authorization)
                self.assertEqual((listed["status"], listed["scope"]), ("invalid", {}))
                payload = self.job_input(project, authorization, operation="edit", reference_asset_id=asset_id)
                key = str(uuid4())
                response = operator.post("/api/jobs", json={**payload, "idempotency_key": key})
                self.assertEqual(response.status_code, 404, response.text)
                self.assertIsNone(self.store.job_by_request(key))
                self.assertFalse(worker.run_once())

                job = self.queue(payload, project)
                with patch.object(self.store, "read_asset", wraps=self.store.read_asset) as read_asset:
                    self.assertTrue(worker.run_once())
                    read_asset.assert_not_called()
                self.assertEqual(self.store.job(job["id"])["status"], "failed")
                self.assertFalse(provider.log.exists(), "out-of-project reference reached the provider")

    def test_worker_denies_unapproved_reference_in_same_project(self):
        worker, provider = self.generation()
        project = self.project()
        asset_id = str(uuid4())
        self.store.save_asset(asset_id, f"qa/{asset_id}.png", "image/png", image_bytes(),
                              project_id_uuid=project, storage_location="private")
        uploaded = self.owner.post(f"/api/assets?project_id={project}", content=image_bytes())
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        other_id = uploaded.json()["id"]
        authorization = self.grant(project, operation="edit", scope={"reference_asset_id": other_id})
        job = self.queue(self.job_input(project, authorization, operation="edit", reference_asset_id=asset_id), project)
        with patch.object(self.store, "read_asset", wraps=self.store.read_asset) as read_asset:
            self.assertTrue(worker.run_once())
            read_asset.assert_not_called()
        self.assertEqual(self.store.job(job["id"])["status"], "failed")
        self.assertFalse(provider.log.exists())

    def test_worker_denies_job_changed_between_reservation_and_handoff(self):
        worker, provider = self.generation()
        project = self.project()
        authorization = self.grant(project)
        job = self.queue(self.job_input(project, authorization), project)
        begin_dispatch = self.store.begin_job_dispatch

        def change_request(*args):
            dispatch_id = begin_dispatch(*args)
            with self.store.database() as connection, connection.cursor() as cursor:
                cursor.execute("UPDATE generation_jobs SET request=request || %s WHERE id=%s",
                               (Json({"count": 2}), job["id"]))
            return dispatch_id

        with patch.object(self.store, "begin_job_dispatch", side_effect=change_request):
            self.assertTrue(worker.run_once())
        self.assertFalse(provider.log.exists(), "a changed job reached the provider")
        self.assertEqual(self.store.job(job["id"])["status"], "failed")

    def test_worker_releases_quota_if_revoked_before_handoff(self):
        worker, provider = self.generation()
        project = self.project()
        authorization = self.grant(project)
        created = self.new_owner_client().post("/api/jobs", json=self.job_input(
            project, authorization, idempotency_key=str(uuid4()),
        ))
        self.assertEqual(created.status_code, 202, created.text)
        job = created.json()["job"]
        filters = {"request_id": created.headers["X-Request-ID"]}
        begin_dispatch = self.store.begin_job_dispatch

        def revoke_after_dispatch_intent(*args):
            dispatch_id = begin_dispatch(*args)
            response = self.owner.post(f"/api/projects/{project}/authorizations/{authorization}/revoke")
            self.assertEqual(response.status_code, 200, response.text)
            return dispatch_id

        with patch.object(self.store, "begin_job_dispatch", side_effect=revoke_after_dispatch_intent):
            self.assertTrue(worker.run_once())
        self.assertFalse(provider.log.exists(), "revoked job reached the provider")
        current = self.store.job(job["id"])
        self.assertEqual(current["status"], "failed")
        self.assertFalse(current["authorization_consumed"])
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT used_calls, used_images FROM execution_authorizations WHERE id=%s", (authorization,))
            self.assertEqual(cursor.fetchone(), (0, 0))
        audit = self.owner.get("/api/audit-events", params=filters).json()["items"]
        self.assertEqual([row["action"] for row in audit], ["authorization_denied", "quota_released", "quota_consumed"])
        self.assertEqual([(row["object_id"], row["usage"]) for row in audit[1:]],
                         [(authorization, {"image_count": 1})] * 2)
        actions = self.owner.get(f"/api/jobs/{job['id']}/events", params=filters).json()["items"]
        self.assertEqual([row["action"] for row in reversed(actions)], ["created", "claimed", "prepared", "status_changed"])

    def test_replacement_worker_retries_a_rolled_back_pre_provider_release(self):
        worker, provider = self.generation()
        project = self.project()
        authorization = self.grant(project)
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        created = operator.post("/api/jobs", json=self.job_input(
            project, authorization, idempotency_key=str(uuid4()),
        ))
        self.assertEqual(created.status_code, 202, created.text)
        job_id = created.json()["job"]["id"]
        filters = {"request_id": created.headers["X-Request-ID"]}
        begin_dispatch = self.store.begin_job_dispatch

        def revoke_after_dispatch_intent(*args):
            dispatch_id = begin_dispatch(*args)
            response = self.owner.post(f"/api/projects/{project}/authorizations/{authorization}/revoke")
            self.assertEqual(response.status_code, 200, response.text)
            return dispatch_id

        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION fail_quota_release() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'synthetic quota release audit fault'; END $$;
                CREATE TRIGGER fail_quota_release BEFORE INSERT ON audit_events
                FOR EACH ROW WHEN (NEW.action = 'quota_released') EXECUTE FUNCTION fail_quota_release();
            """)
        with patch.object(self.store, "begin_job_dispatch", side_effect=revoke_after_dispatch_intent):
            with self.assertRaises(psycopg2.errors.RaiseException):
                worker.run_once()
        old_job = self.store.job(job_id)
        self.assertEqual(old_job["status"], "running")
        self.assertTrue(old_job["authorization_consumed"])
        self.assertFalse(provider.log.exists())
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT used_calls, used_images FROM execution_authorizations WHERE id=%s", (authorization,))
            self.assertEqual(cursor.fetchone(), (1, 1))
            cursor.execute("UPDATE generation_jobs SET lease_until=now()-interval '1 second' WHERE id=%s", (job_id,))

        replacement = Worker(Store(), worker.registry, worker.data_dir)
        with self.assertLogs("jdvisual.store", level="ERROR") as diagnostics:
            self.assertFalse(replacement.run_once())
        self.assertIn(filters["request_id"], diagnostics.output[0])
        self.assertEqual(self.store.job(job_id)["status"], "running")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("DROP TRIGGER fail_quota_release ON audit_events")
            cursor.execute("UPDATE generation_jobs SET request=request || %s WHERE id=%s",
                           (Json({"count": 2}), job_id))
            cursor.execute("""
                UPDATE generation_provider_attempts SET denial_retry_at=clock_timestamp()-interval '1 second'
                WHERE job_id=%s
            """, (job_id,))
        for _ in range(2):
            self.assertFalse(replacement.run_once())
        final_job = self.store.job(job_id)
        self.assertEqual(final_job["status"], "failed")
        self.assertFalse(final_job["authorization_consumed"])
        self.assertEqual(final_job["dispatch_id"], old_job["dispatch_id"])
        self.assertFalse(provider.log.exists())
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT used_calls, used_images FROM execution_authorizations WHERE id=%s", (authorization,))
            self.assertEqual(cursor.fetchone(), (0, 0))

        audits = self.owner.get("/api/audit-events", params=filters).json()["items"]
        self.assertEqual([row["action"] for row in audits], ["authorization_denied", "quota_released", "quota_consumed"])
        denial, release = audits[:2]
        self.assertEqual((denial["object_id"], denial["error_code"]), (job_id, "authorization_invalid"))
        self.assertEqual((release["object_id"], release["usage"]), (authorization, {"image_count": 1}))
        rows = operator.get(f"/api/jobs/{job_id}/events", params=filters).json()["items"]
        self.assertEqual([row["action"] for row in rows], ["status_changed", "prepared", "claimed", "created"])
        self.assertEqual((rows[0]["result"], rows[0]["error_code"], rows[0]["attempt_no"]),
                         ("failed", "authorization_invalid", 1))
        self.assertTrue(all(row["actor_id"] == operator_id and row["request_id"] == filters["request_id"]
                            for row in [*rows, *audits]))

    def test_replacement_worker_keeps_historical_and_handed_off_attempts_uncertain(self):
        worker, provider = self.generation()
        owner = self.new_owner_client()
        project = self.project()
        authorization = self.grant(project)
        for historical in (True, False):
            with self.subTest(historical=historical):
                created = owner.post("/api/jobs", json=self.job_input(
                    project, authorization, idempotency_key=str(uuid4()),
                ))
                self.assertEqual(created.status_code, 202, created.text)
                job_id = created.json()["job"]["id"]
                filters = {"request_id": created.headers["X-Request-ID"]}
                self.assertEqual(self.store.claim(worker.id)["id"], job_id)
                self.assertEqual(self.store.consume_execution_authorization(job_id, worker.id), (True, None))
                dispatch_id = self.store.begin_job_dispatch(job_id, worker.id)
                if not historical:
                    with self.store.dispatch_handoff(job_id, worker.id, dispatch_id) as enter_adapter:
                        enter_adapter()
                with self.store.database() as connection, connection.cursor() as cursor:
                    if historical:
                        cursor.execute("UPDATE generation_provider_attempts SET attempt_no=NULL WHERE id=%s",
                                       (dispatch_id,))
                    cursor.execute("UPDATE generation_jobs SET lease_until=now()-interval '1 second' WHERE id=%s",
                                   (job_id,))
                replacement = Worker(Store(), worker.registry, worker.data_dir)
                self.assertFalse(replacement.run_once())
                final_job = self.store.job(job_id)
                self.assertEqual((final_job["status"], final_job["authorization_consumed"]), ("uncertain", True))
                audits = owner.get("/api/audit-events", params=filters).json()["items"]
                self.assertEqual([row["action"] for row in audits], ["quota_consumed"])
        self.assertFalse(provider.log.exists())

    def test_expired_denial_audit_fault_does_not_block_healthy_worker_jobs(self):
        worker, provider = self.generation()
        owner = self.new_owner_client()
        jobs = {}
        for label in ("A", "C"):
            project = self.project(label)
            authorization = self.grant(project)
            created = owner.post("/api/jobs", json=self.job_input(
                project, authorization, idempotency_key=str(uuid4()),
            ))
            self.assertEqual(created.status_code, 202, created.text)
            jobs[created.json()["job"]["id"]] = (project, authorization, created.headers["X-Request-ID"])
        job_a, job_c = jobs
        _, grant_a, request_a = jobs[job_a]
        _, grant_c, request_c = jobs[job_c]
        begin_dispatch = self.store.begin_job_dispatch

        def revoke_after_intent(job_id, worker_id):
            dispatch_id = begin_dispatch(job_id, worker_id)
            project, authorization, _ = jobs[job_id]
            response = owner.post(f"/api/projects/{project}/authorizations/{authorization}/revoke")
            self.assertEqual(response.status_code, 200, response.text)
            return dispatch_id

        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION fail_release() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'synthetic private audit fault'; END $$;
                CREATE TRIGGER fail_release BEFORE INSERT ON audit_events
                FOR EACH ROW WHEN (NEW.action='quota_released') EXECUTE FUNCTION fail_release();
            """)
        with patch.object(self.store, "begin_job_dispatch", side_effect=revoke_after_intent):
            for _ in jobs:
                with self.assertRaises(psycopg2.errors.RaiseException):
                    worker.run_once()
        self.assertFalse(provider.log.exists())

        project_b = self.project("B")
        grant_b = self.grant(project_b)
        created = owner.post("/api/jobs", json=self.job_input(project_b, grant_b, idempotency_key=str(uuid4())))
        self.assertEqual(created.status_code, 202, created.text)
        job_b = created.json()["job"]["id"]
        request_b = created.headers["X-Request-ID"]
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                DROP TRIGGER fail_release ON audit_events;
                CREATE CONSTRAINT TRIGGER fail_release AFTER INSERT ON audit_events
                DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW WHEN (NEW.action='quota_released' AND NEW.request_id=%s::uuid)
                EXECUTE FUNCTION fail_release();
                UPDATE generation_jobs SET lease_until=now()-interval '2 seconds' WHERE id=%s;
                UPDATE generation_jobs SET lease_until=now()-interval '1 second' WHERE id=%s;
            """, (request_a, job_a, job_c))

        with self.assertLogs("jdvisual.store", level="ERROR") as diagnostics:
            self.assertTrue(Worker(Store(), worker.registry, worker.data_dir).run_once())
            self.assertFalse(Worker(Store(), worker.registry, worker.data_dir).run_once())
        self.assertEqual(len(diagnostics.output), 1)
        self.assertIn(request_a, diagnostics.output[0])
        self.assertIn(job_a, diagnostics.output[0])
        self.assertNotIn("synthetic private audit fault", diagnostics.output[0])

        def audit_actions(request_id):
            result = owner.get("/api/audit-events", params={"request_id": request_id})
            self.assertEqual(result.status_code, 200, result.text)
            return [row["action"] for row in result.json()["items"]]

        for job_id, expected in ((job_a, "running"), (job_b, "succeeded"), (job_c, "failed")):
            response = owner.get(f"/api/jobs/{job_id}")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], expected)
        self.assertTrue(self.store.job(job_a)["authorization_consumed"])
        self.assertEqual(audit_actions(request_a), ["quota_consumed"])
        self.assertEqual(audit_actions(request_b), ["quota_consumed"])
        settled = ["authorization_denied", "quota_released", "quota_consumed"]
        self.assertEqual(audit_actions(request_c), settled)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT used_calls, used_images FROM execution_authorizations WHERE id=%s", (grant_a,))
            self.assertEqual(cursor.fetchone(), (1, 1))
            cursor.execute("SELECT used_calls, used_images FROM execution_authorizations WHERE id=%s", (grant_c,))
            self.assertEqual(cursor.fetchone(), (0, 0))
            cursor.execute("DROP TRIGGER fail_release ON audit_events")
            cursor.execute("""
                UPDATE generation_provider_attempts SET denial_retry_at=clock_timestamp()-interval '1 second'
                WHERE job_id=%s
            """, (job_a,))
        replacement = Worker(Store(), worker.registry, worker.data_dir)
        for _ in range(2):
            self.assertFalse(replacement.run_once())
        self.assertEqual(self.store.job(job_a)["status"], "failed")
        self.assertFalse(self.store.job(job_a)["authorization_consumed"])
        self.assertEqual(audit_actions(request_a), settled)
        self.assertEqual(audit_actions(request_c), settled)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT used_calls, used_images FROM execution_authorizations WHERE id=%s", (grant_a,))
            self.assertEqual(cursor.fetchone(), (0, 0))
        provider_events = [json.loads(line) for line in provider.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([entry["operation"] for entry in provider_events], ["submit"])

    def test_worker_releases_quota_when_reference_storage_fails_before_handoff(self):
        worker, provider = self.generation()
        owner = self.new_owner_client()
        project = self.project()
        uploaded = owner.post(f"/api/assets?project_id={project}", content=image_bytes())
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        reference = uploaded.json()["id"]
        authorization = self.grant(project, operation="edit", scope={"reference_asset_id": reference})
        created = owner.post("/api/jobs", json=self.job_input(
            project, authorization, operation="edit", reference_asset_id=reference, idempotency_key=str(uuid4()),
        ))
        self.assertEqual(created.status_code, 202, created.text)
        job_id = created.json()["job"]["id"]
        filters = {"request_id": created.headers["X-Request-ID"]}
        with patch.object(self.store, "read_asset", side_effect=StorageUnavailable("synthetic storage fault")):
            self.assertTrue(worker.run_once())
        self.assertFalse(provider.log.exists())
        job = self.store.job(job_id)
        self.assertEqual((job["status"], job["authorization_consumed"]), ("failed", False))
        audits = owner.get("/api/audit-events", params=filters).json()["items"]
        self.assertEqual([row["action"] for row in audits], ["quota_released", "quota_consumed"])
        rows = owner.get(f"/api/jobs/{job_id}/events", params=filters).json()["items"]
        self.assertEqual((rows[0]["result"], rows[0]["error_code"]), ("failed", "storage_unavailable"))
        self.assertNotIn("submitted", [row["action"] for row in rows])

    def test_worker_submits_authorized_same_project_reference_after_logout(self):
        worker, provider = self.generation()
        project = self.project()
        operator, operator_id = self.operator()
        response = self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id})
        self.assertEqual(response.status_code, 201, response.text)
        upload = operator.post(f"/api/assets?project_id={project}", content=image_bytes())
        self.assertEqual(upload.status_code, 201, upload.text)
        asset_id = upload.json()["id"]
        another_upload = self.owner.post(f"/api/assets?project_id={self.project('项目二')}", content=image_bytes())
        self.assertEqual(another_upload.status_code, 201, another_upload.text)
        self.assertNotEqual(asset_id, another_upload.json()["id"])
        retry = operator.post(f"/api/assets?project_id={project}", content=image_bytes())
        self.assertEqual(retry.status_code, 201, retry.text)
        self.assertEqual(retry.json()["id"], asset_id)
        scope = {"reference_asset_id": asset_id.upper(), "count": 1}
        url = f"/api/projects/{project}/authorizations"
        created = self.owner.post(url, json=self.grant_input(operation="edit", scope=scope))
        self.assertEqual(created.status_code, 201, created.text)
        approved = created.json()["authorization"]
        canonical = {"reference_asset_id": asset_id, "count": 1}
        self.assertEqual(approved["scope"], canonical)
        authorization = approved["id"]
        self.assertEqual(self.store.execution_authorization(authorization)[0]["scope"], canonical)
        # Simulate an older row persisted before UUID normalization at creation.
        self.set_stored_scope(authorization, scope)
        listed = operator.get(url).json()["authorizations"][0]
        self.assertEqual((listed["status"], listed["scope"]), ("approved", canonical))
        payload = self.job_input(project, authorization, operation="edit", reference_asset_id=asset_id.upper())
        response = operator.post("/api/jobs", json={**payload, "idempotency_key": str(uuid4())})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(self.owner.post("/api/auth/logout", json={}).status_code, 200)
        self.assertTrue(worker.run_once())
        self.assertEqual(len(provider.log.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(self.store.job(response.json()["job"]["id"])["status"], "succeeded")

    def test_authorization_scope_validation_and_historical_denials(self):
        worker, provider = self.generation()
        project = self.project()
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        url = f"/api/projects/{project}/authorizations"
        invalid_scopes = (
            {"count": "2"}, {"count": True}, {"count": 2.0}, {"count": 0}, {"count": 5}, {"count": None},
            {"reference_asset_id": str(uuid4())}, {"reference_asset_id": None}, {"unsupported": "private fixture value"},
        )
        for overrides in [
            *({"scope": scope} for scope in invalid_scopes),
            {"operation": "edit", "scope": {}},
            {"operation": "edit", "scope": {"reference_asset_id": "invalid"}},
            {"scope": {"count": 2}, "max_images": 1},
        ]:
            with self.subTest(overrides=overrides):
                self.assertEqual(self.owner.post(url, json=self.grant_input() | overrides).status_code, 422)
        self.assertEqual(self.owner.get(url).json()["authorizations"], [])

        authorization = self.grant(project, max_images=1)
        payload = self.job_input(project, authorization)
        for scope in (*invalid_scopes, {"count": 2}):
            with self.subTest(historical_scope=scope):
                self.set_stored_scope(authorization, scope)
                listed = operator.get(url).json()["authorizations"][0]
                self.assertEqual((listed["status"], listed["scope"]), ("invalid", {}))
                key = str(uuid4())
                self.assertEqual(operator.post("/api/jobs", json={**payload, "idempotency_key": key}).status_code, 403)
                self.assertIsNone(self.store.job_by_request(key))
                job = self.queue(payload, project)
                self.assertTrue(worker.run_once())
                current = self.store.job(job["id"])
                self.assertEqual((current["status"], current["authorization_consumed"]), ("failed", False))
        self.assertFalse(provider.log.exists())
        row = self.owner.get(url).json()["authorizations"][0]
        self.assertEqual((row["used_calls"], row["used_images"]), (0, 0))

    def test_project_membership_filters_objects_and_revoked_session_is_denied(self):
        project = self.project()
        other = self.project("项目二")
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        self.assertEqual([item["id"] for item in operator.get("/api/projects").json()["projects"]], [project])
        self.assertEqual(operator.get(f"/api/projects/{other}/approvals").status_code, 403)
        self.assertEqual(operator.get("/api/jobs").status_code, 200)
        self.assertEqual(operator.post("/api/auth/logout", json={}).status_code, 200)
        self.assertEqual(operator.get("/api/jobs").status_code, 401)

    def test_project_operator_can_read_uploaded_asset_and_created_job(self):
        self.generation()
        project = self.project()
        operator, operator_id = self.operator()
        membership = f"/api/projects/{project}/members"
        self.assertEqual(self.owner.post(membership, json={"user_id": operator_id}).status_code, 201)

        png = image_bytes()
        upload = operator.post(f"/api/assets?project_id={project}", content=png)
        self.assertEqual(upload.status_code, 201, upload.text)
        asset_url = upload.json()["url"]
        grant = self.grant(project)
        created = operator.post("/api/jobs", json=self.job_input(project, grant, idempotency_key=str(uuid4())))
        self.assertEqual(created.status_code, 202, created.text)
        job = created.json()["job"]
        job_url = f"/api/jobs/{job['id']}"

        with self.subTest(resource="asset"):
            preview = operator.get(asset_url)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(preview.headers["Content-Type"], "image/png")
            self.assertEqual(preview.content, png)
            download = operator.get(asset_url, params={"download": "true"})
            self.assertEqual(download.status_code, 200)
            self.assertTrue(download.headers["Content-Disposition"].startswith("attachment;"))
            self.assertEqual(download.content, png)

        with self.subTest(resource="job"):
            detail = operator.get(job_url)
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json(), job)

        self.assertEqual(self.owner.delete(f"{membership}/{operator_id}").status_code, 200)
        for url in (asset_url, job_url):
            with self.subTest(url=url):
                self.assertEqual(operator.get(url).status_code, 404)

    def test_review_and_owner_adoption_cannot_forge_actor_or_source(self):
        project = self.project()
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        self.generation()
        upload = operator.post(f"/api/assets?project_id={project}", content=image_bytes())
        self.assertEqual(upload.status_code, 201, upload.text)
        target = upload.json()["id"]
        review = operator.post(f"/api/projects/{project}/approvals", json={
            "approval_type": "operator_review", "target_type": "asset", "target_id": target,
            "target_version": 1, "idempotency_key": str(uuid4()),
        })
        self.assertEqual(review.status_code, 201, review.text)
        review_id = review.json()["approval"]["id"]
        adopted = self.owner.post(f"/api/projects/{project}/approvals", json={
            "approval_type": "owner_adoption", "target_type": "asset", "target_id": target,
            "idempotency_key": str(uuid4()),
            "target_version": 1, "source_approval_id": review_id, "decision": "approved",
        })
        self.assertEqual(adopted.status_code, 201, adopted.text)
        forged = self.owner.post(f"/api/projects/{project}/approvals", json={
            "approval_type": "owner_adoption", "target_type": "asset", "target_id": str(uuid4()),
            "idempotency_key": str(uuid4()),
            "target_version": 1, "source_approval_id": review_id, "decision": "approved",
        })
        self.assertEqual(forged.status_code, 409)
        self.assertEqual(operator.post(f"/api/projects/{project}/approvals", json={
            "approval_type": "fact_final", "target_type": "fact", "target_id": str(uuid4()),
            "target_version": 1, "decision": "approved",
        }).status_code, 403)
        rows = self.store.approvals(store_id=self.owner.get("/api/auth/session").json()["store"]["id"], project_id=project)
        self.assertEqual(len(rows), 2)

    def test_revoked_authorization_blocks_reusing_a_reservation_for_new_submission(self):
        project = self.project()
        owner_id = self.owner.get("/api/auth/session").json()["user"]["id"]
        store_id = self.owner.get("/api/auth/session").json()["store"]["id"]
        authorization = self.store.create_execution_authorization(
            store_id=store_id, project_id=project, approved_by=owner_id,
            values={"provider_id": "provider", "model": "model", "modality": "image", "operation": "generate",
                    "size": "1024x1024", "quality": "low", "max_calls": 2, "max_images": 2,
                    "expires_at": datetime.now(timezone.utc) + timedelta(hours=1), "scope": {}},
        )
        payload = {"project_id": project, "project_id_uuid": project, "authorization_id": str(authorization["id"]),
                   "provider_id": "provider", "model": "model", "modality": "image", "operation": "generate",
                   "prompt": "synthetic", "size": "1024x1024", "quality": "low", "count": 1}
        job, _ = self.store.create_job(payload, str(uuid4()), "auth-test")
        self.assertTrue(self.store.claim("worker-one"))
        self.assertTrue(self.store.consume_execution_authorization(job["id"], "worker-one")[0])
        self.assertTrue(self.store.revoke_execution_authorization(
            store_id=store_id, project_id=project, authorization_id=str(authorization["id"]),
        ))
        self.assertEqual(self.store.consume_execution_authorization(job["id"], "worker-one"),
                         (False, "authorization_invalid"))


if __name__ == "__main__":
    unittest.main()
