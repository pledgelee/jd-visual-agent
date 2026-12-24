"""T-22. Synthetic directory responses only, never call a live service."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

from backend.providers.registry import ProviderRegistry
from backend.settings import ProviderConfig, load_providers


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.config = ProviderConfig("one", "One", "https://one.invalid", "openai_images", "ONE_KEY")
        self.enterContext(patch.dict(os.environ, {"ONE_KEY": "fixture", "TWO_KEY": "other"}))
        self.rows = [{"id": "shared-v2", "supported_endpoint_types": ["image-generation"]}]
        self.requests = []

        def respond(client, request, **kwargs):
            self.assertEqual((request.method, request.url.path), ("GET", "/v1/models"))
            self.requests.append(request.url.host)
            if self.rows is None:
                return httpx.Response(503, text="sensitive")
            return httpx.Response(200, json={"data": self.rows})

        self.enterContext(patch.object(httpx.Client, "send", respond))

    def test_failed_refresh_blocks_stale_models_and_preserves_last_success_until_recovery(self):
        registry = ProviderRegistry([self.config])
        first = registry.catalog()
        self.assertTrue(first["providers"][0].get("last_success_at"))
        self.assertEqual(registry.catalog(), first)
        self.rows = None
        failed = registry.catalog(refresh=True)
        self.assertEqual(failed["models"], [])
        self.assertNotIn("sensitive", str(failed))
        self.assertTrue(failed["providers"][0]["error"])
        self.assertEqual(failed["providers"][0]["last_success_at"], first["providers"][0]["last_success_at"])
        with self.assertRaises(ValueError):
            registry.model("one", "shared-v2")
        self.rows = [{"id": "replacement", "supported_endpoint_types": ["image-generation"]}]
        recovered = registry.catalog(refresh=True)
        self.assertIsNone(recovered["providers"][0]["error"])
        self.assertEqual([model["id"] for model in recovered["models"]], ["replacement"])
        self.assertEqual(self.requests, ["one.invalid"] * 3)

    def test_toml_model_identity_and_manual_access_are_provider_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "providers.toml"
            path.write_text("""
[[providers]]
id = "one"
name = "One"
base_url = "https://one.invalid"
adapter = "openai_images"
api_key_env = "ONE_KEY"
models = ["hidden"]

[[providers]]
id = "two"
name = "Two"
base_url = "https://two.invalid"
adapter = "openai_images"
api_key_env = "TWO_KEY"
discover = false
models = ["shared-v2"]
qualities = ["medium"]
[providers.model_options."shared-v2"]
manual_authorized = true
max_count = 1
""", encoding="utf-8")
            with patch.dict(os.environ, {"JD_PROVIDER_CONFIG": str(path)}):
                registry = ProviderRegistry(load_providers())
        self.assertEqual([(m["provider_id"], m["id"], m["qualities"]) for m in registry.catalog()["models"]],
                         [("one", "shared-v2", ["low"]), ("two", "shared-v2", ["medium"])])
        with self.assertRaises(ValueError):
            registry.model("one", "hidden")
        self.assertEqual(registry.model("two", "shared-v2").max_count, 1)
        with patch.dict(os.environ, {"TWO_KEY": ""}):
            result = registry.catalog(True, "two")
            self.assertEqual(result["models"], [])
            self.assertTrue(result["providers"][0]["error"])
        self.assertEqual(self.requests, ["one.invalid"])

    def test_exact_verified_combinations_are_distinct_from_configured_ranges(self):
        config = replace(self.config, operations=("generate", "edit"), qualities=("low", "high"),
                         model_options={"shared-v2": {
                             "max_count": 2,
                             "combinations": [
                                 {"operation": "generate", "size": "1024x1024", "quality": "low"},
                                 {"operation": "edit", "size": "1024x1024", "quality": "high", "max_count": 1},
                             ],
                             "verified_combinations": [
                                 {"operation": "generate", "size": "1024x1024", "quality": "low", "count": 1},
                             ],
                         }})
        model = ProviderRegistry([config]).catalog()["models"][0]
        self.assertEqual(model["declared_capabilities"], ["image-generation"])
        self.assertEqual([(row["operation"], row["quality"], row["max_count"], row["reference_required"])
                          for row in model.get("combinations", [])],
                         [("generate", "low", 2, False), ("edit", "high", 1, True)])
        self.assertEqual(len(model["verified_combinations"]), 1)
        self.assertEqual(model["verified_combinations"][0]["count"], 1)
        self.assertEqual((model["pricing_status"], model["terms_status"]), ("unknown", "unverified"))

    def test_rejects_a_verified_claim_outside_the_enabled_combinations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "providers.toml"
            path.write_text("""
[[providers]]
id = "one"
name = "One"
base_url = "https://one.invalid"
adapter = "openai_images"
api_key_env = "ONE_KEY"
qualities = ["low", "high"]
[providers.model_options."shared-v2"]
combinations = [{operation="generate", size="1024x1024", quality="low", max_count=1}]
verified_combinations = [{operation="generate", size="1024x1024", quality="high", count=1}]
""", encoding="utf-8")
            with patch.dict(os.environ, {"JD_PROVIDER_CONFIG": str(path)}):
                with self.assertRaisesRegex(ValueError, "verified_combinations"):
                    load_providers()
                path.write_text(path.read_text(encoding="utf-8").replace('quality="high"', 'quality="low"'),
                                encoding="utf-8")
                self.assertEqual(len(load_providers()), 1)

    def test_overlapping_refresh_shares_a_fetch_without_blocking_a_different_service(self):
        started = threading.Event()
        finish = threading.Event()
        calls = []
        registry = ProviderRegistry([self.config, replace(self.config, id="two", base_url="https://two.invalid")])

        def directory(client, request, **kwargs):
            calls.append(request.url.host)
            if request.url.host == "one.invalid":
                started.set()
                if not finish.wait(5):
                    raise AssertionError("independent directory was blocked")
            return httpx.Response(200, json={"data": self.rows})

        with patch.object(httpx.Client, "send", directory), ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(registry.catalog, True, "one")
            self.assertTrue(started.wait(5))
            second = pool.submit(registry.catalog, True, "one")
            try:
                self.assertEqual(pool.submit(registry.catalog, True, "two").result(4)["models"][0]["provider_id"], "two")
            finally:
                finish.set()
            self.assertEqual(first.result(), second.result())
        self.assertEqual(calls, ["one.invalid", "two.invalid"])

    def test_video_uses_declared_duration_and_frame_rates_and_async_capability(self):
        from backend.providers.base import ModelInfo
        video = ModelInfo("two", "clip", "video", ["generate"], ["16:9"], ["standard"],
                          async_supported=True, durations=[5, 10], frame_rates=[24, 30], max_count=1)
        request = dict(provider_id="two", model="clip", modality="video", operation="generate",
                       size="16:9", quality="standard", count=1, duration=5, frame_rate=24)
        self.assertTrue(video.accepts(request))
        self.assertFalse(video.accepts({**request, "frame_rate": 60}))
        self.assertFalse(video.accepts({**request, "duration": 12}))
        self.assertFalse(video.accepts({**request, "modality": "image"}))
