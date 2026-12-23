from contextlib import asynccontextmanager
import hashlib
import json
import logging
import os
import secrets
import threading
from urllib.parse import urlsplit
import uuid

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
import psycopg2
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.concurrency import run_in_threadpool

from backend.account_routes import authorize_export, create_accounts_router, csrf_token as session_csrf, valid_write
from backend.accounts import Accounts
from backend.event_routes import create_events_router, request_id_for
from backend.events import ErrorCode, EventContext, SystemComponent
from backend.media import MAX_IMAGE_BYTES, MEDIA_EXTENSIONS, inspect_image
from backend.migrations import SchemaMismatch
from backend.providers.base import is_simulated_provider
from backend.providers.registry import ProviderRegistry
from backend.settings import ROOT, generation_storage, load_providers, runtime_data_dir, server_mode
from backend.store import StorageUnavailable, Store
from backend.worker import Worker, response_path


logger = logging.getLogger("jdvisual.web")


def has_credentials(request: Request, scheme: str, expected: bytes) -> bool:
    provided_scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    return bool(expected) and provided_scheme.lower() == scheme and secrets.compare_digest(
        supplied.encode("utf-8"), expected,
    )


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
    server = server_mode()
    data_dir = runtime_data_dir()
    health_token = os.environ.get("JD_HEALTH_TOKEN", "").encode("utf-8")
    csrf_token = secrets.token_urlsafe(32)
    allowed_hosts = ["127.0.0.1", "localhost", "testserver"]
    public_origin = ""
    if server:
        public_origin = os.environ.get("JD_PUBLIC_ORIGIN", "").rstrip("/")
        origin = urlsplit(public_origin)
        if origin.scheme != "https" or not origin.hostname or origin.path or origin.query or origin.fragment or origin.username is not None:
            raise ValueError("JD_PUBLIC_ORIGIN must be the site's HTTPS origin")
        allowed_hosts = [origin.hostname]
        if not health_token:
            raise ValueError("Set JD_HEALTH_TOKEN")
    schema_checked = False

    def require_schema():
        nonlocal schema_checked
        if not schema_checked:
            store.check_schema()
            schema_checked = True

    @asynccontextmanager
    async def lifespan(application):
        if server:
            yield
            return
        worker = Worker(store, registry, data_dir)
        thread = threading.Thread(target=worker.run, name="generation-worker", daemon=True)
        thread.start()
        try:
            yield
        finally:
            worker.stop.set()
            # 正常关闭时等待当前请求保存结果，停止领取新任务。
            thread.join(timeout=max(config.timeout_seconds for config in registry.configs.values()) + 120)

    app = FastAPI(title="京东新品视觉智能体 · 生成服务", version="0.1.0", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts, www_redirect=False)
    app.state.public_origin = public_origin

    def diagnostic_id(request: Request) -> str:
        return str(request_id_for(request))

    @app.exception_handler(StorageUnavailable)
    async def storage_unavailable(request, error):
        incident = diagnostic_id(request)
        logger.warning("Storage unavailable request_id=%s", incident)
        await run_in_threadpool(
            store.record_system_error, EventContext(request_id_for(request)),
            SystemComponent.OBJECT_STORAGE, ErrorCode.STORAGE_UNAVAILABLE,
        )
        return JSONResponse({"detail": str(error), "request_id": incident}, status_code=503)

    @app.exception_handler(psycopg2.Error)
    async def database_unavailable(request, error):
        incident = diagnostic_id(request)
        logger.warning("Database operation failed request_id=%s", incident)
        return JSONResponse({"detail": "任务库暂不可用", "request_id": incident}, status_code=503)

    @app.exception_handler(SchemaMismatch)
    async def schema_unavailable(request, error):
        incident = diagnostic_id(request)
        logger.warning("Database schema not ready request_id=%s", incident)
        return JSONResponse({"detail": "任务库未就绪，请检查迁移状态", "request_id": incident}, status_code=503)

    def current_access(request: Request):
        cookie = request.cookies.get("jd_session")
        if not cookie:
            return None
        with store.database() as connection:
            accounts = Accounts(connection, request_id_for(request))
            if accounts.authenticate(cookie):
                return accounts.access()

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        request_id = diagnostic_id(request)
        path = request.url.path
        write = request.method not in ("GET", "HEAD", "OPTIONS")
        origin = request.headers.get("origin")
        own_origin = public_origin or str(request.base_url).rstrip("/")
        file_health_check = not server and path == "/api/health" and not write and origin == "null"
        workbench = path.startswith(("/api/jobs", "/api/assets", "/api/models", "/api/session",
                                     "/generation")) and not path.endswith("/events")
        response = None
        if not write and origin and origin != own_origin and not file_health_check:
            response = JSONResponse({"detail": "请从工作台站点访问该接口"}, status_code=403)
        elif server and workbench:
            try:
                access = await run_in_threadpool(current_access, request)
                if not access:
                    raise HTTPException(401, "请先登录")
                if access.role != "owner":
                    raise HTTPException(403, "当前账号无权访问独立工作台")
                if write and not valid_write(request):
                    raise HTTPException(403, "请刷新页面后重试")
            except HTTPException as error:
                response = JSONResponse({"detail": error.detail, "request_id": request_id},
                                        status_code=error.status_code)
            except psycopg2.Error as error:
                response = await database_unavailable(request, error)
        elif not server and workbench and write:
            supplied = request.headers.get("x-jd-session", "")
            if (origin and origin != own_origin) or not secrets.compare_digest(supplied.encode(), csrf_token.encode()):
                response = JSONResponse({"detail": "会话已更新，请刷新工作台"}, status_code=403)
        if response is None:
            response = Response(status_code=204) if file_health_check and request.method == "OPTIONS" else await call_next(request)
        if file_health_check:
            response.headers["Access-Control-Allow-Origin"] = "null"
            response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
            response.headers["Access-Control-Allow-Private-Network"] = "true"
            response.headers["Vary"] = "Origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Request-ID"] = request_id
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def public_asset(asset: dict) -> dict:
        return {"id": asset["id"], "mime": asset["mime"], "byte_size": asset["byte_size"], "metadata": asset["metadata"], "url": "/api/assets/" + asset["id"]}

    def has_cached_response(job_id: str) -> bool:
        try:
            cache_id = str(uuid.UUID(job_id))
        except ValueError:
            return False
        return response_path(data_dir, cache_id).is_file()

    def public_job(job: dict) -> dict:
        return {
            "id": job["id"], "project_id": job["project_id"], "status": job["status"],
            "request": {key: value for key, value in job["request"].items() if key not in ("provider_base_url", "adapter")},
            "remote_id": job["remote_id"], "usage": job["usage"], "error": job["error"],
            "created_at": job["created_at"], "updated_at": job["updated_at"],
            "assets": [public_asset(asset) for asset in store.assets(job["id"])],
            "can_recover": job["status"] in ("save_failed", "uncertain") and (
                job.get("remote_pollable") or has_cached_response(job["id"])
            ),
        }

    @app.get("/api/health")
    def health():
        return {"status": "ok", "service": "jd-visual-generation"}

    @app.get("/api/system/health")
    def readiness(request: Request):
        if not has_credentials(request, "bearer", health_token):
            raise HTTPException(401, "需要诊断访问凭证", headers={"WWW-Authenticate": "Bearer"})
        result = store.runtime_status()
        storage_status = {"public": store.storage_status("public")}
        if generation_storage() == "private":
            storage_status["private"] = store.storage_status("private")
        result["storage"] = storage_status
        ready = all(result[key] == "ok" for key in ("database", "schema", "worker"))
        ready = ready and all(status == "ok" for status in storage_status.values())
        result["status"] = "ready" if ready else "degraded"
        result["request_id"] = diagnostic_id(request)
        if not ready:
            logger.warning("Readiness degraded request_id=%s database=%s schema=%s worker=%s storage=%s",
                           result["request_id"], result["database"], result["schema"], result["worker"], storage_status)
        return JSONResponse(result, status_code=200 if ready else 503)

    @app.get("/api/session")
    def session(request: Request):
        return {"token": session_csrf(request.cookies["jd_session"]) if server else csrf_token}

    @app.get("/api/models")
    def models(refresh: bool = False):
        return registry.catalog(refresh)

    @app.get("/api/jobs", dependencies=[Depends(require_schema)])
    def jobs():
        return {"jobs": [public_job(job) for job in store.jobs()]}

    @app.get("/api/jobs/{job_id}", dependencies=[Depends(require_schema)])
    def job(job_id: uuid.UUID):
        record = store.job(str(job_id))
        if not record:
            raise HTTPException(404, "任务不存在")
        return public_job(record)

    @app.post("/api/jobs", status_code=202, dependencies=[Depends(require_schema)])
    def create_job(payload: JobInput, request: Request):
        data = payload.model_dump(mode="json", exclude={"idempotency_key"})
        existing = store.job_by_request(str(payload.idempotency_key))
        if existing:
            original = {key: value for key, value in existing["request"].items() if key not in ("provider_base_url", "adapter")}
            if original != data:
                raise HTTPException(409, "相同请求编号对应了不同参数，请重新建立请求")
            return {"created": False, "job": public_job(existing)}
        if server and not is_simulated_provider(registry.providers.get(payload.provider_id)):
            raise HTTPException(403, "当前服务尚未启用付费调用授权")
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
            record, created = store.create_job(
                data, str(payload.idempotency_key), fingerprint, request_id=request_id_for(request),
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return {"created": created, "job": public_job(record)}

    @app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(require_schema)])
    def cancel(job_id: uuid.UUID):
        if not store.cancel_job(str(job_id)):
            raise HTTPException(409, "只有尚未执行的任务可取消，已提交请求需等待原结果")
        return {"status": "cancelled"}

    @app.post("/api/jobs/{job_id}/recover", dependencies=[Depends(require_schema)])
    def recover(job_id: uuid.UUID):
        from_cache = has_cached_response(str(job_id))
        if not store.recover_job(str(job_id), from_cache=from_cache):
            raise HTTPException(409, "该任务当前无法恢复，请先核对原任务及供应商使用记录")
        return {"status": "queued", "action": "save_existing_response" if from_cache else "poll_existing_request"}

    @app.post("/api/assets", status_code=201, dependencies=[Depends(require_schema)])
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
        storage_location = generation_storage()
        digest = hashlib.sha256(data).hexdigest()
        asset_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"jd-visual:reference:{storage_location}:{digest}"))
        extension = MEDIA_EXTENSIONS[mime]
        asset = await run_in_threadpool(
            store.save_asset, asset_id, f"generation/references/{asset_id}.{extension}", mime, bytes(data),
            metadata=metadata, storage_location=storage_location,
        )
        return public_asset(asset)

    @app.get("/api/assets/{asset_id}", dependencies=[Depends(require_schema)])
    def asset(asset_id: uuid.UUID, download: bool = False):
        record = store.asset(str(asset_id))
        if not record:
            raise HTTPException(404, "素材不存在")
        extension = MEDIA_EXTENSIONS[record["mime"]]
        headers = {"Content-Disposition": f'attachment; filename="{asset_id}.{extension}"'} if download else {}
        return Response(store.read_asset(record), media_type=record["mime"], headers=headers)

    @app.get("/")
    def site_root():
        if server:
            return RedirectResponse("/app")
        return FileResponse(ROOT / "docs/京东新品视觉智能体-V1产品原型.html")

    frontend_build = ROOT / "frontend/dist"

    @app.get("/app", include_in_schema=False)
    @app.get("/app/", include_in_schema=False)
    def account_app():
        index = frontend_build / "index.html"
        if not index.is_file():
            raise HTTPException(503, "账号页面尚未构建，请联系管理员")
        return FileResponse(index, headers={"Cache-Control": "no-cache"})

    if (frontend_build / "assets").is_dir():
        app.mount("/app/assets", StaticFiles(directory=frontend_build / "assets"))

    @app.get("/generation")
    def generation():
        return FileResponse(ROOT / "frontend/generation.html")

    @app.api_route("/generation-static/generation.js", methods=["GET", "HEAD"], include_in_schema=False)
    def generation_js():
        return FileResponse(ROOT / "frontend/generation.js")

    @app.api_route("/generation-static/generation.css", methods=["GET", "HEAD"], include_in_schema=False)
    def generation_css():
        return FileResponse(ROOT / "frontend/generation.css")

    app.include_router(create_accounts_router(store.database))
    app.include_router(create_events_router(store.database, current_access=current_access,
                                            verify_export_csrf=valid_write, authorize_export=authorize_export))
    return app


app = create_app()
