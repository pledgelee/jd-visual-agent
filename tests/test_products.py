"""Project product maintenance through the authenticated workspace API."""
from concurrent.futures import ThreadPoolExecutor
import os
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg2 import sql

from backend.app import create_app
from backend.migrations import migrate, migration_files
from test_permissions import ProjectApiFixture


def write(version, **fields):
    return dict(expected_version=version, idempotency_key=str(uuid4()), **fields)


def sku(version, code="A", color="白"):
    return write(version, code=code, color=color, specification="大号", supplier="样品厂")


def draft(version, *ids):
    return write(version, field_name="长度", raw_value=" 约 12 厘米 ", normalized_value="120", unit="mm",
                 sku_ids=ids, source_type="supplier", source_ref="供应商记录第 3 行")


class ProductTests(ProjectApiFixture):
    def setUp(self):
        super().setUp()
        self.url = "/api/projects/" + self.project()
        self.skus = self.url + "/skus"
        self.drafts = self.url + "/parameter-drafts"

    def add(self, data):
        response = self.owner.post(self.skus, json=data)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["sku"]["id"]

    def test_three_colors_enable_the_sku_check_without_faking_a_checklist(self):
        with patch.dict(os.environ, JD_RUNTIME_MODE="local"):
            local = TestClient(create_app())
            self.addCleanup(local.close)
            denied = local.get(self.skus + "?expected_version=1")
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["code"], "server_required")
        self.assertEqual(self.new_client().post(self.skus, json=sku(1)).status_code, 401)
        self.assertEqual(self.owner.post(self.skus, headers={"X-JD-Session": ""}, json=sku(1)).status_code, 403)
        project = self.owner.get(self.url).json()["project"]
        self.assertEqual(project["blockers"][0]["code"], "sku_required")
        for version, color in enumerate(("白", "绿", "蓝"), 1):
            self.add(sku(version, str(version), color))
        project = self.owner.get(self.url).json()["project"]
        self.assertEqual([s["color"] for s in project["skus"]], ["白", "绿", "蓝"])
        self.assertEqual(project["skus"][1]["supplier"], "样品厂")
        self.assertEqual((project["version"], project["enabled_sku_count"], project["todo_count"]), (4, 3, 1))
        self.assertEqual(project["timeline"][0]["action"], "sku_created")
        self.assertEqual(self.owner.get("/api/me/tasks").json()["projects"][0]["enabled_sku_count"], 3)
        response = self.owner.post(self.url + "/advance", json={
            "target_stage": "shoot", "expected_project_version": 4, "idempotency_key": str(uuid4())})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["blockers"][0]["code"], "checklist_required")

    def test_project_code_uniqueness_and_disable_guard(self):
        first = self.add(sku(1))
        other = self.owner.post("/api/projects/" + self.project("乙") + "/skus", json=sku(1))
        self.assertEqual(other.status_code, 201)
        duplicate = self.owner.post(self.skus, json=sku(2, " a "))
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.json()["code"], "sku_code_taken")
        item = self.skus + "/" + first
        blocked = self.owner.patch(item, json=write(2, enabled=False))
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(blocked.json()["code"], "last_enabled_sku")
        self.assertEqual(blocked.json()["request_id"], blocked.headers["X-Request-ID"])
        second = self.add(sku(2, "B", "绿"))
        self.assertEqual(self.owner.patch(item, json=write(3, code="B")).status_code, 409)
        changed = self.owner.patch(item, json=write(3, color="象牙白", enabled=False))
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.json()["project"]["enabled_sku_count"], 1)
        self.assertEqual(self.owner.post(self.skus, json=sku(4)).status_code, 409)
        self.assertEqual(self.owner.patch(self.skus + "/" + second, json=write(4, enabled=False)).status_code, 409)
        restored = self.owner.patch(item, json=write(4, enabled=True))
        self.assertEqual(restored.json()["sku"]["color"], "象牙白")
        self.assertEqual(restored.json()["project"]["enabled_sku_count"], 2)

    def test_scoped_replay_and_concurrent_writes(self):
        data = sku(1)
        first = self.add(data)
        self.assertEqual(self.add(data), first)
        self.assertEqual(self.owner.post(self.skus, json={**data, "color": "银"}).json()["code"], "idempotency_conflict")
        self.add(sku(2, "B", "灰"))
        skus = self.owner.get(self.url).json()["project"]["skus"]
        with ThreadPoolExecutor(2) as pool:
            writes = list(pool.map(lambda s: self.owner.patch(self.skus + "/" + s["id"],
                                    json=write(3, enabled=False)), skus))
        saved, stale = sorted(writes, key=lambda r: r.status_code)
        self.assertEqual((saved.status_code, stale.status_code), (200, 409))
        self.assertEqual(stale.json()["current_version"], 4)
        self.assertEqual(stale.json()["differences"]["skus"], saved.json()["project"]["skus"])
        self.assertEqual(self.owner.get(self.url).json()["project"]["enabled_sku_count"], 1)
        other, uid = self.operator()
        self.assertEqual(other.post(self.skus, json=sku(4)).status_code, 403)
        self.owner.post(self.url + "/members", json={"user_id": uid})
        payload = sku(5, "C")
        self.assertEqual(other.post(self.skus, json=payload).status_code, 201)
        self.owner.delete(self.url + "/members/" + uid)
        self.assertEqual(other.post(self.skus, json=payload).status_code, 403)
        self.assertEqual(self.owner.patch("/api/projects/" + self.project("乙") + "/skus/" + first,
                                          json=write(1, color="黑")).status_code, 404)
        self.owner.post(self.url + "/cancel", json={"expected_version": 7})
        self.assertEqual(self.owner.post(self.skus, json=sku(8)).json()["code"], "project_archived")

    def test_manual_sources_conflict_only_on_overlapping_skus(self):
        a = self.add(sku(1))
        b = self.add(sku(2, "B", "灰"))
        source = draft(3, a, b)
        first = self.owner.post(self.drafts, json=source)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertTrue(self.owner.post(self.drafts, json=source).json()["replayed"])
        measured = dict(draft(4, b), raw_value="11.9cm", normalized_value="119", source_type="measured",
                        source_ref="实测记录 1")
        self.assertEqual(self.owner.post(self.drafts, json=measured).status_code, 201)
        stale = self.owner.post(self.drafts, json=draft(4, a))
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["current_version"], 5)
        self.assertEqual(len(stale.json()["differences"]["parameter_drafts"]), 2)
        project = self.owner.get(self.url).json()["project"]
        rows = project["parameter_drafts"]
        self.assertEqual(project["version"], 5)
        self.assertEqual([d["conflict_sku_ids"] for d in rows], [[b], [b]])
        self.assertEqual([(d["raw_value"], d["normalized_value"], d["unit"], d["source_ref"]) for d in rows],
                         [(" 约 12 厘米 ", "120", "mm", "供应商记录第 3 行"), ("11.9cm", "119", "mm", "实测记录 1")])
        self.assertCountEqual(rows[0]["sku_ids"], [a, b])
        self.assertIsNone(rows[0]["asset_version_id"])
        self.assertEqual(rows[0]["id"], first.json()["parameter_draft"]["id"])

    def test_impact_requires_version_and_acknowledgement_and_retains_sources(self):
        a = self.add(sku(1))
        b = self.add(sku(2, "B", "灰"))
        first = self.owner.post(self.drafts, json=draft(3, a)).json()["parameter_draft"]
        item = self.skus + "/" + a
        impact = item + "/impact"
        response = self.owner.get(impact + "?expected_version=4")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["parameter_draft_ids"], [first["id"]])
        self.assertTrue(response.json()["can_disable"])
        self.assertEqual(self.owner.get(impact).status_code, 422)
        self.assertEqual(self.owner.get(impact + "?expected_version=3").status_code, 409)
        denied = self.owner.patch(item, json=write(4, enabled=False))
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(denied.json()["code"], "sku_referenced")
        saved = self.owner.patch(item, json=write(4, enabled=False, acknowledge_impact=True))
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["project"]["parameter_drafts"], [first])
        self.assertFalse(self.owner.get(self.skus + "/" + b + "/impact?expected_version=5").json()["can_disable"])
        self.assertEqual(self.owner.post(self.drafts, json=draft(5, a)).status_code, 422)
        self.assertEqual(self.owner.patch(item, json=write(5, enabled=True)).status_code, 200)
        self.assertEqual(self.owner.get(self.drafts + "?expected_version=6").json()["parameter_drafts"], [first])
        self.assertEqual(self.owner.get(self.skus + "?expected_version=6").json()["total"], 2)
        other, _ = self.operator()
        for path in (self.drafts, self.skus, impact):
            self.assertEqual(other.get(path + "?expected_version=6").status_code, 403)
        self.assertEqual(other.post(self.drafts, json=draft(6, a)).status_code, 403)
        self.assertEqual(self.owner.post(self.url + "/cancel", json={"expected_version": 6}).status_code, 200)
        history = self.owner.get(impact + "?expected_version=7")
        self.assertEqual(history.status_code, 200)
        self.assertFalse(history.json()["can_disable"])

    def test_invalid_manual_draft_is_atomic_and_does_not_echo_input(self):
        a = self.add(sku(1))
        foreign = self.owner.post("/api/projects/" + self.project("乙") + "/skus", json=sku(1)).json()["sku"]["id"]
        payload = draft(2, a)
        for override in ({"unit": "  "}, {"source_ref": ""}, {"raw_value": " "}, {"sku_ids": []},
                         {"sku_ids": [a, foreign]}, {"sku_ids": [a, a]}, {"asset_version_id": foreign},
                         {"expected_version": True}, {"normalized_value": "x" * 201}, {"field_name": "a\0b"}):
            rejected = self.owner.post(self.drafts, json={**payload, **override})
            self.assertEqual(rejected.status_code, 422, rejected.text)
            self.assertTrue(rejected.json().get("message"))
            self.assertEqual(rejected.json()["request_id"], rejected.headers["X-Request-ID"])
            self.assertNotIn("供应商记录", rejected.text)
        self.assertEqual(self.owner.get(self.url).json()["project"]["parameter_drafts"], [])
        self.assertEqual(self.owner.post(self.drafts, json=payload).status_code, 201)
        for override in ({"code": " "}, {"color": "a" * 81}, {"code": "a\0b"}, {"enabled": False}):
            self.assertEqual(self.owner.post(self.skus, json={**sku(3), **override}).status_code, 422)
        self.assertEqual(self.owner.post(self.skus, json=sku(3, "🌿" * 80, "灰'色")).status_code, 201)

    def test_existing_0013_project_and_pending_assignment_survive_upgrade(self):
        schema = "upgrade_" + uuid4().hex
        files = [f for f in migration_files() if f[0][:4] <= "0013"]
        with self.store.database() as conn, conn.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cursor.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(schema)))
            with patch("backend.migrations.migration_files", return_value=files):
                migrate(cursor)
            cursor.execute("INSERT INTO stores(id,name) SELECT store_id,'test' FROM account_instance")
            cursor.execute("""INSERT INTO users(store_id,username,username_key,display_name,password_hash,role,status)
                SELECT id,'test','test','owner','fixture','owner','active' FROM stores""")
            cursor.execute("""INSERT INTO projects(store_id,name,created_by,owner_id,specification,version)
                SELECT store_id,'旧项目',id,id,'中号',7 FROM users RETURNING id""")
            pid = cursor.fetchone()[0]
            cursor.execute("""INSERT INTO account_assignments(store_id,user_id,kind,target_id,project_id)
                SELECT store_id,created_by,'project_input',id,id FROM projects RETURNING id""")
            assignment = cursor.fetchone()[0]
            self.assertIn("0014_project_products.sql", migrate(cursor))
            self.assertEqual(migrate(cursor), [])
            cursor.execute("""SELECT p.id,p.version,p.specification,a.id,a.completed_at,s.id
                FROM projects p JOIN account_assignments a ON a.project_id=p.id
                LEFT JOIN project_skus s ON s.project_id=p.id""")
            self.assertEqual(cursor.fetchall(), [(pid, 7, "中号", assignment, None, None)])
            conn.rollback()
