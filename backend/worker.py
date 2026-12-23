from dataclasses import asdict
import json
import logging
from pathlib import Path
import threading
import uuid

from backend.media import MEDIA_EXTENSIONS, inspect_output, output_bytes
from backend.providers.base import GenerationRequest, ProviderError, ProviderResult
from backend.providers.registry import ProviderRegistry
from backend.settings import DATA_DIR, load_providers
from backend.store import Store


logger = logging.getLogger("jdvisual.worker")


class Worker:
    def __init__(self, store: Store, registry: ProviderRegistry, data_dir: Path = DATA_DIR):
        self.store = store
        self.registry = registry
        self.spool = data_dir / "responses"
        self.spool.mkdir(parents=True, exist_ok=True)
        self.id = str(uuid.uuid4())
        self.stop = threading.Event()

    def response_path(self, job_id: str) -> Path:
        return self.spool / (str(uuid.UUID(job_id)) + ".json")

    def save_response(self, job_id: str, result: ProviderResult):
        target = self.response_path(job_id)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(result), ensure_ascii=False), encoding="utf-8")
        temporary.replace(target)

    def renew_lease(self, job_id: str, finished: threading.Event):
        while not finished.wait(30):
            try:
                self.store.renew(job_id, self.id)
            except Exception:
                logger.error("Could not renew job lease %s", job_id)

    def run_once(self) -> bool:
        job = self.store.claim(self.id)
        if not job:
            return False
        job_id = job["id"]
        response_received = False
        finished = threading.Event()
        lease_thread = threading.Thread(target=self.renew_lease, args=(job_id, finished), daemon=True)
        lease_thread.start()
        try:
            payload = job["request"]
            cached = self.response_path(job_id)
            if cached.is_file():
                result = ProviderResult(**json.loads(cached.read_text(encoding="utf-8")))
            else:
                config = self.registry.configs[payload["provider_id"]]
                if config.base_url != payload["provider_base_url"] or config.adapter != payload["adapter"]:
                    raise ProviderError("服务商配置已变更，请核对原任务的接口与模型")
                provider = self.registry.providers[payload["provider_id"]]
                if job["remote_id"]:
                    result = provider.poll(job["remote_id"])
                else:
                    reference = None
                    if payload.get("reference_asset_id"):
                        asset = self.store.asset(payload["reference_asset_id"])
                        if not asset:
                            raise ProviderError("参考图不存在")
                        reference = (self.store.read_asset(asset), asset["mime"])
                    request = GenerationRequest(**{key: payload[key] for key in GenerationRequest.__dataclass_fields__})
                    result = provider.submit(request, reference)
                response_received = True
                if result.status == "succeeded":
                    self.save_response(job_id, result)
            if result.status == "pending":
                if not result.remote_id:
                    raise ProviderError("异步服务未返回任务编号", uncertain=True)
                self.store.update_job(job_id, "waiting", remote_id=result.remote_id, usage=result.usage)
                return True
            response_received = True
            if not result.outputs:
                raise ValueError("上游结果中没有可保存的产物")
            for index, output in enumerate(result.outputs):
                asset_id = str(uuid.uuid5(uuid.UUID(job_id), str(index)))
                if self.store.asset(asset_id):
                    continue
                content = output_bytes(output, payload["modality"])
                mime, metadata = inspect_output(content, payload["modality"])
                extension = MEDIA_EXTENSIONS[mime]
                key = f"generation/{job_id}/{index + 1}.{extension}"
                self.store.save_asset(asset_id, key, mime, content, job_id=job_id, metadata={**metadata, "provider_id": payload["provider_id"], "model": payload["model"], "operation": payload["operation"]})
            self.store.update_job(job_id, "succeeded", remote_id=result.remote_id, usage=result.usage)
        except ProviderError as error:
            self.store.update_job(job_id, "uncertain" if error.uncertain else "failed", error=str(error))
        except Exception:
            status = "save_failed" if response_received else "uncertain"
            message = "结果保存失败，可恢复保存已有响应" if response_received else "执行中断，请核对供应商使用记录后再处理"
            self.store.update_job(job_id, status, error=message)
            logger.error("Generation job %s ended with %s", job_id, status)
        finally:
            finished.set()
            lease_thread.join(timeout=1)
        return True

    def run(self):
        while not self.stop.is_set():
            try:
                did_work = self.run_once()
            except Exception:
                logger.error("Generation worker cannot access job store")
                did_work = False
            if not did_work:
                self.stop.wait(2)


def main():
    logging.basicConfig(level=logging.INFO)
    store = Store()
    store.initialize()
    worker = Worker(store, ProviderRegistry(load_providers()))
    try:
        worker.run()
    except KeyboardInterrupt:
        worker.stop.set()


if __name__ == "__main__":
    main()
