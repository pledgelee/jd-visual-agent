import base64
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

import httpx

from PIL import Image

from backend.media import inspect_image
from backend.providers.base import ProviderError, ProviderResult
from backend.providers.base import GenerationRequest
from backend.providers.openai_images import OpenAIImagesProvider
from backend.settings import ProviderConfig
from backend.worker import Worker


class FakeStore:
    def __init__(self):
        self.record = {
            "id": "4c1b44dc-0960-4f12-8e0d-ece8e5c25de6", "remote_id": None,
            "request": {"project_id": "test", "provider_id": "test", "provider_base_url": "https://example.com", "adapter": "fake", "model": "test-image", "modality": "image", "operation": "generate", "prompt": "test", "size": "1024x1024", "quality": "low", "count": 1},
        }
        self.status = "queued"
        self.saved = {}
        self.fail_storage = False

    def claim(self, worker_id):
        if self.status not in ("queued", "waiting"):
            return None
        self.status = "running"
        return self.record

    def update_job(self, job_id, status, **fields):
        self.status = status
        self.record.update(fields)

    def prepare_job_submission(self, job_id, worker_id):
        pass

    def begin_job_dispatch(self, job_id, worker_id):
        return "test-dispatch"

    def dispatch_handoff(self, job_id, worker_id, dispatch_id):
        return nullcontext(lambda: None)

    def begin_job_poll(self, job_id, worker_id, remote_id):
        return "test-poll"

    def record_submission_receipt(self, job_id, dispatch_id, status, remote_id, usage):
        self.record.update(remote_id=remote_id, usage=usage, remote_pollable=status == "pending" and bool(remote_id))

    def record_poll_receipt(self, job_id, attempt_id, status, usage):
        self.record.update(usage=usage)

    def reconcile_asset_intent(self):
        pass

    def asset(self, asset_id):
        return self.saved.get(asset_id)

    def save_asset(self, asset_id, key, mime, content, **metadata):
        if self.fail_storage:
            raise OSError("simulated storage outage")
        self.saved[asset_id] = {"key": key, "mime": mime, "content": content, **metadata}


class FakeProvider:
    def __init__(self):
        output = BytesIO()
        Image.new("RGB", (16, 16), "blue").save(output, format="PNG")
        self.result = ProviderResult("succeeded", remote_id="request-1", outputs=[{"b64_json": base64.b64encode(output.getvalue()).decode()}])
        self.calls = 0
        self.polls = 0
        self.error = None

    def submit(self, request, reference=None):
        self.calls += 1
        if self.error:
            raise self.error
        return self.result

    def poll(self, remote_id):
        self.polls += 1
        return self.result


class FakeRegistry:
    def __init__(self, provider):
        self.configs = {"test": ProviderConfig("test", "Test", "https://example.com", "fake", "TEST_API_KEY")}
        self.providers = {"test": provider}


class GenerationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = FakeStore()
        self.provider = FakeProvider()
        self.worker = Worker(self.store, FakeRegistry(self.provider), Path(self.directory.name))

    def tearDown(self):
        self.directory.cleanup()

    def test_save_recovery_uses_original_response_without_second_paid_call(self):
        self.store.fail_storage = True
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.store.status, "save_failed")
        self.assertTrue(self.worker.response_path(self.store.record["id"]).is_file())
        self.store.fail_storage = False
        self.store.status = "queued"
        self.assertTrue(self.worker.run_once())
        self.assertEqual(self.store.status, "succeeded")
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(len(self.store.saved), 1)
        self.assertFalse(self.worker.run_once())

    def test_cache_write_failure_preserves_original_request_number_and_usage(self):
        self.provider.result.usage = {"credits": 4}
        # A directory at the final cache path makes the atomic file replacement fail.
        self.worker.response_path(self.store.record["id"]).mkdir()
        self.worker.run_once()
        self.assertEqual(self.store.status, "save_failed")
        self.assertEqual(self.store.record["remote_id"], "request-1")
        self.assertEqual(self.store.record["usage"], {"credits": 4})
        self.assertFalse(self.worker.run_once())
        self.assertEqual(self.provider.calls, 1)

    def test_interrupted_submission_stays_uncertain_without_automatic_retry(self):
        self.provider.error = ProviderError("request interrupted", uncertain=True)
        self.worker.run_once()
        self.assertEqual(self.store.status, "uncertain")
        self.assertFalse(self.worker.run_once())
        self.assertEqual(self.provider.calls, 1)

    def test_recovery_with_missing_cache_cannot_become_a_new_submission(self):
        self.store.record["recover_only"] = True
        self.worker.run_once()
        self.assertEqual(self.store.status, "uncertain")
        self.assertEqual(self.provider.calls, 0)

    def test_server_worker_never_submits_an_unapproved_legacy_queue_item(self):
        with patch.dict(os.environ, {"JD_RUNTIME_MODE": "server"}):
            self.assertTrue(self.worker.run_once())
        self.assertEqual(self.store.status, "failed")
        self.assertEqual(self.provider.calls, 0)

    def test_async_adapter_polls_remote_job_instead_of_resubmitting(self):
        completed = self.provider.result
        self.provider.result = ProviderResult("pending", remote_id="async-1")
        self.worker.run_once()
        self.assertEqual(self.store.status, "waiting")
        self.provider.result = completed
        self.worker.run_once()
        self.assertEqual(self.store.status, "succeeded")
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.provider.polls, 1)

    def test_existing_asset_is_not_uploaded_twice_on_recovery(self):
        self.worker.run_once()
        asset = next(iter(self.store.saved.values()))
        self.assertEqual(inspect_image(asset["content"])[0], "image/png")
        self.store.status = "queued"
        self.store.fail_storage = True
        self.worker.run_once()
        self.assertEqual(self.store.status, "succeeded")
        self.assertEqual(len(self.store.saved), 1)
        self.assertEqual(self.provider.calls, 1)

    def test_changing_provider_address_does_not_send_to_new_endpoint(self):
        self.store.record["request"]["provider_base_url"] = "https://changed.example.com"
        self.worker.run_once()
        self.assertEqual(self.store.status, "failed")
        self.assertEqual(self.provider.calls, 0)


class ImageAdapterTests(unittest.TestCase):
    def setUp(self):
        self.provider = OpenAIImagesProvider(ProviderConfig("test", "Test", "https://example.com/proxy/v1", "openai_images", "TEST_API_KEY"))
        self.request = GenerationRequest("test-image", "image", "generate", "a cup", "1024x1024", "low")

    def run_with_transport(self, callback, action):
        client = httpx.Client(base_url=self.provider.base_url + "/", transport=httpx.MockTransport(callback))
        with patch.object(self.provider, "_client", return_value=client):
            return action()

    def test_generation_preserves_gateway_prefix_and_request_parameters(self):
        def respond(request):
            self.assertEqual(request.url.path, "/proxy/v1/images/generations")
            self.assertIn(b'"model":"test-image"', request.content)
            return httpx.Response(200, json={"data": [{"b64_json": "YWJj"}]})
        result = self.run_with_transport(respond, lambda: self.provider.submit(self.request))
        self.assertEqual(result.outputs, [{"b64_json": "YWJj"}])

    def test_edit_uploads_actual_reference_in_multipart_body(self):
        self.request.operation = "edit"
        def respond(request):
            self.assertEqual(request.url.path, "/proxy/v1/images/edits")
            self.assertIn("multipart/form-data", request.headers["content-type"])
            self.assertIn(b'reference.png', request.content)
            self.assertIn(b'actual-reference-bytes', request.content)
            return httpx.Response(200, json={"data": [{"url": "https://example.com/image.png"}]})
        result = self.run_with_transport(respond, lambda: self.provider.submit(self.request, (b"actual-reference-bytes", "image/png")))
        self.assertEqual(result.status, "succeeded")

    def test_discovery_filters_using_declared_capability(self):
        def respond(request):
            return httpx.Response(200, json={"data": [
                {"id": "actual-image", "supported_endpoint_types": ["image-generation"]},
                {"id": "image-in-name-only", "supported_endpoint_types": ["openai"]},
                {"id": "unknown", "supported_endpoint_types": None},
            ]})
        result = self.run_with_transport(respond, self.provider.list_models)
        self.assertEqual([model.id for model in result], ["actual-image"])

    def test_upstream_failure_is_sanitized_and_never_implicitly_retried(self):
        def respond(request):
            return httpx.Response(500, text="upstream internal credentials and debug output")
        with self.assertRaises(ProviderError) as raised:
            self.run_with_transport(respond, lambda: self.provider.submit(self.request))
        self.assertTrue(raised.exception.uncertain)
        self.assertNotIn("credentials", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
