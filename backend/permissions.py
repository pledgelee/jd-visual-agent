"""Server-side authorization policy for T-03.

The policy accepts only an effective identity assembled from the database.  Values
submitted by a browser are resource selectors and never become actor or role data.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID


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
    project_actions = {"project.read", "job.read", "job.create", "job.cancel", "job.recover",
                       "asset.read", "asset.download", "asset.upload", "review.submit", "delivery.download"}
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
    if actor.role == "owner":
        actions += ["project.manage", "approval.final", "approval.adopt", "approval.budget", "billing.read"]
    else:
        actions += ["job.create", "job.cancel", "asset.upload", "review.submit"]
    return actions, {}
