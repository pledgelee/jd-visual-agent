"""Run T-31 acceptance cases through the Windows local services fixture."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import signal
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

from botocore.exceptions import ClientError
import httpx

from backend.store import Store
from scripts.testing.local_services import (
    DATABASE, LEGACY_BODY, LEGACY_KEY, LOOPBACK, await_ready, checked_run, local_port, loopback_certificate,
    s3_client, service,
)
from scripts.testing.t31_provider import RecordingProvider, SYNC_GATE, image_bytes


MODULE = "scripts.testing.t31_runtime_acceptance"
REPO = Path(__file__).resolve().parents[2]
LIVE = {"status": "ok", "service": "jd-visual-generation"}


def require_fixture():
    root = Path(os.environ.get("JD_QA_ROOT", ""))
    endpoint = urlsplit(os.environ.get("MINIO_ENDPOINT", ""))
    if not __debug__:
        raise RuntimeError("Run acceptance with Python assertions enabled")
    if (
        not root.is_absolute()
        or os.environ.get("PGHOST") != LOOPBACK
        or os.environ.get("PGDATABASE") != DATABASE
        or os.environ.get("JD_GENERATION_DATA") != str(root / "generation")
        or endpoint.scheme != "http"
        or endpoint.netloc != f"{LOOPBACK}:{endpoint.port}"
        or not endpoint.port
    ):
        raise RuntimeError("Run this test via local_services.py with both PostgreSQL and S3Proxy")
    return root


def configure(root):
    config = root / "t31-provider.toml"
    config.write_text(
        '[[providers]]\n'
        'id = "qa-provider"\n'
        'name = "T-31 simulated provider"\n'
        'base_url = "https://127.0.0.1:1"\n'
        'adapter = "qa_recording"\n'
        'api_key_env = "JD_ISOLATED_QA_KEY"\n'
        'discover = false\n',
        encoding="utf-8",
    )
    os.environ.update(
        JD_PROVIDER_CONFIG=str(config),
        JD_RUNTIME_MODE="server",
        JD_SETUP_CODE=secrets.token_urlsafe(32),
        JD_HEALTH_TOKEN=secrets.token_urlsafe(18),
        MINIO_PRIVATE_BUCKET=os.environ["JD_QA_PRIVATE_BUCKET"],
    )


def child(role, port, pid_file, cert_file, key_file):
    from backend.providers.registry import ADAPTERS

    ADAPTERS["qa_recording"] = RecordingProvider
    pid_file.write_text(str(os.getpid()), encoding="ascii")
    if role == "web":
        import uvicorn

        os.environ["JD_PUBLIC_ORIGIN"] = f"https://{LOOPBACK}:{port}"
        uvicorn.run("backend.app:app", host=LOOPBACK, port=port, access_log=False,
                    ssl_certfile=cert_file, ssl_keyfile=key_file)
    else:
        from backend.worker import main

        main()


def eventually(description, probe, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.15)
    raise AssertionError(f"Timed out waiting for {description}")


def require_status(response, status):
    assert response.status_code == status, f"{response.request.url.path} returned {response.status_code}, expected {status}"
    return response


@dataclass
class AppProcess:
    launcher: subprocess.Popen
    pid: int

    def stop(self):
        if self.launcher.poll() is None:
            # Windows venv Python may spawn another Python process for the actual entry point.
            taskkill = Path(os.environ["SYSTEMROOT"]) / "System32/taskkill.exe"
            checked_run([taskkill, "/PID", str(self.launcher.pid), "/T", "/F"], os.environ, timeout=15)
            self.launcher.wait(timeout=10)


class Runtime:
    def __init__(self, root, s3):
        self.root = root
        self.s3 = s3
        self.db = Store()
        self.public = os.environ["MINIO_BUCKET"]
        self.private = os.environ["MINIO_PRIVATE_BUCKET"]
        self.owner = {"username": "qa", "password": "qa-runtime-test-password"}
        self.bearer = {"Authorization": f"Bearer {os.environ['JD_HEALTH_TOKEN']}"}

    @cached_property
    def certificate(self):
        return loopback_certificate(self.root, os.environ)

    @contextmanager
    def application(self, role, name, *args):
        marker = self.root / f"{role}-{name}.pid"
        command = [sys.executable, "-B", "-m", MODULE, "--child", role, "--pid-file", marker, *args]
        with service(command, os.environ, self.root / f"{role}-{name}.log", cwd=REPO) as launcher:
            process = AppProcess(launcher, 0)
            try:
                await_ready(launcher, role, lambda: marker.is_file() and marker.stat().st_size > 0)
                process.pid = int(marker.read_text(encoding="ascii"))
                print(f"{role.capitalize()} {name} PID {process.pid}", flush=True)
                yield process
            finally:
                process.stop()

    @contextmanager
    def web(self, name):
        cert, key = self.certificate
        port = local_port()
        origin = f"https://{LOOPBACK}:{port}"
        with self.application("web", name, "--port", str(port),
                              "--cert-file", cert, "--key-file", key) as process, httpx.Client(
            base_url=origin, headers={"Origin": origin}, timeout=12, trust_env=False,
            verify=ssl.create_default_context(cafile=str(cert)),
        ) as client:
            def live():
                try:
                    return client.get("/api/health").status_code == 200
                except httpx.TransportError:
                    return False

            await_ready(process.launcher, "T-31 Web", live)
            setup = require_status(client.get("/api/setup"), 200).json()
            client.headers["X-JD-Session"] = setup["csrf_token"]
            if not setup["initialized"]:
                data = dict(self.owner, store_name="QA", display_name="QA", setup_code=os.environ["JD_SETUP_CODE"])
                require_status(client.post("/api/setup", json=data), 200)
            login = require_status(client.post("/api/auth/login", json=self.owner), 200).json()
            assert login["user"]["role"] == "owner"
            client.headers["X-JD-Session"] = login["csrf_token"]
            assert require_status(client.get("/api/auth/session"), 200).json() == login
            yield client, process

    def worker(self, name):
        return self.application("worker", name)

    def ready(self, client):
        return client.get("/api/system/health", headers=self.bearer)

    def submit(self, client, model):
        payload = {"provider_id": "qa-provider", "model": model, "prompt": "synthetic test", "idempotency_key": str(uuid.uuid4())}
        result = require_status(client.post("/api/jobs", json=payload), 202).json()
        assert result["created"] and result["job"]["status"] == "queued"
        return result["job"]["id"], payload

    @staticmethod
    def job(client, job_id):
        job = require_status(client.get(f"/api/jobs/{job_id}"), 200).json()
        assert job["id"] == job_id
        return job

    def wait_job(self, client, job_id, status):
        def expected():
            job = self.job(client, job_id)
            return job if job["status"] == status else None

        result = eventually(f"job {job_id} to become {status}", expected)
        print(f"Job {job_id} {status}, remote={result['remote_id']}, usage={result['usage']}, assets={len(result['assets'])}", flush=True)
        return result

    def recover(self, client, job_id, expected=200):
        response = require_status(client.post(f"/api/jobs/{job_id}/recover"), expected)
        if expected == 200:
            assert response.json() == {"status": "queued", "action": "save_existing_response"}

    def events(self, *expected):
        log = self.root / "provider-events.jsonl"
        actual = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        assert actual == [dict(zip(("operation", "subject", "pid"), event)) for event in expected], actual
        print(f"Provider events {json.dumps(actual)}", flush=True)

    def cache(self, job_id):
        from backend.worker import response_path

        return response_path(self.root / "generation", job_id)

    def wait_for_submit(self, client, job_id):
        self.wait_job(client, job_id, "running")
        log = self.root / "provider-events.jsonl"
        eventually("simulated provider entered submit", lambda: log.is_file() and log.stat().st_size > 0)

    def keys(self, bucket):
        return [entry["Key"] for entry in self.s3.list_objects_v2(Bucket=bucket).get("Contents", [])]

    def output(self, client, job):
        assert len(job["assets"]) == 1
        asset = job["assets"][0]
        assert asset["id"] == str(uuid.uuid5(uuid.UUID(job["id"]), "0"))
        stored = self.db.asset(asset["id"])
        key = stored["object_key"]
        assert stored["storage_location"] == "private"
        assert self.keys(self.private) == [key] and self.keys(self.public) == []
        signed = self.s3.get_object(Bucket=self.private, Key=key)
        with closing(signed["Body"]) as body:
            result = body.read()
        assert result == image_bytes()
        assert require_status(client.get(asset["url"]), 200).content == result
        require_status(client.get(asset["url"], headers={"Cookie": ""}), 401)
        with closing(s3_client(os.environ, signed=False)) as anonymous:
            try:
                unexpected = anonymous.get_object(Bucket=self.private, Key=key)
            except ClientError as error:
                assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 403
            else:
                unexpected["Body"].close()
                raise AssertionError("Anonymous object read unexpectedly succeeded")
        print(f"Asset {asset['id']} signed SHA-256 {sha256(result).hexdigest()}, anonymous S3 403, unauthenticated Web 401", flush=True)
        return asset["url"], key


def migrate(runtime, legacy):
    with runtime.db.database() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('generation_jobs'), to_regclass('migration_history')")
        assert cursor.fetchone() == ("generation_jobs" if legacy else None, None)
    command = [sys.executable, "-B", "-m", "ops.migrate_generation"]
    for expected in ("Applied ", "Schema is up to date"):
        result = subprocess.run(command, cwd=REPO, capture_output=True, text=True, check=True, timeout=25)
        assert result.stdout.startswith(expected), result.stdout
        print(result.stdout.strip(), flush=True)
    runtime.db.check_schema()
    if not legacy:
        assert runtime.db.jobs(include_legacy=True) == []
        return

    jobs = sorted(runtime.db.jobs(include_legacy=True), key=lambda job: job["id"])
    assert [(job["id"], job["status"], job["remote_id"], job["usage"]) for job in jobs] == [
        ("qa-legacy-success", "succeeded", "qa-remote-success", {"images": 1}),
        ("qa-legacy-uncertain", "uncertain", "qa-remote-uncertain", {}),
    ]
    old = runtime.db.asset("qa-legacy-asset")
    assert (old["id"], old["job_id"], old["storage_location"], old["object_key"], old["byte_size"]) == (
        "qa-legacy-asset", "qa-legacy-success", "public", LEGACY_KEY, len(LEGACY_BODY),
    )
    old_body = runtime.db.read_asset(old)
    assert old_body == LEGACY_BODY
    print(f"Legacy jobs qa-legacy-success and qa-legacy-uncertain retain original remote IDs and usage, asset {old['id']} SHA-256 {sha256(old_body).hexdigest()}", flush=True)


def sync_recovery(runtime):
    runtime.s3.delete_bucket(Bucket=runtime.private)
    gate = runtime.root / SYNC_GATE
    gate.touch()
    with runtime.worker("before") as first_worker:
        with runtime.web("before") as (web, first_web):
            job_id, payload = runtime.submit(web, "sync")
            runtime.wait_for_submit(web, job_id)

        with runtime.web("after") as (web, second_web):
            assert first_web.launcher.poll() is not None and second_web.pid != first_web.pid and first_worker.launcher.poll() is None
            assert runtime.job(web, job_id)["status"] == "running"
            runtime.events(("submit", "sync", first_worker.pid))
            gate.unlink()
            failed = runtime.wait_job(web, job_id, "save_failed")
            assert failed["remote_id"] == "qa-remote-sync" and failed["usage"] == {"images": 1}
            assert failed["can_recover"] and failed["assets"] == []
            assert runtime.keys(runtime.public) == []
            first_worker.stop()
            runtime.s3.create_bucket(Bucket=runtime.private)
            runtime.recover(web, job_id)
            with runtime.worker("after") as second_worker:
                assert second_worker.pid != first_worker.pid and second_web.launcher.poll() is None
                job = runtime.wait_job(web, job_id, "succeeded")
                assert job["remote_id"] == "qa-remote-sync" and job["usage"] == {"images": 1}
                replay = require_status(web.post("/api/jobs", json=payload), 202).json()
                assert replay == {"created": False, "job": job}
                runtime.events(("submit", "sync", first_worker.pid))
                asset_url, key = runtime.output(web, job)

                runtime.s3.put_object(Bucket=runtime.public, Key=key, Body=b"synthetic public decoy")
                runtime.s3.delete_object(Bucket=runtime.private, Key=key)
                try:
                    require_status(web.get(asset_url), 503)
                    print("Private write outage left the public bucket empty, and private read outage returned 503 with a same-key public object", flush=True)
                finally:
                    runtime.s3.delete_object(Bucket=runtime.public, Key=key)
                    runtime.s3.put_object(Bucket=runtime.private, Key=key, Body=image_bytes(), ContentType="image/png")


def lost_cache(runtime):
    runtime.s3.delete_bucket(Bucket=runtime.private)
    with runtime.web("only") as (web, _):
        with runtime.worker("before") as first_worker:
            job_id, _ = runtime.submit(web, "sync")
            assert runtime.wait_job(web, job_id, "save_failed")["can_recover"]

        runtime.recover(web, job_id)
        runtime.cache(job_id).unlink()
        runtime.s3.create_bucket(Bucket=runtime.private)
        with runtime.worker("after"):
            job = runtime.wait_job(web, job_id, "uncertain")
            assert not job["can_recover"] and job["remote_id"] == "qa-remote-sync" and job["usage"] == {"images": 1}
            runtime.recover(web, job_id, 409)
            assert job["assets"] == [] and runtime.keys(runtime.public) == runtime.keys(runtime.private) == []
            runtime.events(("submit", "sync", first_worker.pid))


def cache_write_failure(runtime):
    gate = runtime.root / SYNC_GATE
    gate.touch()
    with runtime.web("only") as (web, _), runtime.worker("only") as worker:
        job_id, _ = runtime.submit(web, "sync")
        runtime.wait_for_submit(web, job_id)
        responses = runtime.cache(job_id).parent
        responses.rmdir()
        responses.touch()
        try:
            gate.unlink()
            job = runtime.wait_job(web, job_id, "save_failed")
            assert job["remote_id"] == "qa-remote-sync" and job["usage"] == {"images": 1}
            assert not job["can_recover"] and job["assets"] == []
            runtime.recover(web, job_id, 409)
            runtime.events(("submit", "sync", worker.pid))
        finally:
            responses.unlink()
            responses.mkdir()


def async_recovery(runtime):
    with runtime.web("only") as (web, _):
        with runtime.worker("before") as first_worker:
            job_id, _ = runtime.submit(web, "async")
            waiting = runtime.wait_job(web, job_id, "waiting")
            assert waiting["remote_id"] == "qa-remote-async" and waiting["usage"] == {"accepted": 1}

        runtime.events(("submit", "async", first_worker.pid))
        with runtime.worker("after") as second_worker:
            job = runtime.wait_job(web, job_id, "succeeded")
            assert job["remote_id"] == waiting["remote_id"] and job["usage"] == {"accepted": 1, "images": 1}
            runtime.events(("submit", "async", first_worker.pid), ("poll", waiting["remote_id"], second_worker.pid))
            runtime.output(web, job)


def request_timeout(runtime):
    with runtime.web("only") as (web, _):
        with runtime.worker("before") as first_worker:
            job_id, _ = runtime.submit(web, "timeout")
            job = runtime.wait_job(web, job_id, "uncertain")
            assert job["remote_id"] is None and job["usage"] == {} and job["assets"] == [] and not job["can_recover"]
            original = worker_heartbeats(runtime)
        with runtime.worker("after") as second_worker:
            def replacement():
                return {worker: seen for worker, seen in worker_heartbeats(runtime).items() if worker not in original}

            first_seen = eventually("replacement Worker heartbeat", replacement)
            eventually("replacement Worker heartbeat to advance", lambda: replacement() != first_seen)
            runtime.recover(web, job_id, 409)
            assert runtime.job(web, job_id) == job
            runtime.events(("submit", "timeout", first_worker.pid))
            assert second_worker.launcher.poll() is None


def worker_heartbeats(runtime):
    with runtime.db.database() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT worker_id, seen_at FROM generation_worker_heartbeats")
        return dict(cursor.fetchall())


def dependency_health(runtime):
    with runtime.web("only") as (web, _):
        require_status(web.get("/api/system/health", headers={"Cookie": ""}), 401)

        def check(label, status, field, expected):
            assert require_status(web.get("/api/health"), 200).json() == LIVE
            result = require_status(runtime.ready(web), status).json()
            assert result[field] == expected
            incident = result["request_id"]
            uuid.UUID(incident)
            if status == 503:
                assert f"request_id={incident}" in (runtime.root / "web-only.log").read_text(encoding="utf-8")
            print(f"{label}: live=200, readiness={status}, {field}={result[field]}, request_id={incident}", flush=True)
            return result

        def owner_incident(expected_code):
            health = require_status(web.get("/api/system/health"), 503)
            incident = health.headers["X-Request-ID"]
            assert health.json()["request_id"] == incident
            assert {"queue", "recent_job_error", "last_heartbeat_at", "worker_heartbeats"}.isdisjoint(health.json())
            errors = require_status(web.get("/api/system/errors", params={"request_id": incident}), 200).json()["items"]
            assert [row["error_code"] for row in errors] == [expected_code]
            print(f"Owner lookup: {expected_code}, request_id={incident}", flush=True)

        with runtime.worker("only"):
            eventually("ready Web and Worker", lambda: runtime.ready(web).status_code == 200)
            check("Healthy", 200, "status", "ready")

        # Advance the recorded heartbeat age instead of waiting for the 90-second cutoff.
        with runtime.db.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_worker_heartbeats SET seen_at=now()-interval '91 seconds'")
            assert cursor.rowcount == 1
        maintenance = check("Worker exited and heartbeat aged 91s", 503, "worker", "stale")
        assert require_status(web.get("/api/system/errors", params={
            "request_id": maintenance["request_id"],
        }), 200).json()["items"] == []
        owner_incident("worker_unavailable")

        with runtime.worker("after"):
            eventually("readiness after restarting Worker", lambda: runtime.ready(web).status_code == 200)
            check("Worker restarted", 200, "status", "ready")

            os.kill(int(os.environ["JD_QA_S3_PID"]), signal.SIGTERM)
            result = check("S3Proxy process stopped", 503, "storage", {"public": "unavailable", "private": "unavailable"})
            assert result["worker"] == result["database"] == "ok"
            owner_incident("storage_unavailable")
            checked_run([
                os.environ["JD_QA_PG_CTL"], "-D", runtime.root / "postgres", "-m", "fast", "-t", "10", "-w", "stop",
            ], os.environ, timeout=15)
            check("PostgreSQL process stopped", 503, "database", "unavailable")
            health = require_status(web.get("/api/system/health"), 503)
            incident = health.headers["X-Request-ID"]
            assert health.json()["request_id"] == incident
            assert f"request_id={incident}" in (runtime.root / "web-only.log").read_text(encoding="utf-8")


CASES = {
    "sync": sync_recovery,
    "lost-cache": lost_cache,
    "cache-write": cache_write_failure,
    "async": async_recovery,
    "timeout": request_timeout,
    "health": dependency_health,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", nargs="?", choices=("migrate", *CASES))
    parser.add_argument("--legacy", action="store_true", help="verify migration of the fixture's legacy sample")
    parser.add_argument("--child", choices=("web", "worker"), help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--pid-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--cert-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--key-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = require_fixture()
    if args.child:
        child(args.child, args.port, args.pid_file, args.cert_file, args.key_file)
        return
    if not args.case or (args.legacy and args.case != "migrate"):
        parser.error("choose an acceptance case and use --legacy only with migrate")
    configure(root)
    try:
        with closing(s3_client(os.environ)) as s3:
            runtime = Runtime(root, s3)
            migrate(runtime, args.legacy)
            if args.case != "migrate":
                CASES[args.case](runtime)
    except Exception:
        for log in sorted(root.glob("*.log")):
            print(f"--- {log.name} ---\n{log.read_text(encoding='utf-8', errors='replace')[-1600:]}", file=sys.stderr)
        raise
    print(f"PASS {args.case}{' legacy' if args.legacy else ''}", flush=True)


if __name__ == "__main__":
    main()
