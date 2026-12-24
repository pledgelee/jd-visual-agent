"""Business entry points backed by T-01 project data and immutable T-03 assets."""
from uuid import UUID

from fastapi import Request
from pydantic import Field
from typing import Literal

from backend.project_routes import Input, Version
from backend.permissions import allowed_actions
from backend.projects import ProjectError
from backend.work_items import Target, Workflow, WorkItems


def brief(db, pid, target_id):
    row = db.one("""SELECT id,brief_version,name,category,specification FROM projects
        WHERE store_id=%s AND id=%s AND id=%s FOR UPDATE""", db.store_id, pid, target_id)
    if row:
        return Target(pid, row.pop("id"), row.pop("brief_version"), dict(row))


def project_review(db, item, action, approval):
    if action == "submit" and db.one("SELECT 1 FROM projects WHERE id=%s AND reviewed_version=brief_version",
                                     item["project_id"]):
        raise ProjectError(409, "already_reviewed", "该版本已通过复核")
    if action == "approve":
        db.execute("UPDATE projects SET reviewed_version=brief_version WHERE id=%s", item["project_id"])


REVIEW = Workflow("project_review", "project_brief", "仅复核项目资料，不确认商品事实，不启动制作。", brief, project_review)


def asset(db, pid, target_id):
    # T-03 uploads have immutable IDs scoped by project and content. Never expose storage paths.
    row = db.one("""SELECT id,mime,byte_size FROM generation_assets
        WHERE project_id_uuid=%s AND id=%s""", pid, target_id)
    if row:
        return Target(pid, target_id, 1, dict(row))


def adopt(db, item, action, approval):
    if action == "approve":
        db.execute("UPDATE approvals SET adopted_by=%s,adopted_at=clock_timestamp() WHERE id=%s",
                   db.actor["id"], approval["source_approval_id"])


ASSET_REVIEW = Workflow("operator_review", "asset", "仅记录素材初审与采纳，不计入正式验收。", asset, adopt)


def assignment(db, item, action, approval):
    if action == "submit" and not item["reason"].strip():
        raise ProjectError(422, "reason_required", "请说明具体任务")


WORKFLOWS = {
    REVIEW.kind: REVIEW,
    ASSET_REVIEW.kind: ASSET_REVIEW,
    "reshoot": Workflow("reshoot", "project_brief", "补拍指派，完成后仍需检查素材。", brief, assignment),
    "revision": Workflow("revision", "project_brief", "修改指派，不消耗轮次，不启动制作。", brief, assignment),
}


def refresh_work(projects, pid):
    service = WorkItems(projects, pid)
    target = brief(service.db, pid, pid)
    with service.db.connection.cursor() as cursor:
        cursor.execute("""SELECT i.id FROM work_items i WHERE i.project_id=%s AND i.target_type='project_brief'
            AND (i.status IN ('open','in_progress') OR (i.status='done' AND EXISTS (
              SELECT 1 FROM approvals a WHERE a.work_item_id=i.id AND a.decision='approved')))""", (pid,))
        for wid, in cursor.fetchall():
            item = service.item(wid)
            service.invalidate(WORKFLOWS[item["kind"]], item, target, replace=item["status"] != "done")


class Submit(Input):
    kind: Literal["project_review", "reshoot", "revision"]
    assignee_id: UUID | None = None
    target_id: UUID
    target_version: Version
    idempotency_key: UUID
    reason: str = Field("", max_length=2000)


class Act(Input):
    action: Literal["approve", "reject", "withdraw", "start", "complete"]
    idempotency_key: UUID
    reason: str = Field("", max_length=2000)


class ApprovalInput(Input):
    approval_type: Literal["operator_review", "owner_adoption", "fact_final", "creative_final",
                           "budget_final", "artifact_final", "conflict_resolution", "optional_exclusion"]
    target_type: str = Field(min_length=1, max_length=64)
    target_id: UUID
    target_version: Version | None = None
    source_approval_id: UUID | None = None
    decision: Literal["pending", "approved", "rejected"] = "pending"
    reason: str = Field("", max_length=4000)
    idempotency_key: UUID | None = None


def install_work_routes(router, transaction):
    path = "/projects/{project_id}/work-items"

    @router.get("/projects/{project_id}/approvals")
    def approvals(request: Request, project_id: UUID):
        with transaction(request) as projects:
            pid = str(project_id)
            projects.require("project.read", pid)
            rows = projects.db.one("""SELECT json_agg(a ORDER BY created_at DESC) AS approvals
                FROM approvals a WHERE project_id=%s AND store_id=%s""", pid, projects.store)
            return dict(approvals=rows["approvals"] or [],
                        allowed_actions=allowed_actions(projects.access, {"project_id": pid})[0])

    @router.post("/projects/{project_id}/approvals", status_code=201)
    def approval(request: Request, project_id: UUID, data: ApprovalInput):
        with transaction(request) as projects:
            service = WorkItems(projects, project_id)
            if data.approval_type != "operator_review":
                projects.require("approval.final", service.pid)
            if data.approval_type not in ("operator_review", "owner_adoption") or data.target_type != "asset":
                raise ProjectError(409, "domain_required", "请从对应业务入口确认当前版本")
            if data.approval_type == "operator_review":
                if data.decision != "pending" or data.source_approval_id:
                    raise ProjectError(403, "pending_required", "运营初审必须等待负责人采纳")
                result = service.submit(ASSET_REVIEW, str(data.target_id), data.target_version,
                                        data.idempotency_key, reason=data.reason)
            else:
                if not data.source_approval_id or data.decision == "pending":
                    raise ProjectError(422, "source_required", "请指定初审和决定")
                source = projects.db.one("""SELECT work_item_id FROM approvals
                    WHERE store_id=%s AND project_id=%s AND id=%s AND approval_type='operator_review'
                    AND target_type='asset' AND target_id=%s AND target_version=%s AND work_item_id IS NOT NULL""",
                    projects.store, service.pid, str(data.source_approval_id), str(data.target_id), data.target_version)
                if not source:
                    raise ProjectError(409, "source_invalid", "初审不存在或与目标版本不符")
                result = service.act(ASSET_REVIEW, source["work_item_id"],
                    "approve" if data.decision == "approved" else "reject", data.idempotency_key, reason=data.reason)
            return dict(**result, allowed_actions=allowed_actions(projects.access, {"project_id": service.pid})[0])

    @router.get(path)
    def history(request: Request, project_id: UUID):
        with transaction(request) as projects:
            return dict(work_items=WorkItems(projects, project_id).history(WORKFLOWS))

    @router.post(path, status_code=201)
    def submit(request: Request, project_id: UUID, data: Submit):
        with transaction(request) as projects:
            return WorkItems(projects, project_id).submit(WORKFLOWS[data.kind], str(data.target_id),
                data.target_version, data.idempotency_key, reason=data.reason,
                assignee_id=str(data.assignee_id) if data.assignee_id else None)

    @router.post(path + "/{work_item_id}/actions")
    def act(request: Request, project_id: UUID, work_item_id: UUID, data: Act):
        with transaction(request) as projects:
            service = WorkItems(projects, project_id)
            service.lock_project()
            flow = WORKFLOWS.get(service.item(work_item_id)["kind"])
            if not flow:
                raise ProjectError(409, "domain_required", "请从对应业务入口处理")
            return service.act(flow, work_item_id, data.action, data.idempotency_key, reason=data.reason)
