"""T-25 application service. Call inside the authenticated project transaction.

Only server-side business entry points construct Workflow. A loader locks its
target in this transaction and returns a safe, complete decision snapshot.
The business callback validates eligibility and applies the change, or raises
to roll back the decision, assignment, audit and idempotency receipt together.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Callable
from uuid import UUID, uuid4

from psycopg2.extras import Json, RealDictCursor

from backend.events import AuditAction, EventContext, ObjectType, append_audit_event
from backend.projects import ProjectError


APPROVALS = {
    "operator_review": "approval.adopt", "project_review": "approval.final",
    "fact_final": "approval.final", "creative_final": "approval.final",
    "budget_final": "approval.budget", "artifact_final": "approval.final",
    "conflict_resolution": "approval.resolve", "optional_exclusion": "approval.resolve",
    "revision_extension": "approval.budget", "deletion": "approval.final",
}
ASSIGNMENTS = {"reshoot", "revision", "reconciliation"}
OPEN = ("open", "in_progress")


class Superseded(ProjectError):
    """Only raised after the stale item has been invalidated in this transaction."""


@dataclass(frozen=True)
class Target:
    project_id: str
    id: str
    version: int
    snapshot: dict


@dataclass(frozen=True)
class Workflow:
    kind: str
    target_type: str
    impact: str
    load: Callable  # (db, project_id, target_id) -> Target | None
    apply: Callable  # (db, item, action, approval) -> None

    def __post_init__(self):
        if self.kind not in APPROVALS and self.kind not in ASSIGNMENTS:
            raise ValueError("未知待办类型")


def digest(values):
    return sha256(json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def actions(item, uid, owner):
    if item["status"] not in OPEN:
        return []
    choices = []
    if item["assignee_id"] == uid:
        if item["kind"] in APPROVALS:
            if owner:
                choices += ["approve", "reject"]
        else:
            choices += ["start"] if item["status"] == "open" else ["complete"]
    if owner or item["submitted_by"] == uid:
        choices.append("withdraw")
    return choices


def record(db, item, action, reason="", *, approval=None, receipt=None):
    pid, wid, actor = item["project_id"], item["id"], db.actor["id"]
    decision = action in ("approve", "reject")
    audit = append_audit_event(db.connection,
        EventContext(db.request_id, store_id=UUID(db.store_id), project_id=UUID(pid), actor_id=UUID(actor)),
        AuditAction.APPROVAL_DECIDED if decision else AuditAction.WORK_ITEM_UPDATED,
        object_type=ObjectType.APPROVAL if decision else ObjectType.WORK_ITEM,
        object_id=UUID(approval["id"] if decision else wid), object_version=item["target_version"])
    result = dict(work_item_id=wid, status=item["status"], audit_id=audit, approval=approval)
    operation, key, fingerprint = receipt or (None, None, None)
    db.execute("""INSERT INTO work_item_events(store_id,project_id,work_item_id,actor_id,assignee_id,
        action,reason,audit_id,operation,idempotency_key,parameters_digest,result)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        db.store_id, pid, wid, actor, item["assignee_id"], action, reason, audit, operation, key, fingerprint,
        Json(result) if receipt else None)
    return result


def transfer_assignments(db, source, target, project_id=None):
    """T-02 has already checked the recipient. Preserve the same WorkItem ID."""
    with db.connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute("""WITH moved AS (
            UPDATE account_assignments SET user_id=%s
            WHERE store_id=%s AND user_id=%s AND completed_at IS NULL
              AND (%s IS NULL OR project_id=%s) RETURNING id,user_id)
            SELECT i.*,m.user_id AS assignee_id FROM moved m JOIN work_items i ON i.id=m.id""",
            (target, db.store_id, source, project_id, project_id))
        for item in cursor.fetchall():
            record(db, item, "reassign", "未决任务转交")


