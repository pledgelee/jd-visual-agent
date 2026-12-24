"""Server-side authorization policy for T-03.

The policy accepts only an effective identity assembled from the database.  Values
submitted by a browser are resource selectors and never become actor or role data.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


MAX_GENERATION_COUNT = 4


class ExecutionScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int | None = Field(default=None, strict=True, ge=1, le=MAX_GENERATION_COUNT)
    duration: int | None = Field(default=None, strict=True, gt=0)
    frame_rate: int | None = Field(default=None, strict=True, gt=0)
    reference_asset_id: UUID | None = None

    @field_validator("count", "duration", "frame_rate", mode="before")
    @classmethod
    def integer_if_supplied(cls, value):
        if value is None:
            raise ValueError("scope value must be an integer")
        return value

    @field_validator("reference_asset_id", mode="before")
    @classmethod
    def reference_if_supplied(cls, value):
        if isinstance(value, str):
            reference = UUID(value)
            if str(reference) == value.lower():
                return reference
        raise ValueError("reference_asset_id must be a UUID string")

    def valid_for(self, operation: str, max_images: int) -> bool:
        return ((operation == "edit") == (self.reference_asset_id is not None)
                and (self.count is None or self.count <= max_images))

    @classmethod
    def from_authorization(cls, authorization: dict):
        try:
            scope = cls.model_validate(authorization["scope"])
        except ValidationError:
            return None
        return scope if scope.valid_for(authorization["operation"], authorization["max_images"]) else None


def reference_in_project(asset: dict, project_id: str | UUID) -> bool:
    asset_project = asset.get("project_id_uuid")
    return asset_project is not None and str(asset_project) == str(project_id)


def matches_execution_scope(authorization: dict, project_id: str | UUID | None, request: dict) -> bool:
    if project_id is None or str(authorization["project_id"]) != str(project_id):
        return False
    fields = ("provider_id", "model", "modality", "operation", "size", "quality")
    if any(authorization[field] != request.get(field) for field in fields):
        return False
    count = request.get("count")
    if type(count) is not int or not 1 <= count <= min(MAX_GENERATION_COUNT, authorization["max_images"]):
        return False
    scope = ExecutionScope.from_authorization(authorization)
    if scope is None or (scope.count is not None and scope.count != count):
        return False
    if scope.duration != request.get("duration") or scope.frame_rate != request.get("frame_rate"):
        return False
    reference = str(scope.reference_asset_id) if scope.reference_asset_id is not None else None
    return request.get("reference_asset_id") == reference


@dataclass(frozen=True)
class ServiceIdentity:
    id: UUID
    role: str = "worker"


class PermissionDenied(Exception):
    def __init__(self, status: int, code: str, message: str, reason: str):
        self.status = status
        self.code = code
        self.message = message
        self.reason = reason


def _project_id(resource: Any) -> UUID | None:
    if resource is None:
        return None
    value = resource.get("project_id") if isinstance(resource, dict) else getattr(resource, "project_id", None)
    if value is None:
        value = resource.get("project_id_uuid") if isinstance(resource, dict) else getattr(resource, "project_id_uuid", None)
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, TypeError):
        return None


def require_permission(actor, action: str, resource: Any = None):
    """Require an action for a session or service identity.

    ``actor`` is produced by ``Accounts.access`` or a ``ServiceIdentity``.  A
    missing project is intentionally denied for operator and worker actions so
    legacy text labels cannot grant formal project access.
    """
    if actor is None:
        raise PermissionDenied(401, "login_required", "请先登录", "login_required")
    if isinstance(actor, ServiceIdentity):
        if action.startswith("worker."):
            return actor
        raise PermissionDenied(403, "access_denied", "服务身份无权执行此操作", "service_identity_not_allowed")

    project_id = _project_id(resource)
    project_actions = {"project.read", "project.edit", "project.advance",
                       "job.read", "job.create", "job.cancel", "job.recover",
                       "asset.read", "asset.download", "asset.upload", "review.submit", "delivery.download",
                       "authorization.read"}
    owner_actions = {"approval.final", "approval.adopt", "approval.budget", "approval.resolve",
                     "project.manage", "billing.read", "billing.export", "member.manage"}
    if action in owner_actions and actor.role != "owner":
        raise PermissionDenied(403, "access_denied", "仅店铺负责人可执行此操作", "owner_required")
    if action in project_actions:
        if project_id is None:
            if actor.role == "owner":
                return actor
            raise PermissionDenied(403, "project_access_denied", "当前项目不可见", "project_required")
        if actor.role != "owner" and project_id not in actor.project_ids:
            raise PermissionDenied(403, "project_access_denied", "当前项目不可见", "project_membership_required")
    if action == "project.create" and actor.role not in ("owner", "operator"):
        raise PermissionDenied(403, "access_denied", "当前账号无法新建项目", "role_not_allowed")
    if action == "model.read" and actor.role not in ("owner", "operator"):
        raise PermissionDenied(403, "access_denied", "当前账号无权查看模型目录", "role_not_allowed")
    return actor


def allowed_actions(actor, resource: Any = None) -> tuple[list[str], dict[str, str]]:
    """Return UI-safe action names and reasons without exposing object details."""
    if actor is None:
        return [], {"*": "login_required"}
    if isinstance(actor, ServiceIdentity):
        return ["worker.execute"], {}
    project_id = _project_id(resource)
    if project_id is not None and actor.role != "owner" and project_id not in actor.project_ids:
        return [], {"*": "project_membership_required"}
    actions = ["job.read", "asset.read", "asset.download", "job.recover"]
    if resource is None and actor.role in ("owner", "operator"):
        actions.append("project.create")
    if project_id is not None or actor.role != "owner":
        actions += ["job.create", "job.cancel", "asset.upload"]
    if actor.role == "owner":
        actions += ["project.manage", "approval.final", "approval.adopt", "approval.budget",
                    "authorization.read", "billing.read"]
        return actions, {}
    actions += ["review.submit"]
    reasons = {"project.manage": "owner_required", "approval.budget": "owner_required"}
    if project_id is not None:
        actions.append("authorization.read")
    else:
        reasons["authorization.read"] = "project_required"
    return actions, reasons
