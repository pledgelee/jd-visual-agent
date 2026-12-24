"""Project state and personal work queues, in the caller's account transaction."""
from uuid import UUID

from psycopg2.extras import Json

from backend.events import AuditAction, EventContext, ObjectType, append_audit_event
from backend.permissions import allowed_actions, require_permission


STAGES = ("input", "shoot", "facts", "creative", "batch", "review", "delivery")

# Replaced by checks against saved domain objects as their producers land.
# A project description, a generic T-03 review or a download is never evidence.
REQUIREMENTS = {
    "input": ("checklist_required", "已有启用 SKU，待接入适用的补拍检查模板", "完善商品资料"),
    "shoot": ("evidence_snapshot", "待补拍检查通过并冻结证据", "检查补拍资料"),
    "facts": ("fact_confirmation", "待负责人确认当前商品事实与文案", "确认商品事实"),
    "creative": ("creative_confirmation", "待负责人确认当前创意样稿与分镜", "确认创意样稿"),
    "batch": ("batch_results", "待获批的批量计划产出待审成品", "检查批量结果"),
    "review": ("final_confirmation", "待负责人确认最终成品与交付清单", "确认最终成品"),
    "delivery": ("handover", "待运营登记有效正式包交接", "登记交接"),
}


class ProjectError(Exception):
    def __init__(self, status, code, message, **details):
        self.status = status
        self.body = dict(code=code, message=message, **details)


def blockers(project):
    if project["archived_at"]:
        return []
    if project["stage"] == "input" and not project["enabled_sku_count"]:
        return [dict(code="sku_required", reason="请先添加至少一个启用的 SKU", action="录入 SKU")]
    code, reason, action = REQUIREMENTS[project["stage"]]
    return [dict(code=code, reason=reason, action=action)]


# A single snapshot for all counts, including an empty or out-of-range page.
# T-25 assignments reference the project separately from their workflow target.
LIST = """
WITH related AS (
    SELECT p.id, p.store_id, p.name, p.category, p.specification, p.stage, p.status, p.version,
           (SELECT count(*) FROM project_skus s WHERE s.project_id=p.id AND s.enabled) AS enabled_sku_count,
           p.created_by, p.owner_id, p.created_at, p.updated_at, p.archived_at, u.display_name AS owner_name,
           p.brief_version, p.reviewed_version, m.user_id IS NOT NULL AS joined,
           a.pending_count, a.todo_count, a.assignee, a.assignee_id, a.work_item_id
    FROM projects p JOIN users u ON u.id=p.owner_id
    LEFT JOIN project_members m ON m.project_id=p.id AND m.user_id=%(uid)s AND m.status='active'
    CROSS JOIN LATERAL (
        SELECT count(*) AS pending_count, count(*) FILTER (WHERE t.user_id=%(uid)s) AS todo_count,
               (array_agg(w.display_name ORDER BY (t.user_id=%(uid)s) DESC,t.id))[1] AS assignee,
               (array_agg(w.id ORDER BY (t.user_id=%(uid)s) DESC,t.id))[1] AS assignee_id,
               (array_agg(i.id ORDER BY (t.user_id=%(uid)s) DESC,i.created_at DESC NULLS LAST,t.id)
                 FILTER (WHERE i.id IS NOT NULL))[1] AS work_item_id
        FROM account_assignments t JOIN users w ON w.id=t.user_id LEFT JOIN work_items i ON i.id=t.id
        WHERE t.store_id=p.store_id AND t.project_id=p.id AND t.completed_at IS NULL
    ) a
    WHERE p.store_id=%(store)s AND (%(owner)s OR m.user_id IS NOT NULL)
        AND (%(id)s IS NULL OR p.id=%(id)s)
        AND (%(stage)s IS NULL OR p.stage=%(stage)s)
        AND (NOT %(active)s OR p.archived_at IS NULL)
        AND (%(member)s IS NULL OR EXISTS (SELECT 1 FROM project_members f
             WHERE f.project_id=p.id AND f.user_id=%(member)s AND f.status='active'))
        AND strpos(lower(concat_ws(' ',p.name,p.category,p.specification)),lower(%(q)s))>0
), visible AS (
    SELECT *, CASE WHEN archived_at IS NOT NULL THEN 'history'
                   WHEN todo_count>0 THEN 'todo' ELSE 'in_progress' END AS view
    FROM related WHERE NOT %(personal)s OR joined OR created_by=%(uid)s OR todo_count>0
), page AS (
    SELECT * FROM visible WHERE %(view)s='all' OR view=%(view)s
    ORDER BY (view='todo') DESC, updated_at DESC, id DESC LIMIT %(limit)s OFFSET %(offset)s
)
SELECT json_build_object('all',count(*),'todo',count(*) FILTER (WHERE view='todo'),
        'in_progress',count(*) FILTER (WHERE view='in_progress'),
        'history',count(*) FILTER (WHERE view='history')) AS counts,
       (SELECT json_agg(page ORDER BY (view='todo') DESC,updated_at DESC,id DESC) FROM page) AS projects
FROM visible
"""


