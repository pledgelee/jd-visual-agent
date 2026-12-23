"""HTTP entry points for authenticated internal event queries."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
import psycopg2
from starlette.exceptions import HTTPException

from backend.events import (
    EventAccess, EventFilters, EventKind, ReauthenticationRequired, export_event_page,
    list_audit_events, list_job_events, list_project_timeline, list_system_errors, new_request_id,
)


class ExportFilters(EventFilters):
    kind: EventKind = EventKind.AUDIT


def request_id_for(request: Request) -> UUID:
    """Reuse the server-generated ID shared with other handlers in this request."""
    request_id = getattr(request.state, "request_id", None)
    if not isinstance(request_id, UUID):
        request_id = request.state.request_id = new_request_id()
    return request_id


def _error(status: int, code: str, message: str, request_id: UUID) -> JSONResponse:
    return JSONResponse({
        "code": code, "message": message, "request_id": str(request_id), "blockers": [],
    }, status_code=status)


class EventRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handler(request: Request):
            request_id = request_id_for(request)
            try:
                response = await handle(request)
            except RequestValidationError:
                response = _error(422, "invalid_event_request", "事件查询参数无效", request_id)
            except ReauthenticationRequired:
                response = _error(403, "reauthentication_required", "请重新认证后导出", request_id)
            except PermissionError:
                response = _error(403, "access_denied", "当前账号无权访问该记录", request_id)
            except HTTPException as error:
                if error.status_code == 400:
                    response = _error(400, "invalid_event_request", "事件请求正文无法读取", request_id)
                elif error.status_code == 401:
                    response = _error(401, "login_required", "请先登录", request_id)
                elif error.status_code == 403:
                    response = _error(403, "access_denied", "当前账号无权访问该记录", request_id)
                else:
                    raise
            except psycopg2.Error:
                response = _error(503, "event_store_unavailable", "事件记录暂不可用", request_id)
            response.headers["X-Request-ID"] = str(request_id)
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response

        return handler


def _no_account() -> EventAccess | None:
    return None


def _no_csrf() -> bool:
    return False


def create_events_router(
    database, *, current_access=_no_account, resolve_job_project=None, verify_export_csrf=_no_csrf,
    authorize_export=None,
) -> APIRouter:
    """Mount under /api with server-side access dependencies.

    database() commits or rolls back. current_access returns EventAccess or None
    for an absent or revoked session. resolve_job_project(connection, store_id,
    job_id) resolves the persisted same-store project or returns None for an
    unbound, legacy or out-of-store job. The query also checks the current project
    membership in EventAccess. verify_export_csrf validates the session's CSRF proof.
    """
    router = APIRouter(prefix="/api", route_class=EventRoute)

    def require_access(access: Annotated[EventAccess | None, Depends(current_access)]) -> EventAccess:
        if access is None:
            raise HTTPException(401)
        if access.role not in ("owner", "operator"):
            raise HTTPException(403)
        return access

    def require_owner(access: Annotated[EventAccess, Depends(require_access)]) -> EventAccess:
        if access.role != "owner":
            raise HTTPException(403)
        return access

    @router.get("/audit-events")
    def audit_events(
        access: Annotated[EventAccess, Depends(require_owner)], filters: Annotated[EventFilters, Query()],
    ):
        with database() as connection:
            return list_audit_events(connection, access, filters)

    @router.get("/system/errors")
    def system_errors(
        access: Annotated[EventAccess, Depends(require_owner)], filters: Annotated[EventFilters, Query()],
    ):
        with database() as connection:
            return list_system_errors(connection, access, filters)

    @router.get("/projects/{project_id}/timeline")
    def project_timeline(
        project_id: UUID, access: Annotated[EventAccess, Depends(require_access)],
        filters: Annotated[EventFilters, Query()],
    ):
        with database() as connection:
            return list_project_timeline(connection, access, project_id, filters)

    @router.get("/jobs/{job_id}/events")
    def job_events(
        job_id: UUID, access: Annotated[EventAccess, Depends(require_access)],
        filters: Annotated[EventFilters, Query()],
    ):
        if resolve_job_project is None:
            raise HTTPException(403)
        with database() as connection:
            project_id = resolve_job_project(connection, access.store_id, job_id)
            return list_job_events(connection, access, job_id, project_id, filters)

    @router.post("/internal/event-exports")
    def event_export(
        request: Request, filters: ExportFilters,
        access: Annotated[EventAccess | None, Depends(_no_account if authorize_export else require_owner)],
        csrf_valid: Annotated[bool, Depends(verify_export_csrf)],
    ):
        with database() as connection:
            if authorize_export:
                access, refusal = authorize_export(connection, request, csrf_valid)
                if refusal is not None:
                    return refusal
            elif csrf_valid is not True:
                raise HTTPException(403)
            attachment = export_event_page(connection, access, request_id_for(request), filters.kind, filters)
            response = JSONResponse(jsonable_encoder(attachment), headers={
                "Content-Disposition": 'attachment; filename="events.json"',
            })
        return response

    return router
