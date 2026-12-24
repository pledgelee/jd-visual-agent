"""Exercise the runtime and migration contracts on an explicitly started local PostgreSQL."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import httpx
import psycopg2
from psycopg2 import sql

from backend.app import create_app
from backend.migrations import MIGRATIONS, migrate
from backend.providers.base import ProviderError, ProviderResult
from backend.store import StorageUnavailable, Store
from backend.worker import Worker
from ops import start_generation
from scripts.testing.t31_provider import image_bytes, RecordingProvider


@contextmanager
def object_storage():
    objects = {}
    available = {"test-public", "test-private"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            self.send_response(200 if self.path[1:] in available else 404)
            self.end_headers()

        def do_PUT(self):
            content = self.rfile.read(int(self.headers["Content-Length"]))
            bucket = self.path.split("/")[1]
            if bucket in available:
                objects[self.path] = content
                self.send_response(200)
            else:
                self.send_response(403)
            self.end_headers()

        def do_GET(self):
            if self.path in objects:
                data = objects[self.path]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        with patch.dict(os.environ, {
            "MINIO_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
            "MINIO_BUCKET": "test-public",
            "MINIO_PRIVATE_BUCKET": "test-private",
            "MINIO_ACCESS_KEY": "isolated",
            "MINIO_SECRET_KEY": "isolated",
        }):
            try:
                yield objects, available
            finally:
                server.shutdown()
                thread.join()


@unittest.skipUnless(os.environ.get("JD_QA_ROOT"), "requires scripts/testing/local_services.py")
class RuntimeDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.schema = "t31_" + uuid.uuid4().hex
        if os.environ.get("PGHOST") != "127.0.0.1" or not all(
            os.environ.get(name) for name in ("PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD")
        ):
            self.fail("isolated loopback database configuration is required")
        environment = patch.dict(os.environ, {
            "PGHOST": "127.0.0.1",
            "PGHOSTADDR": "127.0.0.1",
            "PGSSLMODE": "disable",
            "PGGSSENCMODE": "disable",
            "PGOPTIONS": f"-c search_path={self.schema}",
            "JD_RUNTIME_MODE": "local",
            "JD_HEALTH_TOKEN": "isolated-ops-token",
            "MINIO_PRIVATE_BUCKET": "",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.store = Store()
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self.drop_schema)

    def drop_schema(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

    def recording_job(self, model):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        directory = tempfile.TemporaryDirectory(dir=os.environ["JD_QA_ROOT"])
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        config = SimpleNamespace(id="recording", base_url="https://recording.invalid", adapter="fixture")
        provider = RecordingProvider(config)
        provider.log = root / "provider-events.jsonl"
        registry = SimpleNamespace(configs={config.id: config}, providers={config.id: provider})
        job, _ = self.store.create_job({
            "project_id": "isolated", "provider_id": config.id, "provider_base_url": config.base_url,
            "adapter": config.adapter, "model": model, "modality": "image", "operation": "generate",
            "prompt": "fixture", "size": "1024x1024", "quality": "low", "count": 1,
        }, "recorded-request", "fingerprint")
        return job["id"], Worker(self.store, registry, root), provider

    def expire_lease(self, job_id):
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_jobs SET lease_until=now()-interval '1 second' WHERE id=%s", (job_id,))

    def test_fenced_worker_cannot_submit_after_preparing_a_request(self):
        job_id, worker, provider = self.recording_job("async")
        prepare = self.store.prepare_job_submission

        def fence_after_prepare(*args):
            prepare(*args)
            self.expire_lease(job_id)
            self.assertIsNone(self.store.claim("replacement"))

        with patch.object(self.store, "prepare_job_submission", side_effect=fence_after_prepare):
            self.assertTrue(worker.run_once())
        self.assertFalse(provider.log.exists(), "the fenced worker submitted to the provider")
        self.assertEqual(self.store.job(job_id)["status"], "uncertain")

    def test_worker_fenced_after_dispatch_commit_cannot_call_the_provider(self):
        job_id, worker, provider = self.recording_job("async")
        begin = self.store.begin_job_dispatch

        def fence_after_commit(*args):
            dispatch_id = begin(*args)
            self.expire_lease(job_id)
            self.assertIsNone(self.store.claim("replacement"))
            self.assertEqual(self.store.job(job_id)["status"], "uncertain")
            return dispatch_id

        with patch.object(self.store, "begin_job_dispatch", side_effect=fence_after_commit):
            self.assertTrue(worker.run_once())
        self.assertFalse(provider.log.exists(), "a fenced job reached the provider")

    def test_expired_lease_is_not_reclaimed_inside_the_dispatch_handoff(self):
        job_id, worker, provider = self.recording_job("async")
        submit = provider.submit

        def claim_during_submit(*args):
            self.expire_lease(job_id)
            self.assertIsNone(self.store.claim("replacement"))
            self.assertEqual(self.store.job(job_id)["claimed_by"], worker.id)
            return submit(*args)

        with patch.object(provider, "submit", side_effect=claim_during_submit):
            self.assertTrue(worker.run_once())
        claimed = self.store.claim("poller")
        self.assertIsNotNone(claimed)
        self.assertEqual((claimed["id"], claimed["remote_id"]), (job_id, "qa-remote-async"))
        self.assertEqual(len(provider.log.read_text().splitlines()), 1)

    def test_disconnected_handoff_cannot_call_the_provider(self):
        job_id, worker, provider = self.recording_job("async")
        handoff = self.store.dispatch_handoff

        @contextmanager
        def terminate_handoff(*args):
            with handoff(*args) as verify:
                with self.store.database() as connection, connection.cursor() as cursor:
                    cursor.execute("""
                        SELECT pg_terminate_backend(pid, 1000) FROM pg_locks
                        WHERE locktype='advisory' AND classid=18001832
                          AND objid::bigint=(hashtext(%s)::bigint & 4294967295)
                          AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) AND granted
                    """, (job_id,))
                    self.assertEqual(cursor.fetchall(), [(True,)])
                self.expire_lease(job_id)
                self.assertIsNone(self.store.claim("replacement"))
                self.assertEqual(self.store.job(job_id)["status"], "uncertain")
                yield verify

        with patch.object(self.store, "dispatch_handoff", side_effect=terminate_handoff):
            self.assertTrue(worker.run_once())
        self.assertFalse(provider.log.exists(), "provider was called after the advisory lock connection died")

    def test_late_submit_receipt_survives_lease_expiry(self):
        job_id, worker, provider = self.recording_job("async")
        receipt = self.store.record_submission_receipt

        def expire_before_receipt(*args):
            self.expire_lease(job_id)
            self.assertIsNone(self.store.claim("replacement"))
            self.assertEqual(self.store.job(job_id)["status"], "uncertain")
            return receipt(*args)

        with patch.object(self.store, "record_submission_receipt", side_effect=expire_before_receipt):
            self.assertTrue(worker.run_once())
        saved = self.store.job(job_id)
        self.assertEqual((saved["status"], saved["remote_id"], saved["usage"]),
                         ("uncertain", "qa-remote-async", {"accepted": 1}))
        client = TestClient(create_app())
        self.addCleanup(client.close)
        self.assertTrue(client.get(f"/api/jobs/{job_id}").json()["can_recover"])
        token = client.get("/api/session").json()["token"]
        recovery = client.post(f"/api/jobs/{job_id}/recover", headers={"X-JD-Session": token})
        self.assertEqual(recovery.json(), {"status": "queued", "action": "poll_existing_request"})
        cancel = client.post(f"/api/jobs/{job_id}/cancel", headers={"X-JD-Session": token})
        self.assertEqual(cancel.status_code, 409)
        claimed = self.store.claim("poller")
        self.assertEqual((claimed["id"], claimed["remote_id"]), (job_id, "qa-remote-async"))
        self.assertEqual([json.loads(line)["operation"] for line in provider.log.read_text().splitlines()], ["submit"])

    def test_recovered_cache_keeps_submission_and_response_audit_evidence(self):
        if not os.environ.get("JD_QA_PRIVATE_BUCKET"):
            self.skipTest("requires isolated S3Proxy")
        job_id, worker, provider = self.recording_job("sync")
        save_response = worker.save_response

        def interrupt_after_cache(*args):
            save_response(*args)
            raise SystemExit("simulated process interruption after response cache publication")

        with patch.object(worker, "save_response", side_effect=interrupt_after_cache), self.assertRaises(SystemExit):
            worker.run_once()
        self.expire_lease(job_id)
        self.assertIsNone(self.store.claim("replacement"))
        self.assertTrue(self.store.recover_job(job_id))
        with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": os.environ["JD_QA_PRIVATE_BUCKET"]}):
            Worker(self.store, worker.registry, worker.data_dir).run_once()
        self.assertEqual(self.store.job(job_id)["status"], "succeeded")
        self.assertEqual(len(self.store.assets(job_id)), 1)
        self.assertEqual(len(provider.log.read_text().splitlines()), 1)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT action FROM events WHERE object_id=%s ORDER BY id", (job_id,))
            phases = [row[0] for row in cursor]
        self.assertEqual([phase for phase in phases if phase in ("submitted", "responded", "saved")],
                         ["submitted", "responded", "saved"])

    def test_receipt_commit_failure_can_be_reconciled_from_the_response_cache(self):
        private = os.environ.get("JD_QA_PRIVATE_BUCKET")
        if not private:
            self.skipTest("requires isolated S3Proxy")
        job_id, worker, provider = self.recording_job("sync")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION reject_receipt_commit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'fixture rejects receipt commit' USING ERRCODE='23514'; END; $$;
                CREATE CONSTRAINT TRIGGER reject_receipt_commit AFTER UPDATE ON generation_jobs
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                    WHEN (OLD.dispatch_receipt_status IS NULL AND NEW.dispatch_receipt_status IS NOT NULL)
                    EXECUTE FUNCTION reject_receipt_commit();
            """)
        with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": private}):
            worker.run_once()
            self.assertTrue(worker.response_path(job_id).is_file())
            self.assertEqual(self.store.job(job_id)["status"], "save_failed")
            self.assertEqual(self.store.assets(job_id), [])
            with self.store.database() as connection, connection.cursor() as cursor:
                cursor.execute("DROP TRIGGER reject_receipt_commit ON generation_jobs")
            self.assertTrue(self.store.recover_job(job_id))
            Worker(self.store, worker.registry, worker.data_dir).run_once()
        self.assertEqual(self.store.job(job_id)["status"], "succeeded")
        self.assertEqual(len(provider.log.read_text().splitlines()), 1)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT action FROM events WHERE object_id=%s AND action IN ('submitted','responded') ORDER BY id",
                           (job_id,))
            self.assertEqual(cursor.fetchall(), [("submitted",), ("responded",)])

    def test_migration_only_queues_legacy_inflight_rows_for_safe_polling(self):
        with tempfile.TemporaryDirectory() as directory:
            prior = Path(directory)
            for path in sorted(MIGRATIONS.glob("*.sql"))[:6]:
                (prior / path.name).write_bytes(path.read_bytes())
            with patch("backend.migrations.MIGRATIONS", prior):
                with self.store.database() as connection, connection.cursor() as cursor:
                    migrate(cursor)
        rows = [
            ("old-running-async", "running", "async-1", "async_vendor", False, "waiting"),
            ("old-waiting-async", "waiting", "async-2", "async_vendor", False, "waiting"),
            ("old-running-sync", "running", "request-3", "openai_images", False, "uncertain"),
            ("old-waiting-unknown", "waiting", None, "async_vendor", False, "uncertain"),
            ("old-save-failed", "save_failed", "request-4", "async_vendor", False, "uncertain"),
            ("old-recovery", "running", "async-5", "async_vendor", True, "uncertain"),
        ]
        with self.store.database() as connection, connection.cursor() as cursor:
            for job_id, status, remote_id, adapter, recover_only, _ in rows:
                cursor.execute("""
                    INSERT INTO generation_jobs(id, project_id, status, request, idempotency_key, fingerprint,
                                                remote_id, usage, claimed_by, lease_until, recover_only)
                    VALUES (%s, 'isolated', %s, jsonb_build_object('adapter', %s::text), %s, 'digest', %s,
                            '{"credits":7}', 'stopped-worker', now()+interval '5 minutes', %s)
                """, (job_id, status, adapter, job_id, remote_id, recover_only))
            migrate(cursor)
        for job_id, _, remote_id, _, _, expected in rows:
            with self.subTest(job_id=job_id):
                migrated = self.store.job(job_id)
                self.assertEqual((migrated["status"], migrated["remote_id"], migrated["usage"]),
                                 (expected, remote_id, {"credits": 7}))
                self.assertIsNone(migrated["claimed_by"])
                self.assertIsNone(migrated["lease_until"])
        client = TestClient(create_app(), raise_server_exceptions=False)
        self.addCleanup(client.close)
        response = client.get("/api/jobs")
        self.assertEqual(response.status_code, 200)
        original = next(job for job in response.json()["jobs"] if job["id"] == "old-running-sync")
        self.assertEqual((original["status"], original["can_recover"]), ("uncertain", False))

    def test_pending_receipt_remains_pollable_after_its_projection_commit_fails(self):
        if not os.environ.get("JD_QA_PRIVATE_BUCKET"):
            self.skipTest("requires isolated S3Proxy")
        job_id, worker, provider = self.recording_job("async")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION reject_pending_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'fixture rejects pending receipt projection' USING ERRCODE='23514'; END; $$;
                CREATE CONSTRAINT TRIGGER reject_pending_receipt AFTER UPDATE ON generation_jobs
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                    WHEN (OLD.dispatch_receipt_status IS NULL AND NEW.dispatch_receipt_status = 'pending')
                    EXECUTE FUNCTION reject_pending_receipt();
            """)
        worker.run_once()
        record = self.store.job(job_id)
        self.assertEqual(record["remote_id"], "qa-remote-async")
        self.assertTrue(record["remote_pollable"])
        self.assertFalse(worker.response_path(job_id).is_file())
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("DROP TRIGGER reject_pending_receipt ON generation_jobs")
        self.assertTrue(self.store.recover_job(job_id, from_cache=False))
        with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": os.environ["JD_QA_PRIVATE_BUCKET"]}):
            Worker(self.store, worker.registry, worker.data_dir).run_once()
        self.assertEqual(self.store.job(job_id)["status"], "succeeded")
        events = [json.loads(line) for line in provider.log.read_text().splitlines()]
        self.assertEqual([(event["operation"], event["subject"]) for event in events], [
            ("submit", "async"), ("poll", "qa-remote-async"),
        ])

    def test_late_pending_receipt_survives_primary_attempt_commit_failure(self):
        private = os.environ.get("JD_QA_PRIVATE_BUCKET")
        if not private:
            self.skipTest("requires isolated S3Proxy")
        job_id, worker, provider = self.recording_job("async")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION reject_attempt_commit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'fixture rejects attempt receipt' USING ERRCODE='23514'; END; $$;
                CREATE CONSTRAINT TRIGGER reject_attempt_commit AFTER UPDATE ON generation_provider_attempts
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                    WHEN (NEW.receipt_status IS NOT NULL) EXECUTE FUNCTION reject_attempt_commit();
            """)
        submit = provider.submit

        def return_after_expiry(*args):
            result = submit(*args)
            self.expire_lease(job_id)
            return result

        with patch.object(provider, "submit", side_effect=return_after_expiry):
            self.assertTrue(worker.run_once())
        saved = self.store.job(job_id)
        self.assertEqual((saved["remote_id"], saved["remote_pollable"]), ("qa-remote-async", True))
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("DROP TRIGGER reject_attempt_commit ON generation_provider_attempts")
        with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": private}):
            Worker(self.store, worker.registry, worker.data_dir).run_once()
        self.assertEqual(self.store.job(job_id)["status"], "succeeded")
        events = [json.loads(line) for line in provider.log.read_text().splitlines()]
        self.assertEqual([(event["operation"], event["subject"]) for event in events], [
            ("submit", "async"), ("poll", "qa-remote-async"),
        ])

    def test_poll_cache_recovery_reconciles_its_failed_receipt_commit(self):
        private = os.environ.get("JD_QA_PRIVATE_BUCKET")
        if not private:
            self.skipTest("requires isolated S3Proxy")
        job_id, worker, provider = self.recording_job("async")
        worker.run_once()
        self.expire_lease(job_id)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION reject_poll_commit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'fixture rejects poll receipt' USING ERRCODE='23514'; END; $$;
                CREATE CONSTRAINT TRIGGER reject_poll_commit AFTER UPDATE ON generation_provider_attempts
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                    WHEN (NEW.kind='poll' AND NEW.receipt_status IS NOT NULL) EXECUTE FUNCTION reject_poll_commit();
            """)
        worker.run_once()
        self.assertTrue(worker.response_path(job_id).is_file())
        self.assertEqual(self.store.job(job_id)["status"], "save_failed")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("DROP TRIGGER reject_poll_commit ON generation_provider_attempts")
        self.assertTrue(self.store.recover_job(job_id))
        with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": private}):
            Worker(self.store, worker.registry, worker.data_dir).run_once()
        self.assertEqual(self.store.job(job_id)["status"], "succeeded")
        self.assertEqual(len(provider.log.read_text().splitlines()), 2)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                SELECT action, count(*) FROM events WHERE object_id=%s AND action IN ('submitted','responded')
                GROUP BY action ORDER BY action
            """, (job_id,))
            self.assertEqual(cursor.fetchall(), [("responded", 2), ("submitted", 1)])

    def test_transient_poll_error_retries_original_remote_id_without_cache(self):
        if not os.environ.get("JD_QA_PRIVATE_BUCKET"):
            self.skipTest("requires isolated S3Proxy")
        job_id, worker, provider = self.recording_job("async")
        worker.run_once()
        self.expire_lease(job_id)

        def interrupted_poll(remote_id):
            provider.record("poll", remote_id)
            raise ProviderError("fixture polling connection dropped", uncertain=True)

        with patch.object(provider, "poll", side_effect=interrupted_poll):
            worker.run_once()
        self.assertFalse(worker.response_path(job_id).exists())
        self.assertEqual(self.store.job(job_id)["status"], "waiting")
        self.assertFalse(worker.run_once(), "poll retries must respect the waiting delay")
        self.expire_lease(job_id)
        with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": os.environ["JD_QA_PRIVATE_BUCKET"]}):
            Worker(self.store, worker.registry, worker.data_dir).run_once()
        self.assertEqual(self.store.job(job_id)["status"], "succeeded")
        events = [json.loads(line) for line in provider.log.read_text().splitlines()]
        self.assertEqual([(event["operation"], event["subject"]) for event in events], [
            ("submit", "async"), ("poll", "qa-remote-async"), ("poll", "qa-remote-async"),
        ])

    def test_late_poll_response_is_cached_without_advancing_the_new_workers_job(self):
        job_id, worker, provider = self.recording_job("async")
        worker.run_once()
        self.expire_lease(job_id)
        poll = provider.poll

        def finish_after_reclaim(remote_id):
            result = poll(remote_id)
            self.expire_lease(job_id)
            self.assertEqual(self.store.claim("replacement")["id"], job_id)
            return result

        with patch.object(provider, "poll", side_effect=finish_after_reclaim):
            worker.run_once()
        current = self.store.job(job_id)
        self.assertEqual((current["status"], current["claimed_by"]), ("running", "replacement"))
        self.assertTrue(worker.response_path(job_id).is_file())
        self.assertEqual(self.store.assets(job_id), [])
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM events WHERE object_id=%s AND action='responded'", (job_id,))
            self.assertEqual(cursor.fetchone(), (2,))

    def test_raw_poll_transport_timeout_leaves_the_job_waiting(self):
        job_id, worker, provider = self.recording_job("async")
        worker.run_once()
        self.expire_lease(job_id)
        with patch.object(provider, "poll", side_effect=httpx.ReadTimeout("synthetic transport timeout")):
            worker.run_once()
        waiting = self.store.job(job_id)
        self.assertEqual((waiting["status"], waiting["remote_id"]), ("waiting", "qa-remote-async"))
        self.assertFalse(worker.run_once())
        self.assertEqual(len(provider.log.read_text().splitlines()), 1)

    def test_reference_retry_reuses_object_after_commit_failure(self):
        private = os.environ.get("JD_QA_PRIVATE_BUCKET")
        if not private:
            self.skipTest("requires isolated S3Proxy")
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
            cursor.execute("""
                CREATE FUNCTION reject_asset_commit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'fixture rejects asset commit' USING ERRCODE='23514'; END; $$;
                CREATE CONSTRAINT TRIGGER reject_asset_commit AFTER INSERT ON generation_assets
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_asset_commit();
            """)
        puts = []
        create_s3 = Store.s3

        def record_puts(store, **kwargs):
            s3 = create_s3(store, **kwargs)
            s3.meta.events.register("before-call.s3.PutObject", lambda **event: puts.append(event["params"]["url_path"]))
            return s3

        with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": private}), patch.object(Store, "s3", record_puts):
            client = TestClient(create_app())
            self.addCleanup(client.close)
            token = client.get("/api/session").json()["token"]
            headers = {"X-JD-Session": token}
            s3 = self.store.s3()
            def reference_keys(bucket):
                return {item["Key"] for item in s3.list_objects_v2(
                    Bucket=bucket, Prefix="generation/references/",
                ).get("Contents", [])}

            old_keys = reference_keys(private)
            old_public_keys = reference_keys(os.environ["MINIO_BUCKET"])
            image = image_bytes()
            failed = client.post("/api/assets", content=image, headers=headers)
            self.assertEqual(failed.status_code, 503)
            written = reference_keys(private) - old_keys
            self.assertEqual(len(written), 1)
            with self.store.database() as connection, connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM generation_assets")
                self.assertEqual(cursor.fetchone(), (0,))
                cursor.execute("DROP TRIGGER reject_asset_commit ON generation_assets")
            retry = client.post("/api/assets", content=image, headers=headers)
            self.assertEqual(retry.status_code, 201)
            self.assertEqual(reference_keys(private) - old_keys, written)
            self.assertEqual(reference_keys(os.environ["MINIO_BUCKET"]), old_public_keys)
            self.assertEqual(client.get(retry.json()["url"]).content, image)
            self.assertEqual(len(puts), 1)

    def test_worker_reconciles_generated_object_after_asset_commit_failure(self):
        private = os.environ.get("JD_QA_PRIVATE_BUCKET")
        if not private:
            self.skipTest("requires isolated S3Proxy")
        job_id, worker, provider = self.recording_job("sync")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION reject_generated_commit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'fixture rejects asset commit' USING ERRCODE='23514'; END; $$;
                CREATE CONSTRAINT TRIGGER reject_generated_commit AFTER INSERT ON generation_assets
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_generated_commit();
            """)
        with patch.dict(os.environ, {"MINIO_PRIVATE_BUCKET": private}):
            worker.run_once()
            self.assertEqual(self.store.job(job_id)["status"], "save_failed")
            self.assertEqual(self.store.assets(job_id), [])
            with self.store.database() as connection, connection.cursor() as cursor:
                cursor.execute("DROP TRIGGER reject_generated_commit ON generation_assets")
            Worker(self.store, worker.registry, worker.data_dir).run_once()
            assets = self.store.assets(job_id)
            self.assertEqual(len(assets), 1)
            self.assertEqual(self.store.read_asset(assets[0]), image_bytes())
            self.assertTrue(self.store.recover_job(job_id))
            Worker(self.store, worker.registry, worker.data_dir).run_once()
            self.assertEqual(self.store.job(job_id)["status"], "succeeded")
            self.assertEqual(len(provider.log.read_text().splitlines()), 1)

    def test_readiness_distinguishes_fresh_and_stale_workers(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        self.store.heartbeat("stale-worker")
        self.store.heartbeat("live-worker")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                UPDATE generation_worker_heartbeats SET seen_at=now()-interval '91 seconds'
                WHERE worker_id='stale-worker'
            """)
        with object_storage():
            client = TestClient(create_app())
            self.addCleanup(client.close)
            response = client.get("/api/system/health", headers={"Authorization": "Bearer isolated-ops-token"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("worker_heartbeats"), {"fresh": 1, "stale": 1})


    def test_web_can_answer_liveness_without_creating_tables(self):
        with TestClient(create_app()) as client:
            self.assertEqual(client.get("/api/health").status_code, 200)
            self.assertEqual(client.get("/api/jobs").status_code, 503)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('generation_jobs')")
            self.assertIsNone(cursor.fetchone()[0])

    def test_windows_launcher_migrates_over_its_tunnel_before_starting_uvicorn(self):
        @contextmanager
        def fake_tunnel(probe):
            yield None, (int(os.environ["PGPORT"]), 0)

        tunnel = SimpleNamespace(forward=fake_tunnel, environment=lambda ports: {"PGPORT": str(ports[0])})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / ".venv/Scripts/python.exe"
            executable.parent.mkdir(parents=True)
            executable.touch()
            with (
                patch.object(start_generation, "ROOT", root),
                patch.object(sys, "prefix", str(root / ".venv")),
                patch.object(sys, "argv", ["start_generation.py"]),
                patch.object(sys, "path", sys.path.copy()),
                patch.dict(sys.modules, {"jd_visual_access": tunnel}),
                patch("uvicorn.run") as run,
            ):
                start_generation.main()
            run.assert_called_once_with("backend.app:app", host="127.0.0.1", port=8765)
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('generation_jobs')")
            self.assertEqual(cursor.fetchone()[0], "generation_jobs")

    def test_expired_worker_cannot_overwrite_the_worker_that_reclaimed_a_poll(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        job, _ = self.store.create_job({"project_id": "isolated"}, "request-1", "fingerprint")
        self.assertEqual(job["usage"], {})
        self.store.claim("original")
        dispatch_id = self.store.begin_job_dispatch(job["id"], "original")
        self.store.record_submission_receipt(job["id"], dispatch_id, "pending", "async-1", {})
        self.store.update_job(job["id"], "waiting", worker_id="original", remote_id="async-1")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_jobs SET lease_until=now() WHERE id=%s", (job["id"],))
        self.store.claim("stale")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_jobs SET lease_until=now() WHERE id=%s", (job["id"],))
        reclaimed = self.store.claim("current")
        self.assertEqual(reclaimed["remote_id"], "async-1")

        self.store.update_job(job["id"], "failed", worker_id="stale", error="stale job result")
        self.assertEqual(self.store.job(job["id"])["claimed_by"], "current")
        self.store.update_job(job["id"], "succeeded", worker_id="current")
        self.assertEqual(self.store.job(job["id"])["status"], "succeeded")

    def test_recovered_job_remains_marked_for_cache_only_at_claim(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        job, _ = self.store.create_job({"project_id": "isolated"}, "request-1", "fingerprint")
        self.store.claim("original")
        self.store.update_job(job["id"], "save_failed", worker_id="original", remote_id="original-id",
                              usage={"output_tokens": 12})
        self.assertTrue(self.store.recover_job(job["id"]))
        recovered = self.store.claim("new")
        self.assertEqual((recovered["id"], recovered["remote_id"], recovered["usage"]),
                         (job["id"], "original-id", {"output_tokens": 12}))
        self.assertTrue(recovered["recover_only"])

    def test_job_lifecycle_uses_one_original_request_id_in_event_records(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        initial_id = uuid.uuid4()
        with TestClient(create_app()) as client:
            unauthenticated = client.get("/api/audit-events")
            self.assertEqual(unauthenticated.status_code, 401)
            self.assertEqual(unauthenticated.json()["request_id"], unauthenticated.headers["x-request-id"])
        job, _ = self.store.create_job(
            {"project_id": "isolated"}, "event-test-1", "fingerprint", request_id=initial_id,
        )
        self.store.claim("event-test")
        self.store.update_job(job["id"], "save_failed", worker_id="event-test", error="safe status")
        self.assertTrue(self.store.recover_job(job["id"]))
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT request_id::text, action, result FROM legacy_generation_events WHERE object_id=%s ORDER BY id",
                (job["id"],),
            )
            self.assertEqual(cursor.fetchall(), [
                (str(initial_id), "created", "queued"),
                (str(initial_id), "claimed", "running"),
                (str(initial_id), "status_changed", "save_failed"),
                (str(initial_id), "recovered", "queued"),
            ])

    def test_worker_records_submission_and_poll_on_the_same_request(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        request_id = uuid.uuid4()
        payload = {
            "project_id": "isolated", "provider_id": "fake", "provider_base_url": "https://fake.invalid",
            "adapter": "fake", "model": "fake", "modality": "image", "operation": "generate",
            "prompt": "fake", "size": "1024x1024", "quality": "low", "count": 1,
        }
        job, _ = self.store.create_job(payload, "worker-1", "fingerprint", request_id=request_id)
        config = SimpleNamespace(base_url=payload["provider_base_url"], adapter="fake")
        result = ProviderResult(status="pending", remote_id="original-task", usage={"image_count": 1})
        submissions = []
        polls = []

        def submit(request, reference):
            submissions.append(request)
            return result

        def poll(remote_id):
            polls.append(remote_id)
            return result

        registry = SimpleNamespace(
            configs={"fake": config}, providers={"fake": SimpleNamespace(submit=submit, poll=poll)},
        )
        with tempfile.TemporaryDirectory() as temp:
            worker = Worker(self.store, registry, Path(temp))
            worker.run_once()
            with self.store.database() as connection, connection.cursor() as cursor:
                cursor.execute("UPDATE generation_jobs SET lease_until=now() WHERE id=%s", (job["id"],))
            Worker(self.store, registry, Path(temp)).run_once()
        self.assertEqual(len(submissions), 1)
        self.assertEqual(polls, ["original-task"])
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT request_id::text, action FROM legacy_generation_events WHERE object_id=%s ORDER BY id",
                (job["id"],),
            )
            events = cursor.fetchall()
        self.assertEqual({event[0] for event in events}, {str(request_id)})
        actions = [event[1] for event in events]
        self.assertEqual(actions.count("prepared"), 1)
        self.assertEqual(actions.count("submitted"), 1)
        self.assertEqual(actions.count("responded"), 2)

    def test_private_storage_outage_never_writes_to_public_bucket(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        with object_storage() as (objects, available):
            available.remove("test-private")
            with self.assertRaises(StorageUnavailable):
                self.store.save_asset("private-id", "same-key", "image/png", b"internal")
            self.assertEqual(objects, {})
            self.assertIsNone(self.store.asset("private-id"))

    def test_explicit_migration_keeps_legacy_job_asset_ids_and_object_key(self):
        baseline = (MIGRATIONS / "0001_generation.sql").read_text(encoding="utf-8")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(baseline)
            cursor.execute("""
                INSERT INTO generation_jobs(id, project_id, status, request, idempotency_key, fingerprint, remote_id, usage)
                VALUES ('old-job', 'isolated', 'succeeded', '{}', 'old-request', 'old-hash', 'vendor-id', '{"credits":7}');
                INSERT INTO generation_assets(id,job_id,object_key,mime,byte_size)
                VALUES ('old-asset','old-job','old-key','image/png',3);
                INSERT INTO generation_jobs(id, project_id, status, request, idempotency_key, fingerprint, updated_at)
                VALUES ('old-recovery', 'isolated', 'queued', '{}', 'recovery-request', 'recovery-hash', now()+interval '1 second');
            """)
        command = [sys.executable, "-B", "-m", "ops.migrate_generation"]
        first = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(first.returncode, 0, first.stderr)
        repeated = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertIn("Schema is up to date", repeated.stdout)
        self.assertEqual(self.store.job("old-job")["usage"], {"credits": 7})
        self.assertEqual(self.store.job("old-job")["remote_id"], "vendor-id")
        self.assertTrue(self.store.job("old-recovery")["recover_only"])
        with object_storage() as (objects, _):
            objects["/test-public/old-key"] = b"old"
            original = self.store.asset("old-asset")
            self.store.save_asset("new-private", "old-key", "image/png", b"old")
            self.assertEqual(original["job_id"], "old-job")
            self.assertEqual(original["storage_location"], "public")
            self.assertEqual(self.store.asset("new-private")["storage_location"], "private")
            self.assertEqual(self.store.read_asset(original), b"old")
            self.assertEqual(objects, {"/test-public/old-key": b"old", "/test-private/old-key": b"old"})

    def test_future_sql_file_runs_and_failed_migration_rolls_back(self):
        migration_inputs = sorted(MIGRATIONS.glob("*.sql"))
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            for path in migration_inputs:
                (local / path.name).write_bytes(path.read_bytes())
            version = int(migration_inputs[-1].name[:4]) + 1
            next_file = local / f"{version:04}_isolated_test.sql"
            next_file.write_text("CREATE TABLE migration_test(id int); SELECT 1/0;", encoding="utf-8")
            with patch("backend.migrations.MIGRATIONS", local):
                with self.assertRaises(psycopg2.errors.DivisionByZero):
                    with self.store.database() as connection, connection.cursor() as cursor:
                        migrate(cursor)
                with self.store.database() as connection, connection.cursor() as cursor:
                    cursor.execute("SELECT to_regclass('migration_test'), to_regclass('migration_history')")
                    self.assertEqual(cursor.fetchone(), (None, None))
                next_file.write_text("CREATE TABLE migration_test(id int);", encoding="utf-8")
                with self.store.database() as connection, connection.cursor() as cursor:
                    self.assertIn(next_file.name, migrate(cursor))
                self.store.check_schema()

    def test_readiness_tracks_live_worker_and_storage_health(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        job, _ = self.store.create_job({"project_id": "isolated"}, "request-1", "fingerprint")
        self.store.claim("worker")
        self.store.update_job(job["id"], "uncertain", worker_id="worker", error="internal diagnostic omitted")
        self.store.heartbeat("worker")
        auth = {"Authorization": "Bearer isolated-ops-token"}
        with object_storage() as (_, available), TestClient(create_app()) as client:
            ready = client.get("/api/system/health", headers=auth)
            self.assertEqual(ready.status_code, 200)
            self.assertEqual(ready.json()["queue"]["uncertain"], 1)
            self.assertEqual(ready.json()["recent_job_error"]["job_id"], job["id"])
            self.assertNotIn("internal diagnostic", ready.text)
            self.assertNotIn("test-private", ready.text)
            available.remove("test-private")
            storage_down = client.get("/api/system/health", headers=auth)
            self.assertEqual(storage_down.status_code, 503)
            self.assertEqual(storage_down.json()["storage"]["private"], "unavailable")

    def test_readiness_fails_when_worker_heartbeat_expires(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        self.store.heartbeat("expired")
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_worker_heartbeats SET seen_at=now()-interval '91 seconds'")
        with object_storage():
            # Run Web alone so its local worker cannot mask the expired heartbeat.
            client = TestClient(create_app())
            try:
                result = client.get("/api/system/health", headers={"Authorization": "Bearer isolated-ops-token"})
                self.assertEqual(result.status_code, 503)
                self.assertEqual(result.json()["worker"], "stale")
            finally:
                client.close()

    def test_worker_starts_in_local_mode_and_clears_heartbeat_on_shutdown(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)
        auth = {"Authorization": "Bearer isolated-ops-token"}
        with object_storage(), TestClient(create_app()) as client:
            deadline = time.monotonic() + 5
            while True:
                status = client.get("/api/system/health", headers=auth)
                if status.status_code == 200 or time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
            self.assertEqual(status.json()["worker"], "ok")
        self.assertEqual(self.store.runtime_status()["worker"], "stale")

    def test_readiness_handles_unreachable_database_without_leaking_connection_details(self):
        auth = {"Authorization": "Bearer isolated-ops-token"}
        with socket.socket() as reserved_port:
            reserved_port.bind(("127.0.0.1", 0))
            port = str(reserved_port.getsockname()[1])
            # TestClient without lifespan exercises just Web, with no background worker.
            with object_storage(), patch.dict(os.environ, {"PGPORT": port}):
                client = TestClient(create_app())
                result = client.get("/api/system/health", headers=auth)
                self.assertEqual(result.status_code, 503)
                self.assertEqual(result.json()["database"], "unavailable")
                self.assertNotIn(port, result.text)
                self.assertEqual(client.get("/api/health").status_code, 200)
