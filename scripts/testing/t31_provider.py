"""In-process provider substitute used only by the T-31 test children."""

import base64
from io import BytesIO
import json
import os
from pathlib import Path
import time

from PIL import Image

from backend.providers.base import ModelInfo, ProviderError, ProviderResult


SYNC_GATE = "hold-sync-response"


def image_bytes():
    with Image.new("RGB", (12, 12), "white") as image, BytesIO() as output:
        image.save(output, format="PNG")
        return output.getvalue()


class RecordingProvider:
    simulation_only = True

    def __init__(self, config):
        self.config = config
        self.log = Path(os.environ["JD_QA_ROOT"]) / "provider-events.jsonl"

    def list_models(self):
        return [
            ModelInfo(self.config.id, name, "image", ["generate"], ["1024x1024"], ["low"])
            for name in ("sync", "async", "timeout")
        ]

    def record(self, operation, subject):
        event = {"operation": operation, "subject": subject, "pid": os.getpid()}
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")

    @staticmethod
    def success(remote_id):
        payload = base64.b64encode(image_bytes()).decode("ascii")
        return ProviderResult("succeeded", remote_id, [{"b64_json": payload}], {"images": 1})

    def submit(self, request, reference=None):
        self.record("submit", request.model)
        if request.model == "async":
            return ProviderResult("pending", "qa-remote-async", usage={"accepted": 1})
        if request.model == "timeout":
            raise ProviderError("QA synthetic request timed out", uncertain=True)
        gate = self.log.with_name(SYNC_GATE)
        deadline = time.monotonic() + 30
        while gate.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("QA driver did not release the simulated response")
            time.sleep(0.1)
        return self.success("qa-remote-sync")

    def poll(self, remote_id):
        self.record("poll", remote_id)
        return self.success(remote_id)
