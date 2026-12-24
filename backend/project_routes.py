from contextlib import contextmanager
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.accounts import Accounts
from backend.event_routes import request_id_for
from backend.permissions import PermissionDenied
from backend.projects import Projects, ProjectError, STAGES
from backend.product_routes import product_router
from backend.work_items import Superseded


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


Version = Annotated[int, Field(strict=True, ge=1)]
Name = Annotated[str, Field(min_length=1, max_length=200)]
Category = Annotated[str, Field(max_length=120)]
Specification = Annotated[str, Field(max_length=200)]
Stage = Literal[*STAGES]


class Create(Input):
    name: Name
    category: Category = ""
    specification: Specification = ""
    idempotency_key: UUID | None = None


class Expected(Input):
    expected_version: Version


class Edit(Expected):
    name: Name | None = None
    category: Category | None = None
    specification: Specification | None = None

    @model_validator(mode="after")
    def check_fields(self):
        fields = self.model_fields_set - {"expected_version"}
        if not fields or any(getattr(self, key) is None for key in fields):
            raise ValueError("请填写要修改的字段")
        return self


class Membership(Input):
    user_id: UUID
    expected_version: Version | None = None


class Advance(Input):
    target_stage: Stage
    expected_project_version: Version
    idempotency_key: UUID
    evidence_checklist_id: UUID | None = None


class Filters(BaseModel):
    view: Literal["all", "todo", "in_progress", "history"] = "all"
    stage: Stage | None = None
    member_id: UUID | None = None
    q: str = Field("", max_length=200)
    page: int = Field(1, ge=1, le=1000000)
    page_size: int = Field(20, ge=1, le=100)


async def project_error(request, exc):
    return JSONResponse({**exc.body, "request_id": str(request_id_for(request))}, status_code=exc.status)


def project_router(store, server, require_schema):
    router = APIRouter(prefix="/api", dependencies=[Depends(require_schema)])

    @contextmanager
    def transaction(request):
        if not server:
            raise ProjectError(403, "server_required", "本机模式不提供正式项目")
        request_id = request_id_for(request)
        write = request.method != "GET"
        try:
            with store.database() as connection:
                if not write:
                    connection.set_session(isolation_level="REPEATABLE READ", readonly=True)
                # Share T-02's lock order with account deactivation and reassignment.
                accounts = Accounts(connection, request_id, lock=write)
                if not accounts.authenticate(request.cookies.get("jd_session"), touch=False):
                    raise ProjectError(401, "login_required", "请先登录")
                service = Projects(accounts)
                conflict = None
                try:
                    yield service
                except Superseded as exc:
                    conflict = exc
            if conflict:
                raise conflict
        except PermissionDenied as exc:
            store.record_permission_denial(request_id=request_id, access=service.access,
                action="project", project_id=request.path_params.get("project_id"), reason=exc.reason)
            raise ProjectError(exc.status, exc.code, exc.message) from exc

    @router.post("/projects", status_code=201)
    def create(request: Request, data: Create):
        with transaction(request) as service:
            project, created = service.create(data)
            return dict(project=project, created=created, allowed_actions=project["allowed_actions"])

    @router.get("/projects")
    def projects(request: Request, filters: Annotated[Filters, Query()]):
        with transaction(request) as service:
            if not request.query_params:  # Existing workbench selector expects every live project.
                return service.listing(active=True, page_size=None)
            return service.listing(**filters.model_dump())

    @router.get("/me/tasks")
    def tasks(request: Request, filters: Annotated[Filters, Query()]):
        with transaction(request) as service:
            return service.listing(personal=True, **filters.model_dump())

    @router.get("/projects/{project_id}")
    def detail(request: Request, project_id: UUID):
        with transaction(request) as service:
            return {"project": service.detail(str(project_id))}

    @router.patch("/projects/{project_id}")
    def edit(request: Request, project_id: UUID, data: Edit):
        with transaction(request) as service:
            return {"project": service.edit(str(project_id), data)}

    @router.post("/projects/{project_id}/advance")
    def advance(request: Request, project_id: UUID, data: Advance):
        with transaction(request) as service:
            return service.advance(str(project_id), data)

    router.include_router(product_router(transaction))

    @router.post("/projects/{project_id}/cancel")
    def cancel(request: Request, project_id: UUID, data: Expected):
        with transaction(request) as service:
            project = service.cancel(str(project_id), data.expected_version)
            store.cancel_project_queue(service.db.connection, str(project_id), service.db.request_id, service.access.user_id)
            return {"project": project}

    @router.post("/projects/{project_id}/members", status_code=201)
    def add_member(request: Request, project_id: UUID, data: Membership):
        with transaction(request) as service:
            return service.membership(str(project_id), str(data.user_id), data.expected_version)

    @router.delete("/projects/{project_id}/members/{user_id}")
    def remove_member(request: Request, project_id: UUID, user_id: UUID, expected_version: int | None = Query(None, ge=1)):
        with transaction(request) as service:
            return service.membership(str(project_id), str(user_id), expected_version, remove=True)

    from backend.project_work import install_work_routes
    install_work_routes(router, transaction)
    return router
