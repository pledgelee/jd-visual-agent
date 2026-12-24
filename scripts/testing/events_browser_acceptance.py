"""Run the T-26 browser checks against isolated PostgreSQL and the real account and event routes."""

import argparse
from functools import wraps
import json
import os
from pathlib import Path
import secrets
import shutil
import ssl
import subprocess
import sys
from uuid import UUID, uuid4

import httpx

from backend.events import (
    AuditAction, AuditOutcome, ErrorCode, EventContext, JobPhase, JobStatus, ObjectType,
    SystemComponent, append_audit_event, append_job_event, append_system_error,
)
from backend.migrations import migrate
from backend.store import Store
from backend.worker import response_path
from scripts.testing.account_browser_acceptance import require_fixture
from scripts.testing.local_services import LOOPBACK, await_ready, local_port, loopback_certificate, service


REPO = Path(__file__).resolve().parents[2]
MODULE = "scripts.testing.events_browser_acceptance"
OWNER_PASSWORD = "T26-Fixture-Owner-1"
OPERATOR_PASSWORD = "T26-Fixture-Operator-1"


def start_fixture(port, cert, key, build):
    import backend.event_routes
    from fastapi.staticfiles import StaticFiles
    import uvicorn

    # The pinned baseline has no real job resolver. Membership authorization and
    # every query/export operation still run through the original service routes.
    router = backend.event_routes.create_events_router

    @wraps(router)
    def with_seeded_job(*args, **kwargs):
        def resolve(connection, store_id, job_id):
            if str(job_id) != os.environ["JD_T26_JOB"]:
                return None
            with connection.cursor() as cursor:
                cursor.execute("SELECT id FROM projects WHERE store_id=%s AND name='T26 fixture project'",
                               (str(store_id),))
                row = cursor.fetchone()
                return UUID(row[0]) if row else None

        if kwargs.get("resolve_job_project") is None:
            kwargs["resolve_job_project"] = resolve
        return router(*args, **kwargs)

    backend.event_routes.create_events_router = with_seeded_job
    from backend.app import app

    app.mount("/t26-fixture", StaticFiles(directory=build, html=True))
    uvicorn.run(app, host=LOOPBACK, port=port, access_log=False, ssl_certfile=cert, ssl_keyfile=key)


def send(client, path, data, status=200, method="POST"):
    response = client.request(method, path, json=data)
    assert response.status_code == status, (path, response.status_code, response.json().get("code"))
    payload = response.json()
    if "csrf_token" in payload:
        client.headers["X-JD-Session"] = payload["csrf_token"]
    return payload


def bootstrap(client):
    client.headers["X-JD-Session"] = client.get("/api/setup").json()["csrf_token"]


def seed_job_operations(owner, project, operator_id, env):
    operations = []
    store = Store()
    for operation, action in (("cancel", "job_cancelled"), ("recover", "job_recovered")):
        job, _ = store.create_job(
            {"project_id": project, "project_id_uuid": project, "requested_by": operator_id},
            str(uuid4()), "synthetic-job-operation",
        )
        job_id = job["id"]
        if operation == "recover":
            with store.database() as connection, connection.cursor() as cursor:
                cursor.execute("UPDATE generation_jobs SET status='save_failed' WHERE id=%s", (job_id,))
            cache = response_path(Path(env["JD_GENERATION_DATA"]), job_id)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text('{"status":"succeeded","outputs":[]}', encoding="utf-8")
        response = owner.post(f"/api/jobs/{job_id}/{operation}")
        assert response.status_code == 200, (operation, response.status_code)
        request_id = response.headers["X-Request-ID"]
        assert request_id != job["event_request_id"]
        operations.append(dict(action=action, job=job_id, request=request_id, original=job["event_request_id"]))
    return operations


