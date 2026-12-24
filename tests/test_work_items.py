"""T-25, using authenticated sessions and the isolated PostgreSQL fixture."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from backend.accounts import Accounts
from backend.projects import Projects, ProjectError
from backend.work_items import Target, Workflow, WorkItems
from test_permissions import ProjectApiFixture


class WorkItemTests(ProjectApiFixture):
    def test_generic_approvals_cannot_create_business_decisions(self):
        path = "/api/projects/" + self.project() + "/approvals"
        for kind in ("fact_final", "creative_final", "budget_final", "artifact_final",
                     "conflict_resolution", "optional_exclusion"):
            result = self.owner.post(path, json={
                "approval_type": kind, "target_type": "fact", "target_id": str(uuid4()),
                "target_version": 1, "decision": "approved",
            })
            self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(self.owner.get(path).json()["approvals"], [])

    def draft(self):
        operator, uid = self.operator()
        project = operator.post("/api/projects", json={"name": "样例盒"}).json()["project"]
        return operator, uid, "/api/projects/" + project["id"], {
            "kind": "project_review", "target_id": project["id"], "target_version": 1,
            "idempotency_key": str(uuid4()), "reason": "请复核规格",
        }

    def test_submit_frozen_review_to_owner_tasks_once(self):
        operator, uid, url, body = self.draft()
        path = url + "/work-items"
        result = operator.post(path, json=body)
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.json(), operator.post(path, json=body).json())
        self.assertEqual(operator.post(path, json=body | {"reason": "异参"}).status_code, 409)
        items = self.owner.get(path).json()["work_items"]
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["submitted_by"], uid)
        self.assertEqual(item["snapshot"]["name"], "样例盒")
        self.assertEqual(item["status"], "open")
        self.assertIn("approve", item["allowed_actions"])
        self.assertEqual(len(item["target_digest"]), 64)
        project = self.owner.get("/api/me/tasks?view=todo").json()["projects"][0]
        self.assertEqual(project["todo_count"], 1)
        self.assertEqual(project["work_item_id"], item["id"])
        self.assertEqual(item["events"][0]["audit_id"], result.json()["audit_id"])

    def opened(self):
        operator, uid, url, body = self.draft()
        path = url + "/work-items"
        wid = operator.post(path, json=body).json()["work_item_id"]
        return operator, uid, url, path + "/" + wid + "/actions"

    @staticmethod
    def action(action="approve", reason=""):
        return dict(action=action, idempotency_key=str(uuid4()), reason=reason)

    def test_owner_decision_is_atomic_and_replayable(self):
        operator, _, url, path = self.opened()
        body = self.action()
        self.assertEqual(operator.post(path, json=body).status_code, 403)
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda _: self.owner.post(path, json=body), range(2)))
        self.assertEqual([r.status_code for r in responses], [200, 200])
        self.assertEqual(responses[0].json(), responses[1].json())
        self.assertEqual(self.owner.post(path, json=body | {"action": "reject", "reason": "异参"}).status_code, 409)
        self.assertEqual(self.owner.post(path, json=self.action()).status_code, 409)
        project = operator.get(url).json()["project"]
        self.assertEqual((project["reviewed_version"], project["stage"]), (1, "input"))
        self.assertEqual(self.owner.get("/api/me/tasks").json()["counts"]["todo"], 0)
        item = operator.get(url + "/work-items").json()["work_items"][0]
        self.assertEqual([e["action"] for e in item["events"]], ["submit", "approve"])
        self.assertEqual(self.owner.get(url + "/authorizations").json()["authorizations"], [])

    def test_edit_supersedes_and_replaces_open_review_without_adoption(self):
        operator, _, url, path = self.opened()
        self.assertEqual(operator.patch(url, json={"expected_version": 1, "name": "新盒"}).status_code, 200)
        stale = self.owner.post(path, json=self.action())
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["differences"]["name"], "新盒")
        self.assertEqual(stale.json()["current"]["name"], "新盒")
        self.assertEqual(stale.json()["current_version"], 2)
        current, previous = self.owner.get(url + "/work-items").json()["work_items"]
        self.assertEqual((current["target_version"], previous["status"]), (2, "superseded"))
        self.assertEqual(previous["snapshot"]["name"], "样例盒")
        self.assertEqual(current["status"], "open")
        self.assertIsNone(self.owner.get(url).json()["project"]["reviewed_version"])
        self.assertEqual(self.owner.get("/api/me/tasks").json()["projects"][0]["todo_count"], 1)

    def test_assignment_transfers_before_disable_and_cancellation_closes_history(self):
        operator, uid = self.operator()
        other, other_id = self.operator("second")
        pid = self.project()
        url = "/api/projects/" + pid
        for user_id in (uid, other_id):
            self.owner.post(url + "/members", json={"user_id": user_id})
        payload = dict(kind="reshoot", target_id=pid, target_version=1, assignee_id=uid,
                       reason="补拍抽纸口", idempotency_key=str(uuid4()))
        result = self.owner.post(url + "/work-items", json=payload)
        self.assertEqual(result.status_code, 201, result.text)
        wid = result.json()["work_item_id"]
        action = url + "/work-items/" + wid + "/actions"
        self.assertEqual(operator.post(action, json=self.action("start")).status_code, 200)
        member = next(m for m in self.owner.get("/api/members").json()["members"] if m["id"] == uid)
        admin = "/api/members/" + uid
        version = dict(expected_version=member["version"])
        self.assertEqual(self.owner.post(admin + "/disable", json=version).status_code, 409)
        self.assertEqual(self.owner.post(admin + "/reassign", json=version | {"target_id": other_id}).status_code, 200)
        self.assertEqual(operator.post(action, json=self.action("complete")).status_code, 403)
        self.assertEqual(other.get("/api/me/tasks").json()["projects"][0]["work_item_id"], wid)
        self.assertEqual(self.owner.post(admin + "/disable", json=dict(expected_version=member["version"]+1)).status_code, 200)
        current = self.owner.get(url).json()["project"]
        self.assertEqual(self.owner.post(url + "/cancel", json=dict(expected_version=current["version"])).status_code, 200)
        item = other.get(url + "/work-items").json()["work_items"][0]
        self.assertEqual(item["status"], "cancelled")
        self.assertEqual([e["action"] for e in item["events"]], ["submit", "start", "reassign", "cancel"])
        self.assertEqual(other.get(url).json()["project"]["pending_count"], 0)

    def test_forged_asset_and_cross_project_targets_never_open_a_review(self):
        operator, _, url, body = self.draft()
        review = dict(approval_type="operator_review", target_type="asset", target_id=str(uuid4()),
                      target_version=1, idempotency_key=str(uuid4()))
        self.assertEqual(operator.post(url + "/approvals", json=review).status_code, 409)
        other = operator.post("/api/projects", json={"name": "另一项目"}).json()["project"]
        self.assertEqual(operator.post(url + "/work-items", json=body | {"target_id": other["id"]}).status_code, 409)
        self.assertEqual(operator.post(url + "/work-items", json=body | {"target_digest": "fake"}).status_code, 422)
        self.assertEqual(operator.get(url + "/work-items").json()["work_items"], [])
        self.assertEqual(self.owner.get(url + "/approvals").json()["approvals"], [])

    def test_reason_withdrawal_and_approved_history_after_edit(self):
        operator, _, url, path = self.opened()
        self.assertEqual(self.owner.post(path, json=self.action("reject", "  ")).status_code, 422)
        rejection = self.owner.post(path, json=self.action("reject", "缺少规格"))
        self.assertEqual(rejection.json()["approval"]["reason"], "缺少规格")
        def again():
            body = dict(kind="project_review", target_id=url.split("/")[-1], target_version=1,
                        idempotency_key=str(uuid4()))
            new = operator.post(url + "/work-items", json=body)
            return url + "/work-items/" + new.json()["work_item_id"] + "/actions"
        path = again()
        self.assertEqual(operator.post(path, json=self.action("withdraw")).status_code, 200)
        self.assertEqual(self.owner.post(path, json=self.action()).status_code, 409)
        path = again()
        self.assertEqual(self.owner.post(path, json=self.action()).status_code, 200)
        changed = operator.patch(url, json={"expected_version": 1, "specification": "中号"})
        self.assertIsNone(changed.json()["project"]["reviewed_version"])
        history = operator.get(url + "/work-items").json()["work_items"]
        self.assertEqual([i["status"] for i in history], ["superseded", "cancelled", "done"])
        self.assertEqual(history[2]["events"][-1]["reason"], "缺少规格")
        self.assertEqual([i["decision"] for i in operator.get(url + "/approvals").json()["approvals"]],
                         ["approved", "revoked", "rejected"])

    def test_new_owner_inherits_the_same_review_and_previous_session_is_invalid(self):
        operator, uid, url, path = self.opened()
        member = next(m for m in self.owner.get("/api/members").json()["members"] if m["id"] == uid)
        transfer = self.owner.post("/api/owner-transfers", json={
            "target_id": uid, "expected_version": member["version"]}).json()["transfer"]
        self.assertEqual(operator.post("/api/owner-transfers/" + transfer["id"] + "/accept", json={}).status_code, 200)
        self.assertEqual(self.owner.get(url).status_code, 401)
        new_owner = self.new_client()
        self.login(new_owner, "operator", "operator-password")
        item = new_owner.get(url + "/work-items").json()["work_items"][0]
        self.assertEqual(item["assignee_id"], uid)
        self.assertEqual(item["events"][-1]["action"], "reassign")
        self.assertEqual(new_owner.post(path, json=self.action()).status_code, 200)

    def test_same_version_digest_change_is_invalidated_even_when_decision_returns_409(self):
        operator, _, url, path = self.opened()
        with self.store.database() as conn, conn.cursor() as cursor:
            cursor.execute("UPDATE projects SET specification='变化' WHERE id=%s", (url.split("/")[-1],))
        result = self.owner.post(path, json=self.action())
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["differences"], {"specification": "变化"})
        old = operator.get(url + "/work-items").json()["work_items"][-1]
        self.assertEqual(old["status"], "superseded")
        self.assertIsNone(operator.get(url).json()["project"]["reviewed_version"])

    def test_rollback_on_audit_failure_then_retry(self):
        operator, _, url, path = self.opened()
        body = self.action()
        with self.store.database() as conn, conn.cursor() as cursor:
            cursor.execute("""ALTER TABLE events ADD CONSTRAINT unavailable
                               CHECK (action <> 'approval_decided') NOT VALID""")
        self.assertEqual(self.owner.post(path, json=body).status_code, 503)
        self.assertIsNone(operator.get(url).json()["project"]["reviewed_version"])
        self.assertEqual(self.owner.get(url + "/work-items").json()["work_items"][0]["status"], "open")
        with self.store.database() as conn, conn.cursor() as cursor:
            cursor.execute("ALTER TABLE events DROP CONSTRAINT unavailable")
        self.assertEqual(self.owner.post(path, json=body).status_code, 200)

    def test_domain_only_callbacks_and_single_extension_in_same_transaction(self):
        pid = self.project()
        target = str(uuid4())
        with self.store.database() as conn, conn.cursor() as cursor:
            cursor.execute("""CREATE TABLE sample_cycle(project_id uuid, id uuid, rounds int);
                INSERT INTO sample_cycle VALUES (%s,%s,2)""", (pid, target))

        def load(db, project, obj):
            row = db.one("SELECT * FROM sample_cycle WHERE project_id=%s AND id=%s FOR UPDATE", project, obj)
            return Target(project, obj, 1, dict(row)) if row else None

        def apply(db, item, action, approval):
            if item["kind"] == "revision_extension" and action == "approve":
                db.execute("UPDATE sample_cycle SET rounds=rounds+1 WHERE id=%s", item["target_id"])

        for kind in ("fact_final", "creative_final", "budget_final", "artifact_final",
                     "conflict_resolution", "optional_exclusion", "revision_extension"):
            with self.subTest(kind=kind), self.store.database() as conn:
                db = Accounts(conn, uuid4(), lock=True)
                db.require_session(self.owner.cookies["jd_session"])
                service = WorkItems(Projects(db), pid)
                flow = Workflow(kind, "sample_cycle", "合成样例", load, apply)
                create, key = uuid4(), uuid4()
                opened = service.submit(flow, target, 1, create)
                self.assertEqual(opened, service.submit(flow, target, 1, create))
            path = "/api/projects/" + pid + "/work-items/" + opened["work_item_id"] + "/actions"
            self.assertEqual(self.owner.post(path, json=self.action()).status_code, 409)
            with self.store.database() as conn:
                db = Accounts(conn, uuid4(), lock=True)
                db.require_session(self.owner.cookies["jd_session"])
                service = WorkItems(Projects(db), pid)
                result = service.act(flow, opened["work_item_id"], "approve", key)
                self.assertEqual(result["approval"]["decision"], "approved")
                self.assertEqual(result, service.act(flow, opened["work_item_id"], "approve", key))
        with self.store.database() as conn, conn.cursor() as cursor:
            cursor.execute("SELECT rounds FROM sample_cycle")
            self.assertEqual(cursor.fetchone()[0], 3)
        self.assertEqual(self.owner.get("/api/projects/" + pid + "/authorizations").json()["authorizations"], [])
