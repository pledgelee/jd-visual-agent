from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from backend.migrations import migrate, migration_files
from test_permissions import ProjectApiFixture


class LegacyAssignmentTests(ProjectApiFixture):
    def setUp(self):
        previous = [f for f in migration_files() if f[0][:4] < "0013"]
        with patch("backend.migrations.migration_files", return_value=previous):
            super().setUp()
            self.source, self.uid = self.operator()
            _, self.recipient = self.operator("recipient")

    def test_legacy_project_input_remains_unlinked_and_transferable_after_upgrade(self):
        columns = "SELECT id,user_id,kind,target_id,completed_at FROM account_assignments ORDER BY id"
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute("""INSERT INTO projects(store_id,name,created_by)
                SELECT store_id,'legacy',id FROM users WHERE role='owner' RETURNING id""")
            pid = cursor.fetchone()[0]
            # Free-form 0012 kinds can collide even with duplicate or unrelated targets.
            for target, completed in [(pid, False), (pid, False), (str(uuid4()), False), (pid, True)]:
                cursor.execute("""INSERT INTO account_assignments(store_id,user_id,kind,target_id,completed_at)
                    SELECT store_id,id,'project_input',%s,CASE WHEN %s THEN now() END FROM users WHERE id=%s""",
                    (target, completed, self.uid))
            cursor.execute(columns)
            original = cursor.fetchall()
            self.assertIn("0013_project_workspace.sql", migrate(cursor))
            self.assertEqual(migrate(cursor), [])
            cursor.execute(columns)
            self.assertEqual(cursor.fetchall(), original)
            cursor.execute("SELECT count(project_id) FROM account_assignments")
            self.assertEqual(cursor.fetchone()[0], 0)

        path = "/api/members/" + self.uid
        member = next(m for m in self.owner.get("/api/members").json()["members"] if m["id"] == self.uid)
        version = {"expected_version": member["version"]}
        blocked = self.owner.post(path + "/disable", json=version)
        self.assertEqual(blocked.status_code, 409)
        self.assertCountEqual([a["id"] for a in blocked.json()["blockers"]], [r[0] for r in original if not r[4]])
        moved = self.owner.post(path + "/reassign", json={**version, "target_id": self.recipient})
        self.assertEqual(moved.status_code, 200)
        disabled = self.owner.post(path + "/disable", json={"expected_version": moved.json()["member"]["version"]})
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual(self.source.get("/api/auth/session").status_code, 401)
        self.assertEqual(self.owner.get("/api/projects/" + pid).json()["project"]["assignments"], [])
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(columns)
            self.assertEqual(cursor.fetchall(), [
                (aid, uid if done else self.recipient, kind, target, done)
                for aid, uid, kind, target, done in original
            ])
            cursor.execute("UPDATE account_assignments SET completed_at=now() WHERE completed_at IS NULL")
            self.assertEqual(cursor.rowcount, 3)
            with self.assertRaises(psycopg2.errors.CheckViolation):
                cursor.execute("UPDATE account_assignments SET target_id=gen_random_uuid() WHERE id=%s",
                               (original[0][0],))
            connection.rollback()