class Projects:
    def __init__(self, accounts):
        self.db = accounts
        self.uid = accounts.actor["id"]
        self.store = accounts.store_id
        self.access = accounts.access()

    def require(self, action, pid=None):
        require_permission(self.access, action, {"project_id": pid})

    def listing(self, *, personal=False, pid=None, q="", stage=None, member_id=None, view="all",
                page=1, page_size=20, active=False):
        params = dict(uid=self.uid, store=self.store, owner=self.access.role == "owner", id=pid,
                      q=q.strip(), stage=stage, member=str(member_id) if member_id else None,
                      personal=personal, view=view, active=active, limit=page_size,
                      offset=(page - 1) * (page_size or 0))
        with self.db.connection.cursor() as cursor:
            cursor.execute(LIST, params)
            counts, rows = cursor.fetchone()
        for p in rows or []:
            actions, reasons = allowed_actions(self.access, {"project_id": p["id"]})
            p["blockers"] = blockers(p)
            if p["archived_at"]:
                actions = ["project.read"]
                if self.access.role == "owner":
                    actions.append("project.remove_member")
                p["next_action"] = "回看历史"
            else:
                actions.extend(["project.read", "project.edit"])
                p["next_action"] = "处理待办" if p.get("work_item_id") else p["blockers"][0]["action"]
            p.update(allowed_actions=actions, denial_reasons=reasons, project_id=p["id"])
        return dict(projects=rows or [], counts=counts, page=page, page_size=page_size,
                    total=counts[view], allowed_actions=["project.create"])

    def detail(self, pid):
        self.require("project.read", pid)
        rows = self.listing(pid=pid)["projects"]
        if not rows:
            raise ProjectError(404, "project_not_found", "项目不存在")
        project = rows[0]
        project.update(self.db.one("""
            SELECT
              (SELECT coalesce(json_agg(json_build_object('id',u.id,'display_name',u.display_name,'role',u.role)
                   ORDER BY u.display_name,u.id),'[]')
               FROM project_members m JOIN users u ON u.id=m.user_id
               WHERE m.project_id=%s AND m.status='active') AS members,
              (SELECT coalesce(json_agg(json_build_object('id',a.id,'kind',a.kind,'target_id',a.target_id,
                  'assignee',u.display_name,'user_id',a.user_id) ORDER BY a.id),'[]')
               FROM account_assignments a JOIN users u ON a.user_id=u.id
               WHERE a.project_id=%s AND a.completed_at IS NULL) AS assignments,
              (SELECT json_agg(e ORDER BY e.version DESC) FROM project_stage_events e
               WHERE e.project_id=%s) AS timeline""", pid, pid, pid))
        project["skus"] = self.db.one("""SELECT coalesce(json_agg(s ORDER BY created_at,id),'[]') AS skus
            FROM project_skus s WHERE project_id=%s""", pid)["skus"]
        project["parameter_drafts"] = self.parameter_drafts(pid)
        from backend.project_work import WORKFLOWS
        from backend.work_items import WorkItems
        project["work_items"] = WorkItems(self, pid).history(WORKFLOWS)
        return project

    def parameter_drafts(self, pid):
        rows = self.db.one("""SELECT coalesce(json_agg(d ORDER BY d.created_at,d.id),'[]') AS drafts FROM (
            SELECT p.*,array_agg(s.sku_id ORDER BY s.sku_id) AS sku_ids
            FROM parameter_drafts p JOIN parameter_draft_skus s
              ON p.project_id=s.project_id AND p.id=s.draft_id
            WHERE p.project_id=%s GROUP BY p.id) d""", pid)["drafts"]
        # Candidates are immutable. Never choose a winner or infer unit conversions.
        values = {}
        for row in rows:
            for sku_id in row["sku_ids"]:
                key = (sku_id, row["field_name"].casefold())
                values.setdefault(key, set()).add((row["normalized_value"], row["unit"]))
        for row in rows:
            row["conflict_sku_ids"] = [s for s in row["sku_ids"]
                                       if len(values[s, row["field_name"].casefold()]) > 1]
        return rows

    def record(self, pid, action, fields, *, member_action=None, member_id=None):
        row = self.db.one("""INSERT INTO project_stage_events
            (store_id,project_id,actor_id,action,stage,status,version,changed_fields)
            SELECT store_id,id,%s,%s,stage,status,version,%s FROM projects WHERE id=%s RETURNING version""",
            self.uid, action, fields, pid)
        append_audit_event(self.db.connection, EventContext(self.db.request_id, store_id=self.access.store_id,
                           project_id=UUID(pid), actor_id=self.access.user_id),
                           member_action or AuditAction.PROJECT_UPDATED,
                           object_type=ObjectType.USER if member_id else ObjectType.PROJECT,
                           object_id=UUID(member_id or pid), object_version=None if member_id else row["version"])

    def create(self, data):
        self.require("project.create")
        key = str(data.idempotency_key) if data.idempotency_key else None
        values = data.model_dump(exclude={"idempotency_key"})
        if key:
            existing = self.db.one("""SELECT id,creation_parameters FROM projects
                WHERE store_id=%s AND created_by=%s AND creation_key=%s""", self.store, self.uid, key)
            if existing:
                self.require("project.read", existing["id"])
                if existing["creation_parameters"] != values:
                    raise ProjectError(409, "idempotency_conflict", "此编号已用于不同的项目资料")
                return self.detail(existing["id"]), False
        pid = self.db.one("""INSERT INTO projects(store_id,created_by,name,category,specification,
                owner_id,creation_key,creation_parameters)
            SELECT store_id,%s,%s,%s,%s,id,%s,%s FROM users WHERE store_id=%s AND role='owner' RETURNING id""",
            self.uid, data.name, data.category, data.specification, key, Json(values), self.store)["id"]
        self.db.execute("INSERT INTO project_members(store_id,project_id,user_id) VALUES (%s,%s,%s)",
                        self.store, pid, self.uid)
        self.db.execute("""INSERT INTO account_assignments(store_id,user_id,kind,target_id,project_id)
            VALUES (%s,%s,'project_input',%s,%s)""", self.store, self.uid, pid, pid)
        self.record(pid, "created", list(values))
        self.access = self.db.access()
        return self.detail(pid), True

    def check(self, pid, action, expected, *, allow_archived=False):
        self.require(action, pid)
        project = self.detail(pid)
        if expected is not None and project["version"] != expected:
            fields = {field for event in project["timeline"] if event["version"] > expected
                      for field in event["changed_fields"]}
            raise ProjectError(409, "version_conflict", "项目已更新，请比较后选择保留哪些内容",
                               current=project, current_version=project["version"],
                               differences={k: project.get(k) for k in sorted(fields)})
        if project["archived_at"] and not allow_archived:
            raise ProjectError(409, "project_archived", "已归档项目仅供查看", current=project)
        return project

    def edit(self, pid, data):
        project = self.check(pid, "project.edit", data.expected_version)
        values = data.model_dump(exclude={"expected_version"}, exclude_unset=True)
        changes = [key for key, value in values.items() if project[key] != value]
        if changes:
            project.update(values)
            self.db.execute("""UPDATE projects SET name=%s,category=%s,specification=%s,
                brief_version=brief_version+1, reviewed_version=NULL, version=version+1,updated_at=clock_timestamp() WHERE id=%s""",
                project["name"], project["category"], project["specification"], pid)
            self.record(pid, "edited", changes)
            from backend.project_work import refresh_work
            refresh_work(self, pid)
        return self.detail(pid)

    def advance(self, pid, data):
        project = self.check(pid, "project.advance", data.expected_project_version)
        following = STAGES[STAGES.index(project["stage"]) + 1:][:1]
        if data.target_stage not in following:
            raise ProjectError(409, "invalid_transition", "只能按顺序推进一个阶段", current=project,
                               blockers=[dict(code="stage_order", reason="目标不是下一阶段")])
        if project["stage"] in ("facts", "creative", "review"):
            self.require("approval.final", pid)
        raise ProjectError(409, "stage_blocked", "推进条件尚未满足", current=project,
                           current_version=project["version"], blockers=blockers(project))

    def cancel(self, pid, expected):
        self.check(pid, "project.manage", expected)
        from backend.project_work import WORKFLOWS
        from backend.work_items import WorkItems
        WorkItems(self, pid).cancel_open(WORKFLOWS)
        self.db.execute("""UPDATE projects SET status='cancelled', archived_at=clock_timestamp(),
            version=version+1,updated_at=clock_timestamp() WHERE id=%s""", pid)
        self.db.execute("""UPDATE account_assignments SET completed_at=clock_timestamp()
            WHERE project_id=%s AND kind='project_input' AND completed_at IS NULL""", pid)
        self.record(pid, "cancelled", ["status", "archived_at"])
        return self.detail(pid)

    def membership(self, pid, uid, expected, *, remove=False):
        self.check(pid, "project.manage", expected, allow_archived=remove)
        existing = self.db.one("SELECT * FROM project_members WHERE project_id=%s AND user_id=%s", pid, uid)
        if remove:
            if not existing or existing["status"] != "active" or uid == self.uid:
                raise ProjectError(404, "member_not_found", "运营成员不存在")
            self.db.execute("UPDATE project_members SET status='removed',removed_at=clock_timestamp() WHERE id=%s",
                            existing["id"])
            self.db.execute("""UPDATE account_assignments SET user_id=%s
                WHERE project_id=%s AND user_id=%s AND completed_at IS NULL""", self.uid, pid, uid)
            action = AuditAction.PROJECT_MEMBER_REMOVED
            response = {"removed": True}
        else:
            if not self.db.one("""SELECT id FROM users WHERE store_id=%s AND id=%s
                                  AND role='operator' AND status='active'""", self.store, uid):
                raise ProjectError(404, "member_not_found", "请选用在职运营")
            if existing and existing["status"] == "active":
                return {"member": existing}
            row = self.db.one("""INSERT INTO project_members(store_id,project_id,user_id) VALUES (%s,%s,%s)
                ON CONFLICT (store_id,project_id,user_id) DO UPDATE SET status='active',removed_at=NULL RETURNING *""",
                self.store, pid, uid)
            action = AuditAction.PROJECT_MEMBER_RESTORED if existing else AuditAction.PROJECT_MEMBER_ADDED
            response = {"member": row}
        self.db.execute("UPDATE projects SET version=version+1,updated_at=clock_timestamp() WHERE id=%s", pid)
        self.record(pid, action.value, ["members"], member_action=action, member_id=uid)
        return response
