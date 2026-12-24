"""SKUs and manual source candidates share the project transaction and version."""
from hashlib import sha256
import json

from psycopg2.errors import UniqueViolation
from psycopg2.extras import Json

from backend.projects import ProjectError


def find_sku(project, sku_id):
    for sku in project["skus"]:
        if sku["id"] == sku_id:
            return sku
    raise ProjectError(404, "sku_not_found", "当前项目中没有此 SKU")


def sku_impact(project, sku_id):
    sku = find_sku(project, sku_id)
    drafts = [d["id"] for d in project["parameter_drafts"] if sku_id in d["sku_ids"]]
    return dict(sku_id=sku_id, project_version=project["version"], parameter_draft_ids=drafts,
                can_disable=not project["archived_at"] and sku["enabled"] and project["enabled_sku_count"] > 1)


class Products:
    def __init__(self, projects, project_id):
        self.projects = projects
        self.db = projects.db
        self.pid = str(project_id)

    def write(self, data, operation, target=None):
        # T-01 locks account_instance before authentication on every write.
        self.projects.require("project.edit", self.pid)
        key = (self.projects.store, self.projects.uid, operation, str(data.idempotency_key))
        payload = [self.pid, target, data.model_dump(mode="json", exclude_none=True)]
        digest = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        receipt = self.db.one("""SELECT request_digest,result FROM product_write_receipts
            WHERE store_id=%s AND actor_id=%s AND operation=%s AND request_key=%s""", *key)
        project = self.projects.check(self.pid, "project.edit", None if receipt else data.expected_version)
        if receipt:
            if receipt["request_digest"] != digest:
                raise ProjectError(409, "idempotency_conflict", "此请求编号已用于其他资料")
            return dict(project=project, replayed=True, **receipt["result"])
        if operation == "parameter_added":
            field, result_key = "parameter_drafts", "parameter_draft"
            row_id = self.add_parameter(project, data)
        else:
            field, result_key = "skus", "sku"
            row_id = self.save_sku(project, data, target)
        self.db.execute("UPDATE projects SET version=version+1,updated_at=clock_timestamp() WHERE id=%s", self.pid)
        self.projects.record(self.pid, operation, [field])
        current = self.projects.detail(self.pid)
        row = next(item for item in current[field] if item["id"] == row_id)
        result = {"applied_version": current["version"], result_key: row}
        self.db.execute("""INSERT INTO product_write_receipts
            (store_id,actor_id,operation,request_key,project_id,request_digest,result)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""", *key, self.pid, digest, Json(result))
        return dict(project=current, replayed=False, **result)

    def save_sku(self, project, data, sku_id):
        try:
            if sku_id:
                sku = find_sku(project, sku_id)
                if sku["enabled"] and data.enabled is False:
                    impact = sku_impact(project, sku_id)
                    if not impact["can_disable"]:
                        raise ProjectError(409, "last_enabled_sku", "至少保留一个启用的 SKU，请先启用其他 SKU",
                                           impact=impact)
                    if impact["parameter_draft_ids"] and not data.acknowledge_impact:
                        raise ProjectError(409, "sku_referenced", "已有参数草稿引用此 SKU，请核对影响后确认停用",
                                           impact=impact)
                sku.update(data.model_dump(exclude_unset=True,
                                           include={"code", "color", "specification", "supplier", "enabled"}))
                self.db.execute("""UPDATE project_skus SET code=%s,color=%s,specification=%s,supplier=%s,enabled=%s
                    WHERE project_id=%s AND id=%s""", sku["code"], sku["color"], sku["specification"],
                    sku["supplier"], sku["enabled"], self.pid, sku_id)
            else:
                sku = self.db.one("""INSERT INTO project_skus(store_id,project_id,code,color,specification,supplier)
                    VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
                    self.projects.store, self.pid, data.code, data.color, data.specification, data.supplier)
        except UniqueViolation as error:
            if error.diag.constraint_name != "project_sku_code":
                raise
            raise ProjectError(409, "sku_code_taken", "此项目已有相同的 SKU 编号，请换用其他编号") from error
        return sku["id"]

    def add_parameter(self, project, data):
        ids = [str(sku_id) for sku_id in data.sku_ids]
        active = {s["id"] for s in project["skus"] if s["enabled"]}
        if not set(ids) <= active or len(set(ids)) != len(ids):
            raise ProjectError(422, "invalid_skus", "请选择当前项目中已启用的 SKU，不能重复选择")
        draft = self.db.one("""INSERT INTO parameter_drafts(store_id,project_id,created_by,field_name,
            raw_value,normalized_value,unit,source_type,source_ref)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            self.projects.store, self.pid, self.projects.uid, data.field_name, data.raw_value,
            data.normalized_value, data.unit, data.source_type, data.source_ref)
        self.db.execute("""INSERT INTO parameter_draft_skus(project_id,draft_id,sku_id)
            SELECT %s,%s,unnest(%s::uuid[])""", self.pid, draft["id"], ids)
        return draft["id"]