class ProjectTests(ProjectApiFixture):
    def test_new_project_input_requires_matching_project_and_unique_assignment(self):
        pid = self.project()
        for linked, target, error in [(None, pid, psycopg2.errors.CheckViolation),
                                      (pid, str(uuid4()), psycopg2.errors.CheckViolation),
                                      (pid, pid, psycopg2.errors.UniqueViolation)]:
            with self.subTest(linked=linked, target=target), self.assertRaises(error):
                with self.store.database() as connection, connection.cursor() as cursor:
                    cursor.execute("""INSERT INTO account_assignments(store_id,user_id,kind,target_id,project_id)
                        SELECT store_id,id,'project_input',%s,%s FROM users WHERE role='owner'""", (target, linked))

    def test_existing_projects_and_member_ids_survive_0013(self):
        schema = "upgrade_" + uuid4().hex
        files = migration_files()
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cursor.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(schema)))
            with patch("backend.migrations.migration_files", return_value=[f for f in files if f[0][:4] < "0013"]):
                migrate(cursor)
            cursor.execute("INSERT INTO stores(id,name) SELECT store_id,'test' FROM account_instance")
            cursor.execute("""INSERT INTO users(store_id,username,username_key,display_name,password_hash,role,status)
                SELECT id,'test','test','owner','fixture','owner','active' FROM stores RETURNING id""")
            uid = cursor.fetchone()[0]
            cursor.execute("""INSERT INTO projects(store_id,name,created_by,status,version)
                SELECT store_id,'legacy',id,'archived',9 FROM users RETURNING id""")
            pid = cursor.fetchone()[0]
            cursor.execute("""INSERT INTO project_members(store_id,project_id,user_id)
                SELECT store_id,id,created_by FROM projects RETURNING id""")
            mid = cursor.fetchone()[0]
            self.assertIn("0013_project_workspace.sql", migrate(cursor))
            self.assertEqual(migrate(cursor), [])
            cursor.execute("""SELECT p.id,p.owner_id,m.id,e.action,e.version,p.archived_at IS NOT NULL
                FROM projects p JOIN project_members m ON m.project_id=p.id
                JOIN project_stage_events e ON e.project_id=p.id""")
            self.assertEqual(cursor.fetchall(), [(pid, uid, mid, "imported", 9, True)])
            connection.rollback()

    def test_creation_rolls_back_when_audit_fails(self):
        with patch("backend.projects.append_audit_event", side_effect=psycopg2.DatabaseError()):
            self.assertEqual(self.owner.post("/api/projects", json={"name": "draft"}).status_code, 503)
        with self.store.database() as connection, connection.cursor() as cursor:
            for table in ("projects","project_members","account_assignments","project_stage_events"):
                cursor.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
                self.assertEqual(cursor.fetchone()[0], 0)

    def test_personal_scope_replay_removal_and_transfer(self):
        creator, uid = self.operator()
        other, other_id = self.operator("other")
        body = {"name": "  抽纸盒  ", "category": "收纳", "specification": "大号", "idempotency_key": str(uuid4())}
        created = creator.post("/api/projects", json=body)
        self.assertEqual(created.status_code, 201, created.text)
        project = created.json()["project"]
        self.assertIn("project.edit", project["allowed_actions"])
        self.assertNotIn("project.manage", project["allowed_actions"])
        self.assertEqual(project["created_by"], uid)
        self.assertNotEqual(project["owner_id"], uid)
        url = "/api/projects/" + project["id"]
        self.assertEqual(creator.post("/api/projects", json=body).json()["project"]["id"], project["id"])
        self.assertEqual(creator.post("/api/projects", json={**body, "name": "异参"}).status_code, 409)
        self.assertEqual(creator.get("/api/me/tasks").json()["counts"], {"all": 1, "todo": 1, "in_progress": 0, "history": 0})
        self.assertEqual(self.owner.get("/api/me/tasks").json()["counts"]["all"], 0)
        self.assertEqual(self.owner.get("/api/projects?view=all").json()["counts"]["all"], 1)
        self.assertEqual(other.get(url).status_code, 403)
        self.assertEqual(other.get("/api/projects?member_id=" + uid).json()["counts"]["all"], 0)
        self.assertEqual(creator.post(url + "/members", json={"user_id": other_id}).status_code, 403)
        member = next(m for m in self.owner.get("/api/members").json()["members"] if m["id"] == uid)
        transfer = {"expected_version": member["version"], "target_id": other_id}
        admin = "/api/members/" + uid
        self.assertEqual(self.owner.post(admin + "/disable", json={"expected_version": member["version"]}).status_code, 409)
        self.assertEqual(self.owner.post(admin + "/reassign", json=transfer).status_code, 409)
        self.assertEqual(self.owner.post(url + "/members", json={"user_id": other_id}).status_code, 201)
        self.assertEqual(other.get("/api/me/tasks").json()["counts"]["in_progress"], 1)
        self.assertEqual(self.owner.post(admin + "/reassign", json=transfer).status_code, 200)
        self.assertEqual(other.get("/api/me/tasks").json()["counts"]["todo"], 1)
        self.assertEqual(self.owner.delete(url + "/members/" + uid).status_code, 200)
        self.assertEqual(creator.get(url).status_code, 403)
        self.assertEqual(creator.get("/api/me/tasks").json()["counts"]["all"], 0)
        self.assertEqual(creator.post("/api/projects", json=body).status_code, 403)
        self.assertEqual(self.owner.delete(url + "/members/" + other_id).status_code, 200)
        self.assertEqual(self.owner.get("/api/me/tasks").json()["counts"]["todo"], 1)

    def test_versions_stage_history_and_filters(self):
        url = "/api/projects/" + self.project()
        for invalid in ({"status": "completed"}, {"stage": "delivery"}, {"downloaded": True}, {"owner_id": str(uuid4())}):
            self.assertEqual(self.owner.patch(url, json={"expected_version": 1, **invalid}).status_code, 422)
        for target in ("shoot", "review"):
            response = self.owner.post(url + "/advance", json={
                "expected_project_version": 1, "target_stage": target, "idempotency_key": str(uuid4())})
            self.assertEqual(response.status_code, 409)
            self.assertTrue(response.json()["blockers"])
        self.assertEqual(self.owner.post(url + "/advance", json={
            "expected_project_version": 1, "target_stage": "shoot", "approved": True,
            "idempotency_key": str(uuid4())}).status_code, 422)
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda name: self.owner.patch(url, json={"expected_version": 1, "name": name}),
                                      ["盒甲", "盒乙"]))
        ok, stale = sorted(responses, key=lambda res: res.status_code)
        self.assertEqual((ok.status_code, stale.status_code), (200, 409))
        self.assertEqual(stale.json()["current"]["name"], ok.json()["project"]["name"])
        self.assertIn("name", stale.json()["differences"])
        for i in range(3):
            self.project(f"盒{i}")
        page = "/api/me/tasks?q=盒&stage=input&page_size=2&page="
        rows = [self.owner.get(page + str(i)).json() for i in (1, 2, 3)]
        self.assertEqual([r["counts"]["todo"] for r in rows], [4, 4, 4])
        self.assertEqual(len({p["id"] for r in rows for p in r["projects"]}), 4)
        self.assertEqual(self.owner.post(url + "/cancel", json={"expected_version": 2}).status_code, 200)
        history = self.owner.get("/api/me/tasks?view=history").json()
        self.assertEqual(history["counts"], {"all": 4, "todo": 3, "in_progress": 0, "history": 1})
        self.assertEqual(history["projects"][0]["status"], "cancelled")
        detail = self.owner.get(url).json()["project"]
        self.assertEqual(detail["stage"], "input")
        self.assertEqual([e["action"] for e in detail["timeline"]], ["cancelled", "edited", "created"])
        self.assertEqual(self.owner.patch(url, json={"expected_version": 3, "name": "覆盖"}).status_code, 409)
