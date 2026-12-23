from contextlib import asynccontextmanager
import hashlib
import json
import secrets
import threading
import uuid

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.media import MAX_IMAGE_BYTES, MEDIA_EXTENSIONS, inspect_image
from backend.providers.registry import ProviderRegistry
from backend.settings import ROOT, load_providers
from backend.store import Store
from backend.worker import Worker


class JobInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(default="tissuebox-v1", min_length=1, max_length=100)
    provider_id: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)
    modality: str = Field(default="image", pattern="^(image|video)$")
    operation: str = Field(default="generate", pattern="^(generate|edit)$")
    prompt: str = Field(min_length=1, max_length=12000)
    size: str = Field(default="1024x1024", max_length=50)
    quality: str = Field(default="low", max_length=50)
    count: int = Field(default=1, ge=1, le=4)
    reference_asset_id: uuid.UUID | None = None
    idempotency_key: uuid.UUID


def create_app() -> FastAPI:
    store = Store()
    registry = ProviderRegistry(load_providers())
    csrf_token = secrets.token_urlsafe(32)
    worker = Worker(store, registry)

    @asynccontextmanager
    async def lifespan(application):
        store.initialize()
        thread = threading.Thread(target=worker.run, name="generation-worker", daemon=True)
        thread.start()
        yield
        worker.stop.set()
        # 正常关闭时等待当前请求保存结果，停止领取新任务。
        thread.join(timeout=max(config.timeout_seconds for config in registry.configs.values()) + 120)

    app = FastAPI(title="京东新品视觉智能体 · 生成服务", version="0.1.0", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        origin = request.headers.get("origin")
        own_origin = str(request.base_url).rstrip("/")
        file_health_check = request.url.path == "/api/health" and request.method in ("GET", "OPTIONS") and origin == "null"
        if origin and origin != own_origin and not file_health_check:
            return JSONResponse({"detail": "请从本机工作台访问该接口"}, status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            supplied = request.headers.get("x-jd-session", "")
            if not secrets.compare_digest(supplied, csrf_token):
                return JSONResponse({"detail": "会话已更新，请刷新工作台"}, status_code=403)
        response = Response(status_code=204) if file_health_check and request.method == "OPTIONS" else await call_next(request)
        if file_health_check:
            response.headers["Access-Control-Allow-Origin"] = "null"
            response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
            response.headers["Access-Control-Allow-Private-Network"] = "true"
            response.headers["Vary"] = "Origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def public_asset(asset: dict) -> dict:
        return {"id": asset["id"], "mime": asset["mime"], "byte_size": asset["byte_size"], "metadata": asset["metadata"], "url": "/api/assets/" + asset["id"]}

    def public_job(job: dict) -> dict:
        return {
            "id": job["id"], "project_id": job["project_id"], "status": job["status"],
            "request": {key: value for key, value in job["request"].items() if key not in ("provider_base_url", "adapter")},
            "remote_id": job["remote_id"], "usage": job["usage"], "error": job["error"],
            "created_at": job["created_at"], "updated_at": job["updated_at"],
            "assets": [public_asset(asset) for asset in store.assets(job["id"])],
            "can_recover": job["status"] in ("save_failed", "uncertain") and worker.response_path(job["id"]).is_file(),
        }

    @app.get("/api/health")
    def health():
        return {"status": "ok", "service": "jd-visual-generation", "worker": "local"}

    @app.get("/api/session")
    def session():
        return {"token": csrf_token}

    @app.get("/api/models")
    def models(refresh: bool = False):
        return registry.catalog(refresh)

    @app.get("/api/jobs")
    def jobs():
        return {"jobs": [public_job(job) for job in store.jobs()]}

    @app.get("/api/jobs/{job_id}")
    def job(job_id: uuid.UUID):
        record = store.job(str(job_id))
        if not record:
            raise HTTPException(404, "任务不存在")
        return public_job(record)

    @app.post("/api/jobs", status_code=202)
    def create_job(payload: JobInput):
        data = payload.model_dump(mode="json", exclude={"idempotency_key"})
        existing = store.job_by_request(str(payload.idempotency_key))
        if existing:
            original = {key: value for key, value in existing["request"].items() if key not in ("provider_base_url", "adapter")}
            if original != data:
                raise HTTPException(409, "相同请求编号对应了不同参数，请重新建立请求")
            return {"created": False, "job": public_job(existing)}
        try:
            model = registry.model(payload.provider_id, payload.model)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        if payload.modality != model.modality or payload.operation not in model.operations:
            raise HTTPException(400, "当前模型不支持所选媒体类型或操作")
        if payload.size not in model.sizes or payload.quality not in model.qualities:
            raise HTTPException(400, "当前模型不支持所选尺寸或质量")
        if not payload.prompt.strip():
            raise HTTPException(400, "请填写生成要求")
        if payload.operation == "edit":
            if not payload.reference_asset_id or not store.asset(str(payload.reference_asset_id)):
                raise HTTPException(400, "图片编辑需要先选择或上传参考图")
        elif payload.reference_asset_id:
            raise HTTPException(400, "有参考图时请选择图片编辑")
        config = registry.configs[payload.provider_id]
        data.update({"provider_base_url": config.base_url, "adapter": config.adapter})
        fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        try:
            record, created = store.create_job(data, str(payload.idempotency_key), fingerprint)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return {"created": created, "job": public_job(record)}

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: uuid.UUID):
        if not store.cancel_job(str(job_id)):
            raise HTTPException(409, "只有尚未执行的任务可取消，已提交请求需等待原结果")
        return {"status": "cancelled"}

    @app.post("/api/jobs/{job_id}/recover")
    def recover(job_id: uuid.UUID):
        if not worker.response_path(str(job_id)).is_file():
            raise HTTPException(409, "当前任务未保存上游响应，请先核对供应商使用记录")
        if not store.recover_job(str(job_id)):
            raise HTTPException(409, "该任务当前无需恢复")
        return {"status": "queued", "action": "save_existing_response"}

    @app.post("/api/assets", status_code=201)
    async def upload_asset(request: Request):
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > MAX_IMAGE_BYTES:
                raise HTTPException(413, "参考图超过 30 MB")
        try:
            mime, metadata = inspect_image(bytes(data))
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        asset_id = str(uuid.uuid4())
        extension = MEDIA_EXTENSIONS[mime]
        asset = store.save_asset(asset_id, f"generation/references/{asset_id}.{extension}", mime, bytes(data), metadata=metadata)
        return public_asset(asset)

    @app.get("/api/assets/{asset_id}")
    def asset(asset_id: uuid.UUID, download: bool = False):
        record = store.asset(str(asset_id))
        if not record:
            raise HTTPException(404, "素材不存在")
        extension = MEDIA_EXTENSIONS[record["mime"]]
        headers = {"Content-Disposition": f'attachment; filename="{asset_id}.{extension}"'} if download else {}
        return Response(store.read_asset(record), media_type=record["mime"], headers=headers)

    @app.get("/")
    def prototype():
        return FileResponse(ROOT / "docs/京东新品视觉智能体-V1产品原型.html")

    @app.get("/generation")
    def generation():
        return FileResponse(ROOT / "frontend/generation.html")

    app.mount("/generation-static", StaticFiles(directory=ROOT / "frontend"), name="generation-static")
    return app


app = create_app()
