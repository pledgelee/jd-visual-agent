"""T-22 acceptance through the HTTPS application, Worker and isolated stores."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from backend.providers.base import ModelInfo, ProviderResult
from backend.providers.registry import ProviderRegistry
from backend.settings import ProviderConfig
from backend.worker import Worker
from scripts.testing.t31_provider import RecordingProvider
from test_permissions import ProjectApiFixture, OWNER_PASSWORD


class CatalogProvider(RecordingProvider):
    simulation_only = False
    calls = []

    def list_models(self):
        return [ModelInfo(self.config.id, "shared", "image", ["generate", "edit"],
                          ["1024x1024"], ["low", "high"], async_supported=True,
                          combinations=[dict(operation="generate", size="1024x1024", quality="low", max_count=1),
                                        dict(operation="edit", size="1024x1024", quality="high")])]

    def submit(self, request, reference=None):
        self.calls.append(("submit", self.config.base_url, self.config.api_key_env, request.model))
        return ProviderResult("pending", "original-remote")

    def poll(self, remote_id):
        self.calls.append(("poll", self.config.base_url, self.config.api_key_env, remote_id))
        return self.success(remote_id)


class CatalogApiTests(ProjectApiFixture):
    def setUp(self):
        self.config = ProviderConfig("one", "One", "https://one.invalid", "qa_catalog", "ONE_KEY",
                                     terms_status="verified")
        self.configs = [self.config]
        self.enterContext(patch.dict("backend.providers.registry.ADAPTERS", {"qa_catalog": CatalogProvider}))
        self.enterContext(patch("backend.app.load_providers", return_value=self.configs))
        self.enterContext(patch.dict(os.environ, {"ONE_KEY": "isolated-fixture-value",
                                                  "MINIO_PRIVATE_BUCKET": os.environ["JD_QA_PRIVATE_BUCKET"]}))
        CatalogProvider.calls.clear()
        super().setUp()
        self.project_id = self.project()
        self.grants = f"/api/projects/{self.project_id}/authorizations"
        self.scope = dict(provider_id="one", model="shared", modality="image", operation="generate",
                          size="1024x1024", quality="low")

    def grant(self, **fields):
        return self.owner.post(self.grants, json={
            **self.scope, "max_calls": 3, "max_images": 3,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), **fields,
        })

    def payload(self, grant, **fields):
        return dict(self.scope, project_id=self.project_id, authorization_id=grant, prompt="synthetic",
                    idempotency_key=str(uuid4()), **fields)

    def test_refresh_requires_owner_and_only_discloses_safe_status(self):
        path = "/api/providers/one/refresh-models"
        self.assertEqual(self.new_client().post(path).status_code, 401)
        operator, _ = self.operator()
        self.assertEqual(operator.post(path).status_code, 403)
        self.assertEqual(operator.get("/api/models?refresh=true").status_code, 403)
        self.assertEqual(self.owner.post(path, headers={"X-JD-Session": ""}).status_code, 403)
        self.assertEqual(self.owner.post("/api/providers/unknown/refresh-models").status_code, 404)
        refreshed = self.owner.post(path)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        directory = operator.get("/api/models")
        for response in (refreshed, directory):
            self.assertNotIn("isolated-fixture-value", response.text)
            self.assertNotIn("ONE_KEY", response.text)
            self.assertNotIn("one.invalid", response.text)
            [provider] = response.json()["providers"]
            self.assertEqual(provider["version"], 1)
            self.assertTrue(provider["credential_configured"])
            self.assertTrue(provider["last_success_at"])
        self.assertNotIn("provider.refresh", directory.json()["allowed_actions"])
        audits = self.owner.get("/api/audit-events", params={"object_type": "provider_config"})
        self.assertEqual([e["action"] for e in audits.json()["items"]], ["provider_config_activated"])
        self.assertEqual(CatalogProvider.calls, [])

    def test_illegal_pair_and_count_blocked_at_approval_api_and_dispatch(self):
        self.assertEqual(self.grant(quality="high").status_code, 422)
        self.assertEqual(self.grant(scope={"count": 2}).status_code, 422)
        grant = self.grant().json()["authorization"]["id"]
        response = self.owner.post("/api/jobs", json=self.payload(grant, count=2))
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.owner.post("/api/jobs", json=self.payload(grant, count=True)).status_code, 422)
        self.assertEqual(self.owner.post("/api/jobs", json=self.payload(grant, frame_rate=24)).status_code, 403)
        payload = self.payload(grant)
        created = self.owner.post("/api/jobs", json=payload)
        self.assertEqual(created.status_code, 202, created.text)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_jobs SET request=jsonb_set(request,'{count}','2')")
        worker = Worker(self.store, ProviderRegistry(self.configs), Path(os.environ["JD_QA_ROOT"]))
        self.assertTrue(worker.run_once())
        job = self.store.job(created.json()["job"]["id"])
        self.assertEqual((job["status"], job["authorization_consumed"]), ("failed", False))
        self.assertFalse(CatalogProvider.calls)

    def test_changed_endpoint_uses_original_submission_poll_and_cache_after_restart(self):
        grant = self.grant().json()["authorization"]["id"]
        payload = self.payload(grant)
        response = self.owner.post("/api/jobs", json=payload)
        self.assertEqual(response.status_code, 202, response.text)
        job_id = response.json()["job"]["id"]
        self.assertNotIn("ONE_KEY", response.text)
        self.assertNotIn("one.invalid", response.text)
        self.configs[:] = [replace(self.config, base_url="https://two.invalid", api_key_env="TWO_KEY")]
        owner = self.new_client()
        self.login(owner, "owner", OWNER_PASSWORD)
        path = "/api/providers/one/activate"
        self.assertTrue(owner.get("/api/models").json()["providers"][0]["pending"])
        self.assertEqual(self.operator()[0].post(path).status_code, 403)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE sessions SET verified_at=now()-interval '16 minutes'")
        self.assertEqual(owner.post(path).status_code, 403)
        self.assertEqual(owner.post("/api/auth/reauthenticate", json={"password": OWNER_PASSWORD}).status_code, 200)
        self.assertEqual(owner.post(path).status_code, 200)
        self.assertEqual(owner.post(path).json()["version"], 2)
        self.assertEqual(owner.get(self.grants).json()["authorizations"][0]["status"], "invalid")
        self.assertEqual(owner.post("/api/jobs", json=self.payload(grant)).status_code, 403)
        self.assertEqual(owner.post("/api/jobs", json=payload).json()["job"]["id"], job_id)
        self.assertEqual(owner.post("/api/jobs", json={**payload, "prompt": "changed"}).status_code, 409)
        root = Path(os.environ["JD_QA_ROOT"])
        self.assertTrue(Worker(self.store, ProviderRegistry(self.configs), root).run_once())
        self.assertEqual(self.store.job(job_id)["status"], "waiting")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_jobs SET lease_until=now() WHERE id=%s", (job_id,))
            cursor.execute("SELECT configuration FROM provider_config_versions ORDER BY version")
            versions = cursor.fetchall()
            self.assertEqual([row[0]["api_key_env"] for row in versions], ["ONE_KEY", "TWO_KEY"])
            self.assertNotIn("isolated-fixture-value", str(versions))
        with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": "qa-missing"}):
            self.assertTrue(Worker(self.store, ProviderRegistry([]), root).run_once())
        self.assertEqual(self.store.job(job_id)["status"], "save_failed")
        self.assertEqual(owner.post(f"/api/jobs/{job_id}/recover").status_code, 200)
        self.assertTrue(Worker(self.store, ProviderRegistry([]), root).run_once())
        self.assertEqual(self.store.job(job_id)["status"], "succeeded")
        self.assertEqual(len(self.store.assets(job_id)), 1)
        self.assertEqual(CatalogProvider.calls, [
            ("submit", "https://one.invalid", "ONE_KEY", "shared"),
            ("poll", "https://one.invalid", "ONE_KEY", "original-remote"),
        ])
        self.assertEqual(owner.get(self.grants).json()["authorizations"][0]["used_calls"], 1)

    def test_expired_terms_block_new_calls_and_queued_paid_handoff_without_charging(self):
        grant = self.grant().json()["authorization"]["id"]
        payload = self.payload(grant)
        job = self.owner.post("/api/jobs", json=payload).json()["job"]
        self.configs[:] = [replace(self.config, terms_valid_until="2025-01-01T00:00:00+00:00")]
        owner = self.new_client()
        self.login(owner, "owner", OWNER_PASSWORD)
        self.assertEqual(owner.post("/api/providers/one/activate").status_code, 200)
        self.assertEqual(owner.get("/api/models").json()["models"][0]["terms_status"], "expired")
        self.assertEqual(owner.post("/api/jobs", json=self.payload(grant)).status_code, 403)
        self.assertEqual(owner.post("/api/jobs", json=payload).json()["job"]["id"], job["id"])
        worker = Worker(self.store, ProviderRegistry([self.config]), Path(os.environ["JD_QA_ROOT"]))
        self.assertTrue(worker.run_once())
        self.assertFalse(CatalogProvider.calls)
        self.assertEqual(self.store.job(job["id"])["status"], "failed")
        self.assertEqual(owner.get(self.grants).json()["authorizations"][0]["used_calls"], 0)

    def test_terms_expiring_after_quota_reservation_release_both_counters(self):
        grant = self.grant().json()["authorization"]["id"]
        job = self.owner.post("/api/jobs", json=self.payload(grant)).json()["job"]
        self.configs[:] = [replace(self.config, terms_status="unverified")]
        owner = self.new_client()
        self.login(owner, "owner", OWNER_PASSWORD)
        begin = self.store.begin_job_dispatch

        def unverify_before_handoff(*args):
            dispatch = begin(*args)
            self.assertEqual(owner.post("/api/providers/one/activate").status_code, 200)
            return dispatch

        worker = Worker(self.store, ProviderRegistry([self.config]), Path(os.environ["JD_QA_ROOT"]))
        with patch.object(self.store, "begin_job_dispatch", side_effect=unverify_before_handoff):
            self.assertTrue(worker.run_once())
        self.assertEqual(self.store.job(job["id"])["status"], "failed")
        self.assertFalse(CatalogProvider.calls)
        [row] = owner.get(self.grants).json()["authorizations"]
        self.assertEqual((row["used_calls"], row["used_images"]), (0, 0))

    def test_original_term_deadline_is_checked_again_when_worker_starts(self):
        future = datetime.now(timezone.utc) + timedelta(hours=1)
        config = replace(self.config, terms_valid_until=future.isoformat())
        self.configs[:] = [config]
        self.owner = self.new_client()
        self.login(self.owner, "owner", OWNER_PASSWORD)
        grant = self.grant().json()["authorization"]["id"]
        job = self.owner.post("/api/jobs", json=self.payload(grant)).json()["job"]
        worker = Worker(self.store, ProviderRegistry(self.configs), Path(os.environ["JD_QA_ROOT"]))
        with patch("backend.settings.datetime", wraps=datetime) as clock:
            clock.now.return_value = future
            self.assertTrue(worker.run_once())
        self.assertFalse(CatalogProvider.calls)
        self.assertEqual(self.store.job(job["id"])["status"], "failed")
        self.assertEqual(self.owner.get(self.grants).json()["authorizations"][0]["used_calls"], 0)