def seed(origin, verify, env, job):
    with httpx.Client(base_url=origin, headers={"Origin": origin}, trust_env=False, verify=verify) as owner, \
         httpx.Client(base_url=origin, headers={"Origin": origin}, trust_env=False, verify=verify) as operator:
        bootstrap(owner)
        send(owner, "/api/setup", dict(username="owner", display_name="T26 Owner", store_name="T26 browser fixture",
                                       password=OWNER_PASSWORD, setup_code=env["JD_SETUP_CODE"]))
        owner_id = send(owner, "/api/auth/login", dict(username="owner", password=OWNER_PASSWORD))
        token = secrets.token_hex(32)
        invited = send(owner, "/api/members", dict(username="operator", display_name="T26 Operator", token=token))
        bootstrap(operator)
        send(operator, "/api/invitations/accept", dict(token=token, password=OPERATOR_PASSWORD))
        project = send(owner, "/api/projects", {"name": "T26 fixture project"}, 201)["project"]["id"]
        unrelated = send(owner, "/api/projects", {"name": "T26 unrelated project"}, 201)["project"]["id"]
        operator_id = invited["member"]["id"]
        send(owner, f"/api/projects/{project}/members", {"user_id": operator_id}, 201)
        operations = seed_job_operations(owner, project, operator_id, env) if env["JD_T26_MODE"] == "integrated" else []

    if env["JD_T26_MODE"] == "integrated":
        # The normal resolver needs a persisted formal job under this project.
        with Store().database() as connection, connection.cursor() as cursor:
            cursor.execute("""INSERT INTO generation_jobs
                (id, project_id, project_id_uuid, requested_by, status, request, idempotency_key, fingerprint)
                VALUES (%s, %s, %s, %s, 'queued', %s, %s, 't26-browser-fixture')""",
                (str(job), project, project, operator_id, json.dumps({"provider_id": "isolated-qa"}), str(uuid4())))

    store_id = UUID(owner_id["store"]["id"])
    incident, charge_id = uuid4(), uuid4()
    context = EventContext(incident, store_id, UUID(project), UUID(operator_id))
    with Store().database() as connection, connection.cursor() as cursor:
        for _ in range(27):
            append_audit_event(connection, context, AuditAction.APPROVAL_DECIDED, object_type=ObjectType.JOB,
                               object_id=job, outcome=AuditOutcome.FAILED, error_code=ErrorCode.PROVIDER_TIMEOUT)
        append_job_event(connection, context, job, JobPhase.SUBMITTED, JobStatus.RUNNING, attempt_no=1)
        append_job_event(connection, context, job, JobPhase.STATUS_CHANGED, JobStatus.UNCERTAIN,
                         attempt_no=1, error_code=ErrorCode.PROVIDER_TIMEOUT, charge_record_id=charge_id)
        append_system_error(connection, context, SystemComponent.WORKER, ErrorCode.WORKER_UNAVAILABLE,
                            object_type=ObjectType.JOB, object_id=job)
        append_audit_event(connection, EventContext(uuid4(), store_id, UUID(unrelated)),
                           AuditAction.APPROVAL_DECIDED, object_type=ObjectType.PROJECT, object_id=UUID(unrelated))
        cursor.execute("SELECT clock_timestamp()")
        occurred_before = cursor.fetchone()[0].isoformat()
    return dict(project=project, unrelated=unrelated, operator=operator_id, job=str(job), incident=str(incident),
                charge=str(charge_id), occurredBefore=occurred_before,
                ownerPassword=OWNER_PASSWORD, operatorPassword=OPERATOR_PASSWORD, operations=operations)


def run(root, browser, evidence, integrated):
    port = local_port()
    origin = f"https://{LOOPBACK}:{port}"
    job = uuid4()
    env = dict(os.environ, JD_RUNTIME_MODE="server", JD_PUBLIC_ORIGIN=origin, JD_SETUP_CODE=secrets.token_hex(24),
               JD_HEALTH_TOKEN=secrets.token_hex(24), JD_T26_JOB=str(job),
               JD_T26_MODE="integrated" if integrated else "fixture")
    cert, key = loopback_certificate(root, env)
    with Store().database() as connection, connection.cursor() as cursor:
        migrate(cursor)

    node = shutil.which("node")
    if not node:
        raise RuntimeError("Browser acceptance requires Node.js")
    if integrated:
        web = [sys.executable, "-B", "-m", "uvicorn", "backend.app:app", "--host", LOOPBACK, "--port", str(port),
               "--ssl-certfile", cert, "--ssl-keyfile", key, "--no-access-log"]
    else:
        build = root / "events-build"
        subprocess.run([node, REPO / "scripts/testing/events_browser/build.mjs", build],
                       cwd=REPO, env=env, timeout=30, check=True)
        web = [sys.executable, "-B", "-m", MODULE, "--fixture-build", build, "--port", str(port),
               "--cert", cert, "--key", key]

    verify = ssl.create_default_context(cafile=str(cert))
    with httpx.Client(base_url=origin, verify=verify, trust_env=False, timeout=2) as client:
        def ready():
            try:
                return client.get("/api/health").status_code == 200
            except httpx.TransportError:
                return False

        with service(web, env, root / "event-web.log", cwd=REPO) as process:
            await_ready(process, "Events Web", ready)
            data = root / "events.json"
            data.write_text(json.dumps(seed(origin, verify, env, job)), encoding="utf-8")
            command = [node, REPO / "scripts/testing/events_browser/acceptance.cjs", origin, browser, data,
                       sys.executable, "/app" if integrated else "/t26-fixture/"]
            if evidence:
                evidence.mkdir(parents=True, exist_ok=True)
                command.append(evidence)
            subprocess.run(command, cwd=REPO, env=env, timeout=110, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--browser", type=Path)
    mode.add_argument("--fixture-build", type=Path, help=argparse.SUPPRESS)
    mode.add_argument("--age-session", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--integrated", action="store_true", help="exercise the combined site's /app entry")
    parser.add_argument("--evidence", type=Path, help="optional directory for synthetic screenshots")
    parser.add_argument("--port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--cert", help=argparse.SUPPRESS)
    parser.add_argument("--key", help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = require_fixture()
    if args.age_session:
        with Store().database() as connection, connection.cursor() as cursor:
            cursor.execute("""UPDATE sessions SET verified_at=now()-interval '16 minutes'
                              WHERE revoked_at IS NULL AND user_id=(SELECT id FROM users WHERE username='owner')""")
    elif args.fixture_build:
        start_fixture(args.port, args.cert, args.key, args.fixture_build)
    else:
        run(root, args.browser.resolve(strict=True), args.evidence, args.integrated)


if __name__ == "__main__":
    main()
