"""Exercise the runtime and migration contracts on an explicitly started local PostgreSQL."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
import psycopg2
from psycopg2 import sql

from backend.app import create_app
from backend.migrations import MIGRATIONS, migrate
from backend.providers.base import ProviderResult
from backend.store import StorageUnavailable, Store
from backend.worker import Worker
from ops import start_generation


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
                "SELECT request_id::text, action, result FROM job_events WHERE object_id=%s ORDER BY id",
                (job["id"],),
            )
            self.assertEqual(cursor.fetchall(), [
                (str(initial_id), "created", "queued"),
                (str(initial_id), "claimed", "running"),
                (str(initial_id), "status_changed", "save_failed"),
                (str(initial_id), "recovered", "queued"),
            ])

    def test_worker_records_submission_and_poll_on_the_same_attempt(self):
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
                "SELECT request_id::text, action, attempt_no FROM job_events WHERE object_id=%s ORDER BY id",
                (job["id"],),
            )
            events = cursor.fetchall()
        self.assertEqual({(event[0], event[2]) for event in events}, {(str(request_id), 1)})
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
