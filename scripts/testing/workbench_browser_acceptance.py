"""Drive T-03 in Edge against the real API and an isolated PostgreSQL and S3Proxy."""

import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import secrets
import shutil
import ssl
import subprocess
import sys
from uuid import UUID

import httpx

from backend.migrations import migrate
from backend.providers.base import ModelInfo, is_simulated_provider
from backend.store import Store
from scripts.testing.local_services import LOOPBACK, await_ready, local_port, loopback_certificate, s3_client, service
from scripts.testing.t31_provider import RecordingProvider, image_bytes
from scripts.testing.t31_runtime_acceptance import require_fixture


MODULE = "scripts.testing.workbench_browser_acceptance"
REPO = Path(__file__).resolve().parents[2]


class BrowserProvider(RecordingProvider):
    def list_models(self):
        return [ModelInfo(self.config.id, self.config.default_model, "image", ["generate", "edit"],
                          ["1024x1024", "1536x1024"], ["low", "medium"])]

    def submit(self, request, reference=None):
        if request.operation == "edit":
            assert reference == (image_bytes(), "image/png")
        self.record("submit", request.model)
        result = self.success("workbench-fixture")
        result.outputs *= request.count
        result.usage = {"images": request.count}
        return result


class AuthorizationRequiredProvider(BrowserProvider):
    simulation_only = False


def configure(root, origin):
    config = root / "workbench-providers.toml"
    config.write_text(''.join(
        f'[[providers]]\nid = "{name}"\nname = "{label}"\nbase_url = "https://127.0.0.1:1"\n'
        f'adapter = "{name}"\napi_key_env = "JD_ISOLATED_QA_KEY"\n'
        f'discover = false\ndefault_model = "{name}-model"\n'
        for name, label in (("qa-authorized", "授权合成供应商"), ("qa-simulated", "免授权合成供应商"))
    ), encoding="utf-8")
    return dict(os.environ, JD_PROVIDER_CONFIG=str(config), JD_RUNTIME_MODE="server",
                JD_PUBLIC_ORIGIN=origin, JD_SETUP_CODE=secrets.token_hex(24), JD_HEALTH_TOKEN=secrets.token_hex(24),
                MINIO_PRIVATE_BUCKET=os.environ["JD_QA_PRIVATE_BUCKET"])


def start_child(role, port, cert, key):
    from backend.providers.registry import ADAPTERS, ProviderRegistry

    ADAPTERS.update({"qa-authorized": AuthorizationRequiredProvider, "qa-simulated": BrowserProvider})
    if role == "worker":
        from backend.worker import main

        main()
        return

    class BrowserRegistry(ProviderRegistry):
        def catalog(self, refresh=False):
            result = super().catalog(refresh)
            for provider in result["providers"]:
                provider["simulation_only"] = is_simulated_provider(self.providers[provider["id"]])
            return result

    # Advertise the explicit fixture-only bypass through the real model route.
    import backend.providers.registry
    import uvicorn

    backend.providers.registry.ProviderRegistry = BrowserRegistry
    uvicorn.run("backend.app:app", host=LOOPBACK, port=port, access_log=False,
                ssl_certfile=cert, ssl_keyfile=key)


def expire_grant(grant_id):
    with Store().database() as connection, connection.cursor() as cursor:
        cursor.execute("UPDATE execution_authorizations SET expires_at=now()-interval '1 second' WHERE id=%s",
                       (str(UUID(grant_id)),))
        assert cursor.rowcount == 1


def verify_persistence(root):
    events = [json.loads(line) for line in (root / "provider-events.jsonl").read_text().splitlines()]
    assert sorted((event["operation"], event["subject"]) for event in events) == [
        ("submit", "qa-authorized-model"), ("submit", "qa-authorized-model"),
        ("submit", "qa-simulated-model"), ("submit", "qa-simulated-model"),
    ], events
    with Store().database() as connection, connection.cursor() as cursor:
        cursor.execute("""SELECT j.request->>'provider_id', u.role, j.status, j.project_id_uuid IS NOT NULL,
                                 j.authorization_consumed, a.project_id=j.project_id_uuid,
                                 approver.role, a.used_calls, a.used_images
                          FROM generation_jobs j JOIN users u ON u.id=j.requested_by
                          LEFT JOIN execution_authorizations a ON a.id=j.authorization_id
                          LEFT JOIN users approver ON approver.id=a.approved_by
                          ORDER BY j.request->>'provider_id', u.role""")
        assert cursor.fetchall() == [
            ("qa-authorized", "operator", "succeeded", True, True, True, "owner", 1, 2),
            ("qa-authorized", "operator", "succeeded", True, True, True, "owner", 1, 2),
            ("qa-simulated", "operator", "succeeded", True, False, None, None, None, None),
            ("qa-simulated", "owner", "succeeded", True, False, None, None, None, None),
        ]
        cursor.execute("SELECT DISTINCT storage_location FROM generation_assets")
        assert cursor.fetchall() == [("private",)]
    print("PostgreSQL and provider log confirm three operator jobs and one owner job, each submitted once, with private assets and two grants charged once for two images each.")


