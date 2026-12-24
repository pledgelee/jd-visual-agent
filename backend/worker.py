from dataclasses import asdict
import json
import logging
import os
from pathlib import Path
import signal
from tempfile import NamedTemporaryFile
import threading
import time
import uuid

import httpx

from backend.events import ErrorCode, JobPhase
from backend.media import MEDIA_EXTENSIONS, inspect_output, output_bytes
from backend.migrations import SchemaMismatch
from backend.providers.base import GenerationRequest, ModelInfo, ProviderError, ProviderResult, is_simulated_provider
from backend.providers.registry import ProviderRegistry
from backend.providers.versions import original_config
from backend.permissions import ServiceIdentity, reference_in_project
from backend.settings import DATA_DIR, generation_storage, load_providers, runtime_data_dir, server_mode
from backend.store import AuthorizationDenied, LeaseLost, StorageUnavailable, Store


logger = logging.getLogger("jdvisual.worker")


def response_path(data_dir: Path, job_id: str) -> Path:
    return data_dir / "responses" / (str(uuid.UUID(job_id)) + ".json")


class Worker:
    def __init__(self, store: Store, registry: ProviderRegistry, data_dir: Path = DATA_DIR):
        self.store = store
        self.registry = registry
        self.data_dir = data_dir
        (data_dir / "responses").mkdir(parents=True, exist_ok=True, mode=0o700)
        self.id = str(uuid.uuid4())
        self.service_identity = ServiceIdentity(uuid.UUID(self.id))
        self.stop = threading.Event()

    def response_path(self, job_id: str) -> Path:
        return response_path(self.data_dir, job_id)

    @staticmethod
    def read_response(path: Path) -> tuple[ProviderResult, str | None]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        poll_attempt_id = payload.pop("poll_attempt_id", None)
        return ProviderResult(**payload), poll_attempt_id

    def save_response(self, job_id: str, result: ProviderResult, poll_attempt_id: str | None = None) -> ProviderResult:
        target = self.response_path(job_id)
        with NamedTemporaryFile(mode="w", dir=target.parent, encoding="utf-8", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                payload = asdict(result)
                if poll_attempt_id is not None:
                    payload["poll_attempt_id"] = poll_attempt_id
                json.dump(payload, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                stream.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            # Publish only a complete file and keep the first saved response.
            os.link(temporary, target)
        except FileExistsError:
            return self.read_response(target)[0]
        finally:
            temporary.unlink(missing_ok=True)
        return result

    def renew_lease(self, job_id: str, finished: threading.Event):
        while not finished.wait(30):
            try:
                if not self.store.renew(job_id, self.id):
                    return
                self.store.heartbeat(self.id)
            except Exception:
                logger.error("Could not renew job lease %s", job_id)

    def run_once(self) -> bool:
        job = self.store.claim(self.id)
        if not job:
            self.store.reconcile_asset_intent()
            return False
        job_id = job["id"]
        result = None
        reservation = None
        remote_id = job["remote_id"]
        finished = threading.Event()
        lease_thread = threading.Thread(target=self.renew_lease, args=(job_id, finished), daemon=True)
        lease_thread.start()
        try:
            payload = job["request"]
            cached = self.response_path(job_id)
            if cached.is_file():
                result, poll_attempt_id = self.read_response(cached)
                if poll_attempt_id:
                    self.store.record_poll_receipt(job_id, poll_attempt_id, result.status, result.usage)
                elif job.get("dispatch_id") and job["dispatch_receipt_status"] is None:
                    self.store.record_submission_receipt(job_id, job["dispatch_id"], result.status,
                                                         result.remote_id, result.usage)
            elif job.get("recover_only"):
                raise ProviderError("已有响应无法读取，请核对原任务", uncertain=True)
            else:
                if job.get("provider_version_id"):
                    with self.store.database() as connection:
                        config = original_config(connection, job)
                    provider = self.registry.for_version(config)
                else:
                    # Pre-0016 tasks do not carry a reliable credential reference.
                    config = self.registry.configs.get(payload["provider_id"])
                    provider = self.registry.providers.get(payload["provider_id"])
                if not config or config.base_url != payload["provider_base_url"] or config.adapter != payload["adapter"]:
                    raise ProviderError("服务商配置已变更，请核对原任务的接口与模型",
                                        uncertain=bool(job.get("remote_pollable")))
                if job.get("remote_pollable"):
                    if job.get("dispatch_id") and job["dispatch_receipt_status"] is None:
                        self.store.record_submission_receipt(job_id, job["dispatch_id"], "pending", remote_id, job["usage"])
                    attempt_id = self.store.begin_job_poll(job_id, self.id, remote_id)
                    try:
                        result = provider.poll(remote_id)
                    except (ProviderError, httpx.TransportError) as error:
                        if isinstance(error, ProviderError) and not error.uncertain:
                            raise
                        message = str(error) if isinstance(error, ProviderError) else "上游查询暂时中断，将沿原任务编号重试"
                        self.store.update_job(job_id, "waiting", worker_id=self.id, error=message,
                                              error_code=provider_error_code(error))
                        return True
                    try:
                        self.store.record_poll_receipt(job_id, attempt_id, result.status, result.usage)
                    finally:
                        if result.status == "succeeded":
                            result = self.save_response(job_id, result, attempt_id)
                else:
                    project_id = job.get("project_id_uuid")
                    requires_authorization = bool(job.get("authorization_id")) or (
                        server_mode() and not is_simulated_provider(provider)
                    )
                    if requires_authorization and not project_id:
                        raise ProviderError("当前付费调用缺少有效的项目授权")
                    if requires_authorization and not job.get("authorization_id"):
                        raise AuthorizationDenied("authorization_missing")
                    if requires_authorization and not job.get("provider_version_id"):
                        raise AuthorizationDenied("authorization_invalid")
                    if job.get("provider_version_id"):
                        snapshot = payload.get("model_snapshot")
                        if (not snapshot or not ModelInfo(**snapshot).accepts(payload)
                                or (requires_authorization and config.effective_terms() != "verified")):
                            raise AuthorizationDenied("authorization_scope_mismatch")
                    asset = None
                    if payload.get("reference_asset_id"):
                        asset = self.store.asset(payload["reference_asset_id"])
                        if project_id and (not asset or not reference_in_project(asset, project_id)):
                            raise AuthorizationDenied("authorization_scope_mismatch")
                        if not asset:
                            raise ProviderError("参考图不存在")
                    request = GenerationRequest(**{key: payload[key] for key in GenerationRequest.__dataclass_fields__
                                                   if key in payload})
                    self.store.prepare_job_submission(job_id, self.id)
                    if requires_authorization:
                        allowed, reason = self.store.consume_execution_authorization(job_id, self.id, prepared_job=job)
                        if not allowed:
                            raise AuthorizationDenied(reason)
                        reservation = (job["authorization_id"], payload["count"])
                    try:
                        reference = (self.store.read_asset(asset), asset["mime"]) if asset else None
                    except StorageUnavailable:
                        if reservation:
                            self.store.begin_job_dispatch(job_id, self.id)
                            raise AuthorizationDenied(
                                "reference_storage_unavailable", error_code=ErrorCode.STORAGE_UNAVAILABLE,
                            ) from None
                        raise
                    dispatch_id = self.store.begin_job_dispatch(job_id, self.id)
                    submit = provider.submit
                    handoff_scope = {"prepared_job": job, "reservation": reservation} if requires_authorization or project_id else {}
                    with self.store.dispatch_handoff(job_id, self.id, dispatch_id, **handoff_scope) as enter_adapter:
                        enter_adapter()
                        # From this point a provider request may have been made.
                        reservation = None
                        try:
                            result = submit(request, reference)
                        except httpx.TimeoutException as error:
                            raise ProviderError("上游请求超时，请核对供应商使用记录", uncertain=True) from error
                    if result.remote_id is not None and (
                        not isinstance(result.remote_id, str) or not result.remote_id.strip()
                        or not result.remote_id.isprintable() or len(result.remote_id.encode("utf-8")) > 1024
                    ):
                        result.remote_id = None
                    try:
                        self.store.record_submission_receipt(job_id, dispatch_id, result.status, result.remote_id, result.usage)
                    finally:
                        if result.status == "succeeded":
                            result = self.save_response(job_id, result)
            remote_id = remote_id or result.remote_id
            if result.status == "pending":
                if not remote_id:
                    raise ProviderError("异步服务未返回任务编号", uncertain=True)
                self.store.update_job(
                    job_id, "waiting", worker_id=self.id, remote_id=remote_id, usage=result.usage,
                )
                return True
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
                self.store.save_asset(
                    asset_id, key, mime, content, job_id=job_id, worker_id=self.id,
                    storage_location=job.get("output_storage") or generation_storage(),
                    project_id_uuid=job.get("project_id_uuid"),
                    metadata={**metadata, "provider_id": payload["provider_id"], "model": payload["model"], "operation": payload["operation"]},
                )
            self.store.update_job(
                job_id, "succeeded", worker_id=self.id, remote_id=remote_id, usage=result.usage,
                phase=JobPhase.SAVED,
            )
        except ProviderError as error:
            self.store.update_job(
                job_id, "uncertain" if error.uncertain else "failed", worker_id=self.id, error=str(error),
                error_code=provider_error_code(error),
            )
        except AuthorizationDenied as denial:
            self.store.deny_job_submission(job_id, self.id, reservation=reservation, error_code=denial.error_code)
        except LeaseLost:
            logger.warning("Generation job %s no longer belongs to this worker", job_id)
        except Exception:
            status = "save_failed" if result is not None else "uncertain"
            message = "结果保存失败，请检查响应缓存或核对原任务" if result is not None else "执行中断，请核对供应商使用记录后再处理"
            self.store.update_job(job_id, status, worker_id=self.id, error=message,
                                  remote_id=remote_id or (result.remote_id if result else None),
                                  usage=result.usage if result else None,
                                  error_code=ErrorCode.SAVE_FAILED if result else ErrorCode.PROVIDER_FAILED)
            logger.error("Generation job %s ended with %s", job_id, status)
        finally:
            finished.set()
            lease_thread.join(timeout=1)
        return True

    def run(self):
        next_heartbeat = 0.0
        try:
            while not self.stop.is_set():
                try:
                    self.store.check_schema()
                    self.store.heartbeat(self.id)
                    next_heartbeat = time.monotonic() + 10
                    break
                except SchemaMismatch:
                    logger.warning("Generation schema is not ready; run the deployment migration")
                except Exception:
                    logger.error("Generation worker cannot access job store")
                self.stop.wait(5)
            while not self.stop.is_set():
                try:
                    did_work = self.run_once()
                    if time.monotonic() >= next_heartbeat:
                        self.store.heartbeat(self.id)
                        next_heartbeat = time.monotonic() + 10
                except Exception:
                    logger.error("Generation worker cannot access job store")
                    did_work = False
                if not did_work:
                    self.stop.wait(2)
        finally:
            if next_heartbeat:
                try:
                    self.store.clear_heartbeat(self.id)
                except Exception:
                    logger.warning("Could not clear generation worker heartbeat")


def provider_error_code(error: Exception) -> ErrorCode:
    transport = error.__cause__ if isinstance(error, ProviderError) else error
    if isinstance(transport, httpx.TimeoutException):
        return ErrorCode.PROVIDER_TIMEOUT
    if isinstance(transport, httpx.RemoteProtocolError):
        return ErrorCode.PROVIDER_PROTOCOL_ERROR
    return ErrorCode.PROVIDER_FAILED


def main():
    logging.basicConfig(level=logging.INFO)
    worker = Worker(Store(), ProviderRegistry(load_providers()), runtime_data_dir())

    def stop_worker(signum, frame):
        worker.stop.set()

    signal.signal(signal.SIGINT, stop_worker)
    signal.signal(signal.SIGTERM, stop_worker)
    worker.run()


if __name__ == "__main__":
    main()
