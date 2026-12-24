from contextlib import asynccontextmanager
from dataclasses import asdict
import hashlib
import json
import logging
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from urllib.parse import urlsplit
import uuid

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
import psycopg2
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.concurrency import run_in_threadpool

from backend.account_routes import authorize_export, create_accounts_router, csrf_token as session_csrf, valid_write
from backend.accounts import Accounts
from backend.event_routes import create_events_router, request_id_for
from backend.events import ErrorCode, EventContext, SystemComponent
from backend.media import MAX_IMAGE_BYTES, MEDIA_EXTENSIONS, inspect_image
from backend.migrations import SchemaMismatch
from backend.project_routes import project_error, project_router
from backend.projects import ProjectError
from backend.providers.base import is_simulated_provider
from backend.providers.registry import ProviderRegistry
from backend.providers.versions import effective_version
from backend.permissions import (
    MAX_GENERATION_COUNT, ExecutionScope, PermissionDenied, allowed_actions, reference_in_project, require_permission,
)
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
    count: int = Field(default=1, strict=True, ge=1, le=MAX_GENERATION_COUNT)
    duration: int | None = Field(default=None, strict=True, gt=0)
    frame_rate: int | None = Field(default=None, strict=True, gt=0)
    reference_asset_id: uuid.UUID | None = None
    authorization_id: uuid.UUID | None = None
    idempotency_key: uuid.UUID


class ApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_type: str = Field(pattern="^(operator_review|owner_adoption|fact_final|creative_final|budget_final|artifact_final|conflict_resolution|optional_exclusion)$")
    target_type: str = Field(min_length=1, max_length=64)
    target_id: uuid.UUID
    target_version: int | None = Field(default=None, gt=0)
    source_approval_id: uuid.UUID | None = None
    decision: str = Field(default="pending", pattern="^(pending|approved|rejected)$")
    reason: str | None = Field(default=None, max_length=4000)


class AuthorizationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_id: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)
    modality: str = Field(pattern="^(image|video)$")
    operation: str = Field(pattern="^(generate|edit)$")
    size: str = Field(min_length=1, max_length=50)
    quality: str = Field(min_length=1, max_length=50)
    max_calls: int = Field(gt=0, le=1000000)
    max_images: int = Field(gt=0, le=1000000)
    expires_at: AwareDatetime
    scope: ExecutionScope = Field(default_factory=ExecutionScope)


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

    def diagnostic_context(request: Request) -> EventContext:
        access = getattr(request.state, "diagnostic_access", None)
        return EventContext(
            request_id_for(request), store_id=access.store_id if access else None,
            actor_id=access.user_id if access else None,
        )

    @app.exception_handler(StorageUnavailable)
    async def storage_unavailable(request, error):
        incident = diagnostic_id(request)
        logger.warning("Storage unavailable request_id=%s", incident)
        await run_in_threadpool(
            store.record_system_errors, diagnostic_context(request),
            [(SystemComponent.OBJECT_STORAGE, ErrorCode.STORAGE_UNAVAILABLE)],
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
        await run_in_threadpool(
            store.record_system_errors, diagnostic_context(request),
            [(SystemComponent.DATABASE, ErrorCode.SCHEMA_NOT_READY)],
        )
        return JSONResponse({"detail": "任务库未就绪，请检查迁移状态", "request_id": incident}, status_code=503)

    def current_access(request: Request):
        cookie = request.cookies.get("jd_session")
        if not cookie:
            return None
        path = request.url.path
        passive_poll = (
            request.method == "GET" and request.headers.get("X-JD-Workbench-Poll") == "1"
            and (path == "/api/jobs" or re.fullmatch(r"/api/projects/[^/]+/authorizations", path) is not None)
        )
        passive_preview = (
            request.method == "GET" and re.fullmatch(r"/api/assets/[^/]+", path) is not None
            and request.query_params.get("preview") == "1" and "download" not in request.query_params
        )
        with store.database() as connection:
            accounts = Accounts(connection, request_id_for(request))
            if accounts.authenticate(cookie, touch=not (passive_poll or passive_preview)):
                access = accounts.access()
                request.state.diagnostic_access = access
                return access

    def project_record_visible(access, record: dict) -> bool:
        if access is None:
            return False
        if access.role == "owner":
            return True
        project_id = record.get("project_id_uuid")
        return project_id is not None and uuid.UUID(str(project_id)) in access.project_ids

    def enforce(request: Request, action: str, resource=None):
        if not server:
            return None
        access = current_access(request)
        try:
            return require_permission(access, action, resource)
        except PermissionDenied as error:
            if access and resource:
                store.record_permission_denial(
                    request_id=request_id_for(request), access=access, action=action,
                    project_id=((resource or {}).get("project_id_uuid") or (resource or {}).get("project_id"))
                    if isinstance(resource, dict) else None,
                    job_id=(resource or {}).get("id") if isinstance(resource, dict) else None,
                    reason=error.reason,
                )
            raise HTTPException(error.status, error.message)

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        request_id = diagnostic_id(request)
        path = request.url.path
        write = request.method not in ("GET", "HEAD", "OPTIONS")
        origin = request.headers.get("origin")
        own_origin = public_origin or str(request.base_url).rstrip("/")
        file_health_check = not server and path == "/api/health" and not write and origin == "null"
        workbench = path.startswith(("/api/jobs", "/api/assets", "/api/models", "/api/providers/", "/api/session", "/api/projects",
                                     "/api/me/tasks", "/generation")) and not path.endswith("/events")
        response = None
        if not write and origin and origin != own_origin and not file_health_check:
            response = JSONResponse({"detail": "请从工作台站点访问该接口"}, status_code=403)
        elif server and workbench:
            try:
                access = await run_in_threadpool(current_access, request)
                if not access:
                    raise HTTPException(401, "请先登录")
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

    def public_asset(asset: dict, access=None) -> dict:
        actions, reasons = allowed_actions(access, asset)
        return {"id": asset["id"], "mime": asset["mime"], "byte_size": asset["byte_size"],
                "metadata": asset["metadata"], "url": "/api/assets/" + asset["id"],
                "allowed_actions": actions, "denial_reasons": reasons}

    def has_cached_response(job_id: str) -> bool:
        try:
            cache_id = str(uuid.UUID(job_id))
        except ValueError:
            return False
        return response_path(data_dir, cache_id).is_file()

    def can_recover(job: dict) -> bool:
        return job["status"] in ("save_failed", "uncertain") and (
            job.get("remote_pollable") or has_cached_response(job["id"])
        )

    def public_job(job: dict, access=None) -> dict:
        actions, reasons = allowed_actions(access, job)
        return {
            "id": job["id"], "project_id": job["project_id"], "status": job["status"],
            "event_project_id": job["project_id_uuid"] if (
                access and job["project_id_uuid"] and job["requested_by"]
                and uuid.UUID(str(job["project_id_uuid"])) in access.project_ids
            ) else None,
            "request": {key: value for key, value in job["request"].items()
                        if key in JobInput.model_fields or key == "provider_version"},
            "remote_id": job["remote_id"], "usage": job["usage"], "error": job["error"],
            "created_at": job["created_at"], "updated_at": job["updated_at"],
            "assets": [public_asset(asset, access) for asset in store.assets(job["id"])],
            "allowed_actions": actions, "denial_reasons": reasons,
            "can_recover": can_recover(job),
        }

    @app.get("/api/health")
    def health():
        return {"status": "ok", "service": "jd-visual-generation"}

    @app.get("/api/system/health")
    def readiness(request: Request):
        maintenance = has_credentials(request, "bearer", health_token)
        if not maintenance:
            access = current_access(request)
            if access is None:
                raise HTTPException(401, "需要诊断访问凭证", headers={"WWW-Authenticate": "Bearer"})
            if access.role != "owner":
                raise HTTPException(403, "仅负责人可查看健康状态")
        result = store.runtime_status(include_details=maintenance)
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
            if result["database"] == "ok":
                errors = []
                if result["schema"] != "ok":
                    errors.append((SystemComponent.DATABASE, ErrorCode.SCHEMA_NOT_READY))
                if result["worker"] == "stale":
                    errors.append((SystemComponent.WORKER, ErrorCode.WORKER_UNAVAILABLE))
                if any(status != "ok" for status in storage_status.values()):
                    errors.append((SystemComponent.OBJECT_STORAGE, ErrorCode.STORAGE_UNAVAILABLE))
                if errors:
                    store.record_system_errors(diagnostic_context(request), errors)
        return JSONResponse(result, status_code=200 if ready else 503)

    @app.get("/api/session")
    def session(request: Request):
        access = enforce(request, "model.read") if server else None
        result = {"token": session_csrf(request.cookies["jd_session"]) if server else csrf_token}
        actions, reasons = allowed_actions(access)
        result.update({"allowed_actions": actions, "denial_reasons": reasons})
        return result

    def version_for(request, config):
        with store.database() as connection:
            return effective_version(connection, config, request_id_for(request), activate=not server)

    def directory(request, refresh, provider_id=None):
        access = enforce(request, "model.read")
        can_refresh = not server or access.role == "owner"
        if refresh and not can_refresh:
            raise HTTPException(403, "仅负责人可刷新模型目录")
        if provider_id is not None and provider_id not in registry.configs:
            raise HTTPException(404, "服务商不存在")
        result = {"providers": [], "models": []}
        for config in registry.configs.values():
            if provider_id is not None and provider_id != config.id:
                continue
            version = version_for(request, config)
            if not version:
                result["providers"].append({"id": config.id, "name": config.name, "pending": True,
                                            "error": "服务配置已变更，待负责人核对并启用"})
                continue
            catalog = registry.catalog(refresh, config.id)
            provider = catalog["providers"][0]
            provider["version"] = version["version"]
            result["providers"].append(provider)
            result["models"].extend(catalog["models"])
        actions, reasons = allowed_actions(access)
        if can_refresh:
            actions.append("provider.refresh")
        else:
            reasons["provider.refresh"] = "owner_required"
        result.update({"allowed_actions": actions, "denial_reasons": reasons})
        return result

    @app.get("/api/models", dependencies=[Depends(require_schema)])
    def models(request: Request, refresh: bool = False):
        return directory(request, refresh)

    @app.post("/api/providers/{provider_id}/refresh-models", dependencies=[Depends(require_schema)])
    def refresh_models(provider_id: str, request: Request):
        return directory(request, True, provider_id)

    @app.post("/api/providers/{provider_id}/activate", dependencies=[Depends(require_schema)])
    def activate_provider(provider_id: str, request: Request):
        if not server:
            raise HTTPException(403, "本机模式只使用本机配置")
        with store.database() as connection:
            accounts = Accounts(connection, request_id_for(request), lock=True)
            actor = accounts.authenticate(request.cookies.get("jd_session"))
            if not actor or actor["role"] != "owner" or not actor["recent"]:
                raise HTTPException(403, "仅负责人重新验证密码后可启用配置")
            config = registry.configs.get(provider_id)
            if not config:
                raise HTTPException(404, "服务商不存在")
            version = effective_version(connection, config, request_id_for(request), activate=True,
                                        actor_id=uuid.UUID(actor["id"]))
            return {"provider_id": provider_id, "version": version["version"]}

    app.add_exception_handler(ProjectError, project_error)
    app.include_router(project_router(store, server, require_schema))

    def approved_reference_in_project(scope: ExecutionScope, project_id: uuid.UUID) -> bool:
        if scope.reference_asset_id is None:
            return True
        reference = store.asset(str(scope.reference_asset_id))
        return reference is not None and reference_in_project(reference, project_id)

    def checked_model(request, values, status):
        config = registry.configs.get(values["provider_id"])
        if not config:
            raise HTTPException(status, "服务商未配置")
        version = version_for(request, config)
        if not version:
            raise HTTPException(409, "服务配置已变更，待负责人核对并启用")
        try:
            model = registry.model(config.id, values["model"])
        except ValueError as error:
            raise HTTPException(status, str(error)) from error
        if not model.accepts(values):
            raise HTTPException(status, "当前模型不支持所选参数组合，请核对操作、参考图和数量")
        if server and not is_simulated_provider(registry.providers[config.id]) and model.terms_status != "verified":
            raise HTTPException(403, "服务条款未核验或已过期，请联系负责人")
        return version, model

    @app.post("/api/projects/{project_id}/authorizations", status_code=201, dependencies=[Depends(require_schema)])
    def create_authorization(project_id: uuid.UUID, payload: AuthorizationInput, request: Request):
        access = enforce(request, "approval.budget", {"project_id": project_id}) if server else None
        if not server:
            raise HTTPException(403, "本机模式不接受正式调用授权")
        if payload.expires_at <= datetime.now(timezone.utc):
            raise HTTPException(422, "授权有效期必须在未来")
        if access.role != "owner":
            raise HTTPException(403, "仅店铺负责人可批准调用授权")
        if not payload.scope.valid_for(payload.operation, payload.max_images):
            raise HTTPException(422, "授权的参考图须与操作一致，单次张数须在图片总额度内")
        if not approved_reference_in_project(payload.scope, project_id):
            raise HTTPException(422, "授权参考图必须属于当前项目")
        values = payload.model_dump(mode="json")
        scope = payload.scope.model_dump(mode="json", exclude_none=True)
        values["scope"] = scope
        version, _ = checked_model(request, {**values, "count": 1, **scope}, 422)
        values["provider_version_id"] = version["id"]
        try:
            authorization = store.create_execution_authorization(
                store_id=str(access.store_id), project_id=str(project_id), approved_by=str(access.user_id), values=values,
                request_id=request_id_for(request),
            )
        except psycopg2.errors.ForeignKeyViolation:
            raise HTTPException(404, "项目不存在") from None
        return {"authorization": {**authorization, "scope": scope}, "allowed_actions": ["job.create", "worker.execute"]}

    @app.get("/api/projects/{project_id}/authorizations", dependencies=[Depends(require_schema)])
    def list_authorizations(project_id: uuid.UUID, request: Request):
        if not server:
            raise HTTPException(403, "本机模式不提供正式调用授权")
        resource = {"project_id": project_id}
        access = enforce(request, "authorization.read", resource)
        authorizations = store.project_authorizations(store_id=str(access.store_id), project_id=str(project_id))
        if authorizations is None:
            raise HTTPException(404, "项目不存在")
        now = datetime.now(timezone.utc)
        for authorization in authorizations:
            scope = ExecutionScope.from_authorization(authorization)
            if scope is not None and not approved_reference_in_project(scope, project_id):
                scope = None
            authorization["scope"] = scope.model_dump(mode="json", exclude_none=True) if scope is not None else {}
            if authorization["status"] == "approved":
                if scope is None:
                    authorization["status"] = "invalid"
                elif authorization["expires_at"] <= now:
                    authorization["status"] = "expired"
                elif (authorization["used_calls"] >= authorization["max_calls"]
                      or authorization["used_images"] + (scope.count or 1) > authorization["max_images"]):
                    authorization["status"] = "exhausted"
        actions, _ = allowed_actions(access, resource)
        return {"authorizations": authorizations,
                "allowed_actions": [action for action in ("authorization.read", "approval.budget") if action in actions]}

    @app.post("/api/projects/{project_id}/authorizations/{authorization_id}/revoke", dependencies=[Depends(require_schema)])
    def revoke_authorization(project_id: uuid.UUID, authorization_id: uuid.UUID, request: Request):
        access = enforce(request, "approval.budget", {"project_id": project_id}) if server else None
        if not server:
            raise HTTPException(403, "本机模式不提供正式调用授权")
        if not store.revoke_execution_authorization(
                store_id=str(access.store_id), project_id=str(project_id), authorization_id=str(authorization_id),
                actor_id=str(access.user_id),
                request_id=request_id_for(request),
        ):
            raise HTTPException(404, "授权不存在或已失效")
        return {"status": "revoked", "authorization_id": str(authorization_id)}

    @app.post("/api/projects/{project_id}/approvals", status_code=201, dependencies=[Depends(require_schema)])
    def create_approval(project_id: uuid.UUID, payload: ApprovalInput, request: Request):
        action = "review.submit" if payload.approval_type == "operator_review" else "approval.final"
        access = enforce(request, action, {"project_id": project_id}) if server else None
        if not server:
            raise HTTPException(403, "本机模式不接受正式审批")
        if payload.approval_type == "operator_review":
            if payload.decision != "pending":
                raise HTTPException(403, "运营初审必须先提交待负责人采纳")
            decided_by = None
        else:
            if access.role != "owner":
                raise HTTPException(403, "最终确认仅负责人可执行")
            if payload.decision == "pending":
                raise HTTPException(422, "负责人决定必须明确通过或驳回")
            if payload.approval_type == "owner_adoption":
                if not payload.source_approval_id:
                    raise HTTPException(422, "负责人采纳必须引用运营初审")
                source = store.approval(
                    store_id=str(access.store_id), project_id=str(project_id),
                    approval_id=str(payload.source_approval_id),
                )
                if (not source or source["approval_type"] != "operator_review" or source["decision"] != "pending"
                        or source["adopted_at"] is not None
                        or source["target_type"] != payload.target_type
                        or str(source["target_id"]) != str(payload.target_id)
                        or source["target_version"] != payload.target_version):
                    raise HTTPException(409, "app-source-invalid")
            decided_by = str(access.user_id)
        values = payload.model_dump(mode="json")
        try:
            approval = store.create_approval(
                store_id=str(access.store_id), project_id=str(project_id), submitted_by=str(access.user_id),
                values=values, decided_by=decided_by, request_id=request_id_for(request),
            )
        except psycopg2.errors.ForeignKeyViolation:
            raise HTTPException(404, "项目不存在") from None
        except ValueError as error:
            if str(error) == "source_approval_unavailable_store":
                raise HTTPException(409, "运营初审不存在或已被处理") from None
            raise
        return {"approval": approval, "allowed_actions": allowed_actions(access, {"project_id": project_id})[0]}

    @app.get("/api/projects/{project_id}/approvals", dependencies=[Depends(require_schema)])
    def list_approvals(project_id: uuid.UUID, request: Request):
        access = enforce(request, "project.read", {"project_id": project_id}) if server else None
        if not server:
            raise HTTPException(403, "本机模式不提供正式审批")
        return {"approvals": store.approvals(store_id=str(access.store_id), project_id=str(project_id)),
                "allowed_actions": allowed_actions(access, {"project_id": project_id})[0]}

    @app.get("/api/projects/{project_id}/jobs", dependencies=[Depends(require_schema)])
    def project_jobs(project_id: uuid.UUID, request: Request, page: int = Query(1, ge=1, le=1000000)):
        if not server:
            raise HTTPException(403, "本机模式不提供正式项目")
        access = enforce(request, "job.read", {"project_id": project_id})
        if project_id not in access.project_ids:
            raise HTTPException(404, "项目不存在")
        size = 20
        records = store.project_jobs(access.store_id, project_id, limit=size + 1, offset=(page - 1) * size)
        history = []
        for job in records[:size]:
            actions, _ = allowed_actions(access, job)
            assets = []
            for asset in job["assets"]:
                permissions, _ = allowed_actions(access, asset)
                assets.append({"id": asset["id"], "mime": asset["mime"], "url": "/api/assets/" + asset["id"],
                               "allowed_actions": [a for a in permissions if a in ("asset.read", "asset.download")]})
            history.append({
                "id": job["id"], "status": job["status"], "created_at": job["created_at"],
                "can_recover": can_recover(job), "assets": assets, "has_events": job["has_events"],
                "allowed_actions": [a for a in actions if a in ("job.read", "job.recover")],
            })
        return {"jobs": history, "has_more": len(records) > size}

    @app.get("/api/jobs", dependencies=[Depends(require_schema)])
    def jobs(request: Request):
        access = current_access(request) if server else None
        if server and not access:
            raise HTTPException(401, "请先登录")
        if server and access.role != "owner" and not access.project_ids:
            raise HTTPException(403, "当前账号尚未加入可访问项目")
        records = store.jobs(
            project_ids=None if not server or access.role == "owner" else access.project_ids,
            include_legacy=not server or access.role == "owner",
        )
        return {"jobs": [public_job(job, access) for job in records]}

    @app.get("/api/jobs/{job_id}", dependencies=[Depends(require_schema)])
    def job(job_id: uuid.UUID, request: Request):
        record = store.job(str(job_id))
        if not record:
            raise HTTPException(404, "任务不存在")
        access = current_access(request) if server else None
        if server and not project_record_visible(access, record):
            raise HTTPException(404, "任务不存在")
        access = enforce(request, "job.read", record) if server else None
        return public_job(record, access)

    @app.post("/api/jobs", status_code=202, dependencies=[Depends(require_schema)])
    def create_job(payload: JobInput, request: Request):
        data = payload.model_dump(mode="json", exclude={"idempotency_key"})
        key = str(payload.idempotency_key)
        project_uuid = None
        try:
            project_uuid = uuid.UUID(payload.project_id)
        except ValueError:
            pass
        scoped_project = str(project_uuid) if server and project_uuid else None
        if scoped_project:
            data["project_id"] = scoped_project

        def project_access(action):
            access = enforce(request, action, {"project_id": project_uuid}) if server else None
            if scoped_project and project_uuid not in access.project_ids:
                raise HTTPException(403, "当前项目不可见")
            return access

        def replay(record):
            conflict = "相同请求编号对应了不同参数，请重新建立请求"
            try:
                original = JobInput.model_validate({
                    field: record["request"][field] for field in data if field in record["request"]
                } | {"idempotency_key": key}).model_dump(mode="json", exclude={"idempotency_key"})
                if record["project_id_uuid"] is not None:
                    original["project_id"] = str(uuid.UUID(original["project_id"]))
            except ValueError:
                raise HTTPException(409, conflict) from None
            if (original != data or record["project_id_uuid"] != scoped_project
                    or record["authorization_id"] != data["authorization_id"]):
                raise HTTPException(409, conflict)
            access = project_access("job.read")
            if scoped_project and record["requested_by"] != str(access.user_id):
                raise HTTPException(409, conflict)
            return {"created": False, "job": public_job(record, access)}

        existing = store.job_by_request(key)
        if existing:
            return replay(existing)
        simulated = is_simulated_provider(registry.providers.get(payload.provider_id))
        missing_authorization = "当前付费调用缺少有效的负责人授权"
        if server and not simulated and project_uuid is None:
            raise HTTPException(403, "正式任务必须绑定可见项目" if payload.authorization_id else missing_authorization)
        access = project_access("job.create")
        if server and not simulated:
            if payload.authorization_id:
                authorization, denial = store.execution_authorization(
                    str(payload.authorization_id), project_id=str(project_uuid), request=data,
                )
            else:
                denial = "authorization_missing"
            if denial:
                store.record_permission_denial(
                    request_id=request_id_for(request), access=access, action="job.create",
                    project_id=project_uuid, reason=denial,
                )
                detail = (missing_authorization if denial == "authorization_missing"
                          else "当前调用授权无效或超出批准范围")
                raise HTTPException(403, detail)
        version, model = checked_model(request, data, 400)
        if server and not simulated and authorization["provider_version_id"] != version["id"]:
            raise HTTPException(403, "服务配置版本已变更，请重新批准调用授权")
        if not payload.prompt.strip():
            raise HTTPException(400, "请填写生成要求")
        if payload.operation == "edit":
            reference = store.asset(str(payload.reference_asset_id)) if payload.reference_asset_id else None
            if project_uuid and payload.reference_asset_id and (
                    not reference or not reference_in_project(reference, project_uuid)):
                raise HTTPException(404, "参考素材不存在")
            if not reference:
                raise HTTPException(400, "图片编辑需要先选择或上传参考图")
        elif payload.reference_asset_id:
            raise HTTPException(400, "有参考图时请选择图片编辑")
        config = registry.configs[payload.provider_id]
        stored = {**data, "provider_base_url": config.base_url, "adapter": config.adapter,
                  "provider_version_id": version["id"], "provider_version": version["version"],
                  "model_snapshot": asdict(model)}
        if scoped_project:
            stored.update(project_id_uuid=scoped_project, requested_by=str(access.user_id))
        fingerprint = hashlib.sha256(json.dumps(stored, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        try:
            record, created = store.create_job(
                stored, key, fingerprint, request_id=request_id_for(request),
            )
        except ValueError as error:
            existing = store.job_by_request(key)
            if existing:
                return replay(existing)
            raise HTTPException(409, str(error)) from error
        return {"created": True, "job": public_job(record, access)} if created else replay(record)

    @app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(require_schema)])
    def cancel(job_id: uuid.UUID, request: Request):
        record = store.job(str(job_id))
        if not record:
            raise HTTPException(404, "任务不存在")
        access = enforce(request, "job.cancel", record) if server else None
        if not store.cancel_job(str(job_id), request_id=request_id_for(request), actor_id=access.user_id if access else None):
            raise HTTPException(409, "只有尚未执行的任务可取消，已提交请求需等待原结果")
        return {"status": "cancelled"}

    @app.post("/api/jobs/{job_id}/recover", dependencies=[Depends(require_schema)])
    def recover(job_id: uuid.UUID, request: Request):
        record = store.job(str(job_id))
        if not record:
            raise HTTPException(404, "任务不存在")
        access = enforce(request, "job.recover", record) if server else None
        from_cache = has_cached_response(str(job_id))
        if not store.recover_job(str(job_id), from_cache=from_cache, request_id=request_id_for(request),
                                 actor_id=access.user_id if access else None):
            raise HTTPException(409, "该任务当前无法恢复，请先核对原任务及供应商使用记录")
        return {"status": "queued", "action": "save_existing_response" if from_cache else "poll_existing_request"}

    @app.post("/api/assets", status_code=201, dependencies=[Depends(require_schema)])
    async def upload_asset(request: Request, project_id: uuid.UUID | None = None):
        access = enforce(request, "asset.upload", {"project_id": project_id}) if server else None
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
        reference_scope = f"{storage_location}:{project_id}" if project_id else storage_location
        asset_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"jd-visual:reference:{reference_scope}:{digest}"))
        extension = MEDIA_EXTENSIONS[mime]
        asset = await run_in_threadpool(
            store.save_asset, asset_id, f"generation/references/{asset_id}.{extension}", mime, bytes(data),
            metadata=metadata, storage_location=storage_location,
            project_id_uuid=str(project_id) if project_id else None,
        )
        return public_asset(asset, access)

    @app.get("/api/assets/{asset_id}", dependencies=[Depends(require_schema)])
    def asset(asset_id: uuid.UUID, request: Request, download: bool = False):
        record = store.asset(str(asset_id))
        if not record:
            raise HTTPException(404, "素材不存在")
        access = current_access(request) if server else None
        if server and not project_record_visible(access, record):
            raise HTTPException(404, "素材不存在")
        access = enforce(request, "asset.download" if download else "asset.read", record) if server else None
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
                                           resolve_job_project=store.resolve_job_project,
                                            verify_export_csrf=valid_write, authorize_export=authorize_export))
    return app


app = create_app()