def run(root, browser, evidence, history):
    port = local_port()
    origin = f"https://{LOOPBACK}:{port}"
    env = configure(root, origin)
    cert, key = loopback_certificate(root, env)
    reference = root / "reference.png"
    reference.write_bytes(image_bytes())
    with Store().database() as connection, connection.cursor() as cursor:
        migrate(cursor)
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Browser acceptance requires node on PATH")
    if evidence:
        evidence.mkdir(parents=True, exist_ok=True)

    with ExitStack() as services, httpx.Client(base_url=origin, trust_env=False, timeout=2,
                                               verify=ssl.create_default_context(cafile=str(cert))) as client:
        def start(role):
            command = [sys.executable, "-B", "-m", MODULE, "--child", role, "--port", str(port),
                       "--cert", cert, "--key", key]
            return services.enter_context(service(command, env, root / f"workbench-{role}.log", cwd=REPO))

        def ready():
            try:
                result = client.get("/api/system/health", headers={"Authorization": "Bearer " + env["JD_HEALTH_TOKEN"]})
                return result.status_code == 200
            except httpx.TransportError:
                return False

        web = start("web")
        start("worker")
        await_ready(web, "Workbench Web and Worker", ready)
        command = [node, REPO / "scripts/testing/workbench_browser_acceptance.cjs",
                   origin, browser, reference, sys.executable]
        if history:
            # The isolated bucket is still empty. Restore it only after the Worker caches the response.
            with closing(s3_client(env)) as s3:
                s3.delete_bucket(Bucket=env["JD_QA_PRIVATE_BUCKET"])
        command.extend([evidence or "", "history" if history else "workbench"])
        subprocess.run(command, env=env, cwd=REPO, timeout=120, check=True)
        if history:
            events = [json.loads(line) for line in (root / "provider-events.jsonl").read_text().splitlines()]
            assert [(e["operation"], e["subject"]) for e in events] == [("submit", "qa-authorized-model")]
            with Store().database() as connection, connection.cursor() as cursor:
                cursor.execute("""SELECT j.status, j.remote_id, a.storage_location, g.used_calls, g.used_images
                    FROM generation_jobs j LEFT JOIN generation_assets a ON a.job_id=j.id
                    LEFT JOIN execution_authorizations g ON g.id=j.authorization_id""")
                assert cursor.fetchall() == [("succeeded", "workbench-fixture", "private", 1, 1)]
            print("Verified one provider submission, one private output, one call and one image charged.")
        else:
            verify_persistence(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--browser", type=Path)
    mode.add_argument("--child", choices=("web", "worker"), help=argparse.SUPPRESS)
    mode.add_argument("--expire-grant", help=argparse.SUPPRESS)
    mode.add_argument("--restore-private", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--history", action="store_true", help="exercise cancelled project recovery")
    parser.add_argument("--evidence", type=Path, help="optional output directory for synthetic screenshots")
    parser.add_argument("--port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--cert", help=argparse.SUPPRESS)
    parser.add_argument("--key", help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = require_fixture()
    if args.child:
        start_child(args.child, args.port, args.cert, args.key)
    elif args.expire_grant:
        expire_grant(args.expire_grant)
    elif args.restore_private:
        with closing(s3_client(os.environ)) as s3:
            s3.create_bucket(Bucket=os.environ["JD_QA_PRIVATE_BUCKET"])
    else:
        run(root, args.browser.resolve(strict=True), args.evidence, args.history)


if __name__ == "__main__":
    main()
