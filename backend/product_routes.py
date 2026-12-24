"""Project-scoped SKU and manual draft endpoints."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.products import Products, sku_impact
from backend.projects import ProjectError


class ProductRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validated(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                # FastAPI defaults can echo the entire supplier record.
                labels = {"unit": "单位", "raw_value": "原文", "normalized_value": "规范值",
                          "sku_ids": "适用 SKU", "source_ref": "来源引用", "source_type": "来源类型",
                          "code": "SKU 编号", "color": "颜色", "field_name": "参数名",
                          "specification": "规格", "supplier": "供应商", "expected_version": "项目版本"}
                field = exc.errors()[0]["loc"][-1]
                raise ProjectError(422, "invalid_product_input", "请检查" + labels.get(field, "提交的资料")) from exc

        return validated


class ProductWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_version: int = Field(strict=True, ge=1)
    idempotency_key: UUID

    @field_validator("*")
    @classmethod
    def valid_text(cls, value):
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("存在无效字符")
        return value


Name = Annotated[str, Field(min_length=1, max_length=200)]
SkuText = Annotated[str, Field(min_length=1, max_length=80)]


class CreateSku(ProductWrite):
    code: SkuText
    color: SkuText
    specification: Name
    supplier: str = Field("", max_length=200)


class EditSku(ProductWrite):
    code: SkuText | None = None
    color: SkuText | None = None
    specification: Name | None = None
    supplier: str | None = Field(None, max_length=200)
    enabled: bool | None = Field(None, strict=True)
    acknowledge_impact: bool = Field(False, strict=True)

    @model_validator(mode="after")
    def check_fields(self):
        fields = self.model_fields_set - {"expected_version", "idempotency_key", "acknowledge_impact"}
        if not fields or any(getattr(self, key) is None for key in fields):
            raise ValueError("请填写要修改的 SKU 字段")
        return self


class ParameterDraft(ProductWrite):
    model_config = ConfigDict(str_strip_whitespace=False)

    field_name: SkuText
    raw_value: str = Field(min_length=1, max_length=1000)
    normalized_value: Name
    unit: str = Field(min_length=1, max_length=32)
    sku_ids: list[UUID] = Field(min_length=1)
    source_type: Literal["supplier", "measured", "manual"]
    source_ref: str = Field(min_length=1, max_length=500)

    @field_validator("field_name", "normalized_value", "unit", "source_ref", "raw_value")
    @classmethod
    def nonblank(cls, value, info):
        if not value.strip():
            raise ValueError("请填写参数及来源")
        return value if info.field_name == "raw_value" else value.strip()


class ProductPage(BaseModel):
    expected_version: int = Field(ge=1)
    page: int = Field(1, ge=1)
    page_size: int = Field(20, ge=1, le=100)

    def read(self, service, pid, field):
        project = service.check(str(pid), "project.read", self.expected_version, allow_archived=True)
        rows = project[field]
        start = (self.page - 1) * self.page_size
        return {field: rows[start:start + self.page_size], "total": len(rows), "page": self.page,
                "page_size": self.page_size, "project_version": project["version"]}


def product_router(transaction):
    router = APIRouter(prefix="/projects/{project_id}", route_class=ProductRoute)

    @router.get("/skus")
    def skus(request: Request, project_id: UUID, query: Annotated[ProductPage, Query()]):
        with transaction(request) as service:
            return query.read(service, project_id, "skus")

    @router.get("/parameter-drafts")
    def parameters(request: Request, project_id: UUID, query: Annotated[ProductPage, Query()]):
        with transaction(request) as service:
            return query.read(service, project_id, "parameter_drafts")

    @router.get("/skus/{sku_id}/impact")
    def impact(request: Request, project_id: UUID, sku_id: UUID, expected_version: int = Query(ge=1)):
        with transaction(request) as service:
            project = service.check(str(project_id), "project.read", expected_version, allow_archived=True)
            return sku_impact(project, str(sku_id))

    @router.post("/skus", status_code=201)
    def create_sku(request: Request, project_id: UUID, data: CreateSku):
        with transaction(request) as service:
            return Products(service, project_id).write(data, "sku_created")

    @router.patch("/skus/{sku_id}")
    def edit_sku(request: Request, project_id: UUID, sku_id: UUID, data: EditSku):
        with transaction(request) as service:
            return Products(service, project_id).write(data, "sku_edited", str(sku_id))

    @router.post("/parameter-drafts", status_code=201)
    def create_parameter(request: Request, project_id: UUID, data: ParameterDraft):
        with transaction(request) as service:
            return Products(service, project_id).write(data, "parameter_added")

    return router
