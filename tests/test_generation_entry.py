import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.settings import ROOT
from ops.start_generation import open_workbench_when_ready


class FilePrototypeHealthTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()

    def test_file_prototype_can_read_service_identity(self):
        response = self.client.get('/api/health', headers={'Origin': 'null'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'ok', 'service': 'jd-visual-generation'})
        self.assertEqual(response.headers['access-control-allow-origin'], 'null')
        self.assertNotIn('access-control-allow-credentials', response.headers)

    def test_local_network_health_preflight_is_allowed(self):
        response = self.client.options('/api/health', headers={
            'Origin': 'null',
            'Access-Control-Request-Method': 'GET',
            'Access-Control-Request-Private-Network': 'true'
        })
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.headers['access-control-allow-private-network'], 'true')
        self.assertEqual(response.headers['access-control-allow-origin'], 'null')

    def test_file_origin_cannot_read_session_or_submit_generation(self):
        response = self.client.get('/api/session', headers={'Origin': 'null'})
        self.assertEqual(response.status_code, 403)
        response = self.client.post('/api/jobs', json={}, headers={'Origin': 'null'})
        self.assertEqual(response.status_code, 403)

    def test_other_web_origin_cannot_read_health(self):
        response = self.client.get('/api/health', headers={'Origin': 'https://example.com'})
        self.assertEqual(response.status_code, 403)

    def test_readiness_does_not_disclose_diagnostics_without_ops_token(self):
        response = self.client.get('/api/system/health')
        self.assertEqual(response.status_code, 401)

    def test_workbench_static_routes_do_not_expose_the_frontend_directory(self):
        self.assertEqual(self.client.get("/generation-static/generation.js").status_code, 200)
        self.assertEqual(self.client.get("/generation-static/generation.css").status_code, 200)
        self.assertEqual(self.client.get("/generation-static/generation.html").status_code, 404)

    def test_account_entry_only_serves_the_vite_build(self):
        self.assertEqual(self.client.get("/").content, (ROOT / "docs/京东新品视觉智能体-V1产品原型.html").read_bytes())
        self.assertEqual(self.client.get("/generation").content, (ROOT / "frontend/generation.html").read_bytes())
        with tempfile.TemporaryDirectory() as directory, patch("backend.app.ROOT", Path(directory)):
            frontend = Path(directory) / "frontend"
            (frontend / "dist/assets").mkdir(parents=True)
            (frontend / "index.html").write_text("source")
            (frontend / "dist/index.html").write_text("built")
            (frontend / "dist/assets/bundle.js").write_text("bundle")
            client = TestClient(create_app())
            try:
                self.assertEqual(client.get("/app").text, "built")
                self.assertEqual(client.get("/app/").text, "built")
                self.assertEqual(client.get("/app/assets/bundle.js").text, "bundle")
                self.assertEqual(client.get("/app/src/main.tsx").status_code, 404)
            finally:
                client.close()


class ServerAccessTests(unittest.TestCase):
    def test_runtime_directory_cannot_be_under_the_frontend_tree(self):
        with patch.dict(os.environ, {"JD_RUNTIME_MODE": "local", "JD_GENERATION_DATA": str(ROOT / "frontend/state")}):
            with self.assertRaisesRegex(ValueError, "outside static"):
                create_app()

    def test_site_requires_its_own_credentials_and_keeps_workbench_token_across_restart(self):
        environment = {
            "JD_RUNTIME_MODE": "server",
            "JD_PUBLIC_ORIGIN": "https://workbench.example.test",
            "JD_GENERATION_DATA": os.environ.get("JD_GENERATION_DATA", tempfile.gettempdir()),
            "JD_WORKBENCH_USERNAME": "isolated",
            "JD_WORKBENCH_PASSWORD": "isolated-password",
            "JD_SESSION_TOKEN": "fixed-workbench-token",
            "JD_HEALTH_TOKEN": "separate-ops-token",
        }
        with patch.dict(os.environ, environment):
            origin = environment["JD_PUBLIC_ORIGIN"]
            auth = ("isolated", "isolated-password")
            with TestClient(create_app(), base_url=origin) as client:
                self.assertEqual(client.get("/api/health").status_code, 200)
                self.assertEqual(client.get("/api/assets/4c1b44dc-0960-4f12-8e0d-ece8e5c25de6").status_code, 401)
                session = client.get("/api/session", auth=auth)
                self.assertEqual(session.status_code, 200)
            with TestClient(create_app(), base_url=origin) as client:
                restored = client.get("/api/session", auth=auth)
                self.assertEqual(restored.status_code, 200)
                self.assertEqual(restored.json(), session.json())

    def test_shared_server_credentials_cannot_authorize_a_network_model_call(self):
        environment = {
            "JD_RUNTIME_MODE": "server",
            "JD_PUBLIC_ORIGIN": "https://workbench.example.test",
            "JD_GENERATION_DATA": os.environ.get("JD_GENERATION_DATA", tempfile.gettempdir()),
            "JD_WORKBENCH_USERNAME": "isolated",
            "JD_WORKBENCH_PASSWORD": "isolated-password",
            "JD_SESSION_TOKEN": "fixed-workbench-token",
            "JD_HEALTH_TOKEN": "separate-ops-token",
        }
        with (
            patch.dict(os.environ, environment),
            patch("backend.app.Store.check_schema"),
            patch("backend.app.Store.job_by_request", return_value=None),
            patch("backend.app.ProviderRegistry.model", side_effect=ValueError("not configured")) as model,
            TestClient(create_app(), base_url=environment["JD_PUBLIC_ORIGIN"]) as client,
        ):
            response = client.post(
                "/api/jobs", auth=("isolated", "isolated-password"), headers={"X-JD-Session": "fixed-workbench-token"},
                json={"provider_id": "test-network", "model": "test", "prompt": "test",
                      "idempotency_key": "4c1b44dc-0960-4f12-8e0d-ece8e5c25de6"},
            )
        self.assertEqual(response.status_code, 403)
        model.assert_not_called()


class BrowserStartupTests(unittest.TestCase):
    def test_browser_opens_only_after_verified_health(self):
        body = io.BytesIO(json.dumps({'status': 'ok', 'service': 'jd-visual-generation'}).encode())
        with patch('ops.start_generation.urllib.request.urlopen', return_value=body) as request:
            with patch('ops.start_generation.webbrowser.open') as open_browser:
                open_workbench_when_ready('http://127.0.0.1:8765', threading.Event())
        request.assert_called_once_with('http://127.0.0.1:8765/api/health', timeout=1)
        open_browser.assert_called_once_with('http://127.0.0.1:8765/generation', new=2)

    def test_browser_stays_closed_when_startup_has_stopped(self):
        stop = threading.Event()
        stop.set()
        with patch('ops.start_generation.webbrowser.open') as open_browser:
            open_workbench_when_ready('http://127.0.0.1:8765', stop)
        open_browser.assert_not_called()


if __name__ == '__main__':
    unittest.main()