class WorkItems:
    def __init__(self, projects, project_id):
        self.projects = projects
        self.db = projects.db
        self.pid = str(project_id)
        self.uid = projects.uid
        self.owner = projects.access.role == "owner"
        projects.require("project.read", self.pid)

    def history(self, workflows):
        with self.db.connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""SELECT i.*, a.user_id AS assignee_id, u.display_name AS assignee,
                s.display_name AS submitter, p.archived_at IS NOT NULL AS archived,
                (SELECT json_agg(json_build_object('id',e.id,'action',e.action,'actor_id',e.actor_id,
                    'actor',v.display_name,'assignee_id',e.assignee_id,'audit_id',e.audit_id,
                    'reason',e.reason,'created_at',e.created_at) ORDER BY e.audit_id)
                    FROM work_item_events e JOIN users v ON v.id=e.actor_id WHERE e.work_item_id=i.id) AS events
                FROM work_items i JOIN account_assignments a ON a.id=i.id
                JOIN projects p ON p.id=i.project_id JOIN users u ON u.id=a.user_id
                JOIN users s ON s.id=i.submitted_by
                WHERE i.store_id=%s AND i.project_id=%s ORDER BY i.created_at DESC""",
                (self.db.store_id, self.pid))
            items = cursor.fetchall()
        for item in items:
            flow = workflows.get(item["kind"])
            available = flow and flow.target_type == item["target_type"] and not item["archived"]
            item["allowed_actions"] = actions(item, self.uid, self.owner) if available else []
        return items

    def lock_project(self):
        row = self.db.one("SELECT owner_id,archived_at FROM projects WHERE store_id=%s AND id=%s FOR UPDATE",
                          self.db.store_id, self.pid)
        if not row:
            raise ProjectError(404, "project_not_found", "项目不存在")
        if row["archived_at"]:
            raise ProjectError(409, "project_archived", "已归档项目仅供查看")
        return row

    def replay(self, operation, key, params):
        if not key:
            raise ProjectError(422, "request_key_required", "请提供幂等请求编号")
        receipt = (operation, str(UUID(str(key))), digest([self.pid, params]))
        row = self.db.one("""SELECT parameters_digest,result FROM work_item_events
            WHERE store_id=%s AND actor_id=%s AND operation=%s AND idempotency_key=%s""",
            self.db.store_id, self.uid, *receipt[:2])
        if row and row["parameters_digest"] != receipt[2]:
            raise ProjectError(409, "idempotency_conflict", "此请求编号已用于其他参数")
        return receipt, row["result"] if row else None

    def target(self, flow, target_id):
        target = flow.load(self.db, self.pid, target_id)
        if not target or target.project_id != self.pid or target.id != target_id:
            return None
        return target

    def submit(self, flow, target_id, version, key, *, reason="", assignee_id=None):
        self.projects.require("review.submit", self.pid)
        project = self.lock_project()
        if flow.kind == "operator_review" and self.owner:
            raise ProjectError(403, "operator_required", "仅运营可提交初审")
        if flow.kind in APPROVALS:
            if assignee_id is not None:
                raise ProjectError(422, "owner_required", "审批处理人由系统指定")
            recipient = project["owner_id"]
        else:
            recipient = assignee_id
            if not recipient or not self.db.one("""SELECT 1 FROM users u WHERE u.store_id=%s AND u.id=%s
                AND status='active' AND (role='owner' OR EXISTS (SELECT 1 FROM project_members m
                WHERE m.project_id=%s AND m.user_id=u.id AND m.status='active')) FOR SHARE""",
                self.db.store_id, recipient, self.pid):
                raise ProjectError(409, "invalid_assignment_target", "请选择在职项目成员")
        receipt, replay = self.replay("submit", key,
            [flow.kind, flow.target_type, target_id, version, reason, assignee_id])
        if replay:
            return replay
        target = self.target(flow, target_id)
        if not target:
            raise ProjectError(409, "invalid_target", "目标不存在或不属于该项目")
        if target.version != version:
            raise ProjectError(409, "target_changed", "目标版本已变化，请刷新后核对",
                               current_version=target.version, differences=target.snapshot)
        if self.db.one("""SELECT 1 FROM work_items WHERE project_id=%s AND kind=%s AND target_type=%s
                AND target_id=%s AND status IN ('open','in_progress')""",
                self.pid, flow.kind, flow.target_type, target_id):
            raise ProjectError(409, "work_pending", "此对象已有未决待办，请查看原待办")
        return self._open(flow, target, recipient, reason, receipt)

    def _open(self, flow, target, recipient, reason, receipt=None):
        wid = str(uuid4())
        self.db.execute("""INSERT INTO account_assignments(id,store_id,project_id,user_id,kind,target_id)
            VALUES (%s,%s,%s,%s,%s,%s)""", wid, self.db.store_id, self.pid, recipient, flow.kind, target.id)
        item = self.db.one("""INSERT INTO work_items(id,store_id,project_id,kind,target_type,target_id,
            target_version,target_digest,snapshot,impact,submitted_by,reason)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            wid, self.db.store_id, self.pid, flow.kind, flow.target_type, target.id, target.version,
            digest(target.snapshot), Json(target.snapshot), flow.impact, self.uid, reason)
        item["assignee_id"] = recipient
        approval = None
        if flow.kind in APPROVALS:
            approval = self.db.one("""INSERT INTO approvals AS a(store_id,project_id,work_item_id,approval_type,
                target_type,target_id,target_version,target_digest,submitted_by,reason)
                SELECT store_id,project_id,id,kind,target_type,target_id,target_version,target_digest,submitted_by,reason
                FROM work_items WHERE id=%s RETURNING to_jsonb(a) AS row""", wid)["row"]
        flow.apply(self.db, item, "submit", approval)
        return record(self.db, item, "submit", reason, approval=approval, receipt=receipt)

    def item(self, wid):
        item = self.db.one("""SELECT i.*, a.user_id AS assignee_id
            FROM work_items i JOIN account_assignments a ON a.id=i.id
            WHERE i.store_id=%s AND i.project_id=%s AND i.id=%s FOR UPDATE OF i,a""",
            self.db.store_id, self.pid, str(wid))
        if not item:
            raise ProjectError(404, "work_item_not_found", "待办不存在")
        return item

    def cancel_open(self, workflows):
        with self.db.connection.cursor() as cursor:
            cursor.execute("""SELECT id FROM work_items WHERE project_id=%s
                AND status IN ('open','in_progress')""", (self.pid,))
            for wid, in cursor.fetchall():
                item = self.item(wid)
                self._transition(workflows[item["kind"]], item, "cancel", "项目已取消")

    def act(self, flow, wid, action, key, *, reason=""):
        self.lock_project()
        item = self.item(wid)
        if (item["kind"], item["target_type"]) != (flow.kind, flow.target_type):
            raise ProjectError(409, "domain_required", "请从对应业务入口处理")
        if action in ("approve", "reject"):
            self.projects.require(APPROVALS.get(flow.kind, "approval.final"), self.pid)
        if action == "withdraw":
            if item["submitted_by"] != self.uid:
                self.projects.require("project.manage", self.pid)
        elif item["assignee_id"] != self.uid:
            raise ProjectError(403, "assignee_required", "仅当前处理人可操作")
        receipt, replay = self.replay("action", key, [item["id"], action, reason])
        if replay:
            return replay
        if item["status"] == "superseded":
            raise self.changed(item, self.target(flow, item["target_id"]))
        if action not in actions(item, self.uid, self.owner):
            raise ProjectError(409, "work_unavailable", "待办已处理或操作不可用，请刷新查看")
        if action == "reject" and not reason.strip():
            raise ProjectError(422, "reason_required", "请填写拒绝原因")
        target = self.target(flow, item["target_id"])
        if not target or target.version != item["target_version"] or digest(target.snapshot) != item["target_digest"]:
            self.invalidate(flow, item, target)
            raise self.changed(item, target)
        return self._transition(flow, item, action, reason, receipt)

    @staticmethod
    def changed(item, target):
        current = target.snapshot if target else {}
        previous = item["snapshot"]
        differences = {k: current.get(k) for k in current.keys() | previous.keys()
                       if k not in current or k not in previous or current[k] != previous[k]}
        return Superseded(409, "target_changed", "目标已变化，原待办已被替换，请核对新版本",
                          current=current, current_version=target.version if target else None,
                          differences=differences, work_item_id=item["id"], work_item_status="superseded")

    def invalidate(self, flow, item, target, *, replace=False):
        """Caller holds project and target locks. Replacement requires an explicit domain opt-in."""
        self._transition(flow, item, "supersede", "目标版本或内容已变化")
        if replace and target:
            return self._open(flow, target, item["assignee_id"], "资料已更新，请按新版本重新核对")

    def _transition(self, flow, item, action, reason, receipt=None):
        status = {"approve": "done", "reject": "done", "withdraw": "cancelled",
                  "start": "in_progress", "complete": "done", "cancel": "cancelled",
                  "supersede": "superseded"}[action]
        wid = item["id"]
        approval = None
        if item["status"] == "done":
            # Superseding a previously approved version retains the historical decision.
            approval = self.db.one("""SELECT to_jsonb(a) AS row FROM approvals a
                WHERE work_item_id=%s AND decision='approved'""", wid)["row"]
        elif flow.kind == "operator_review" and action in ("approve", "reject"):
            source = self.db.one("""SELECT id FROM approvals WHERE work_item_id=%s
                AND approval_type='operator_review' AND decision='pending' AND adopted_at IS NULL
                AND target_digest=%s FOR UPDATE""", wid, item["target_digest"])
            if not source:
                raise ProjectError(409, "source_invalid", "初审已失效")
            approval = self.db.one("""INSERT INTO approvals AS a(store_id,project_id,work_item_id,approval_type,
                target_type,target_id,target_version,target_digest,submitted_by,source_approval_id,
                decided_by,decision,reason,decided_at)
                SELECT store_id,project_id,id,'owner_adoption',target_type,target_id,target_version,
                       target_digest,%s,%s,%s,%s,%s,clock_timestamp()
                FROM work_items WHERE id=%s RETURNING to_jsonb(a) AS row""",
                self.uid, source["id"], self.uid, "approved" if action == "approve" else "rejected",
                reason, wid)["row"]
        elif flow.kind in APPROVALS:
            decision = {"approve": "approved", "reject": "rejected"}.get(action, "revoked")
            approval = self.db.one("""UPDATE approvals a SET decision=%s,reason=%s,
                decided_by=%s,decided_at=clock_timestamp()
                WHERE work_item_id=%s AND decision='pending' RETURNING to_jsonb(a) AS row""",
                decision, reason, self.uid, wid)
            if not approval:
                raise ProjectError(409, "approval_unavailable", "审批已处理或失效")
            approval = approval["row"]
        flow.apply(self.db, item, action, approval)
        self.db.execute("UPDATE work_items SET status=%s WHERE id=%s", status, wid)
        item["status"] = status
        if status not in OPEN:
            self.db.execute("""UPDATE account_assignments SET completed_at=clock_timestamp()
                WHERE id=%s AND completed_at IS NULL""", wid)
        return record(self.db, item, action, reason, approval=approval, receipt=receipt)
