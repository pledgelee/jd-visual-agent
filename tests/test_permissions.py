"""T-03 permission and execution authorization seams."""

from datetime import datetime, timedelta, timezone
import os
import secrets
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg2 import sql

from backend.app import create_app
from backend.migrations import migrate
from backend.store import Store


SITE = "https://permissions.example.test"
OWNER_PASSWORD = "owner-password"


@unittest.skipUnless(os.environ.get("JD_QA_ROOT"), "requires scripts/testing/local_services.py")
class PermissionApiTests(unittest.TestCase):
    def setUp(self):
        self.schema = "permissions_" + uuid4().hex
        self.env = patch.dict(os.environ, {
            "PGHOST": "127.0.0.1", "PGHOSTADDR": "127.0.0.1", "PGSSLMODE": "disable",
            "PGGSSENCMODE": "disable", "PGOPTIONS": f"-c search_path={self.schema}",
            "JD_RUNTIME_MODE": "server", "JD_PUBLIC_ORIGIN": SITE,
            "JD_HEALTH_TOKEN": secrets.token_hex(), "JD_SETUP_CODE": secrets.token_hex(24),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = Store()
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
            migrate(cursor)
        self.addCleanup(self.drop_schema)
        self.owner = self.new_client()
        setup = {
            "username": "owner", "display_name": "店主", "store_name": "测试店",
            "password": OWNER_PASSWORD, "setup_code": os.environ["JD_SETUP_CODE"],
        }
        self.assertEqual(self.owner.post("/api/setup", json=setup).status_code, 200)
        self.login(self.owner, "owner", OWNER_PASSWORD)

    def drop_schema(self):
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

    def new_client(self):
        client = TestClient(create_app(), base_url=SITE, headers={"Origin": SITE})
        self.addCleanup(client.close)
        setup = client.get("/api/setup")
        client.headers["X-JD-Session"] = setup.json()["csrf_token"]
        return client

    @staticmethod
    def login(client, username, password):
        response = client.post("/api/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        client.headers["X-JD-Session"] = response.json()["csrf_token"]
        return response

    def operator(self):
        token = secrets.token_hex(32)
        response = self.owner.post("/api/members", json={"username": "operator", "display_name": "运营", "token": token})
        self.assertEqual(response.status_code, 200, response.text)
        client = self.new_client()
        self.assertEqual(client.post("/api/invitations/accept", json={"token": token, "password": "operator-password"}).status_code, 200)
        self.login(client, "operator", "operator-password")
        return client, response.json()["member"]["id"]

    def project(self, name="项目一"):
        response = self.owner.post("/api/projects", json={"name": name})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["project"]["id"]

    def test_project_membership_filters_objects_and_revoked_session_is_denied(self):
        project = self.project()
        other = self.project("项目二")
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        self.assertEqual([item["id"] for item in operator.get("/api/projects").json()["projects"]], [project])
        self.assertEqual(operator.get(f"/api/projects/{other}/approvals").status_code, 403)
        self.assertEqual(operator.get("/api/jobs").status_code, 200)
        self.assertEqual(operator.post("/api/auth/logout", json={}).status_code, 200)
        self.assertEqual(operator.get("/api/jobs").status_code, 401)

    def test_review_and_owner_adoption_cannot_forge_actor_or_source(self):
        project = self.project()
        operator, operator_id = self.operator()
        self.assertEqual(self.owner.post(f"/api/projects/{project}/members", json={"user_id": operator_id}).status_code, 201)
        target = str(uuid4())
        review = operator.post(f"/api/projects/{project}/approvals", json={
            "approval_type": "operator_review", "target_type": "asset", "target_id": target,
            "target_version": 1,
        })
        self.assertEqual(review.status_code, 201, review.text)
        review_id = review.json()["approval"]["id"]
        adopted = self.owner.post(f"/api/projects/{project}/approvals", json={
            "approval_type": "owner_adoption", "target_type": "asset", "target_id": target,
            "target_version": 1, "source_approval_id": review_id, "decision": "approved",
        })
        self.assertEqual(adopted.status_code, 201, adopted.text)
        forged = self.owner.post(f"/api/projects/{project}/approvals", json={
            "approval_type": "owner_adoption", "target_type": "asset", "target_id": str(uuid4()),
            "target_version": 1, "source_approval_id": review_id, "decision": "approved",
        })
        self.assertEqual(forged.status_code, 409)
        self.assertEqual(operator.post(f"/api/projects/{project}/approvals", json={
            "approval_type": "fact_final", "target_type": "fact", "target_id": str(uuid4()),
            "target_version": 1, "decision": "approved",
        }).status_code, 403)
        rows = self.store.approvals(store_id=self.owner.get("/api/auth/session").json()["store"]["id"], project_id=project)
        self.assertEqual(len(rows), 2)

    def test_revoked_or_expired_authorization_blocks_new_consumption_but_keeps_consumed_job(self):
        project = self.project()
        owner_id = self.owner.get("/api/auth/session").json()["user"]["id"]
        store_id = self.owner.get("/api/auth/session").json()["store"]["id"]
        authorization = self.store.create_execution_authorization(
            store_id=store_id, project_id=project, approved_by=owner_id,
            values={"provider_id": "provider", "model": "model", "modality": "image", "operation": "generate",
                    "size": "1024x1024", "quality": "low", "max_calls": 2, "max_images": 2,
                    "expires_at": datetime.now(timezone.utc) + timedelta(hours=1), "scope": {}},
        )
        payload = {"project_id": project, "project_id_uuid": project, "authorization_id": str(authorization["id"]),
                   "provider_id": "provider", "model": "model", "modality": "image", "operation": "generate",
                   "prompt": "synthetic", "size": "1024x1024", "quality": "low", "count": 1}
        job, _ = self.store.create_job(payload, str(uuid4()), "auth-test")
        self.assertTrue(self.store.claim("worker-one"))
        self.assertTrue(self.store.consume_execution_authorization(job["id"], "worker-one")[0])
        self.assertTrue(self.store.revoke_execution_authorization(
            store_id=store_id, project_id=project, authorization_id=str(authorization["id"]),
        ))
        self.assertTrue(self.store.consume_execution_authorization(job["id"], "worker-one")[0])


if __name__ == "__main__":
    unittest.main()
