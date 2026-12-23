import io
import json
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app import create_app
from ops.start_generation import open_workbench_when_ready


class FilePrototypeHealthTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()

    def test_file_prototype_can_read_service_identity(self):
        response = self.client.get('/api/health', headers={'Origin': 'null'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['service'], 'jd-visual-generation')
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
