"""T-02 public HTTP, migration and transactional audit contracts on isolated PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
import os
import secrets
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg2 import sql

from backend.app import create_app
from backend.accounts import matches
from backend.migrations import migrate
from backend.store import Store


SITE = "https://accounts.example.test"
PASSWORD = "synthetic-password"


@unittest.skipUnless(os.environ.get("JD_QA_ROOT"), "requires scripts/testing/local_services.py")
class Accounts(unittest.TestCase):
    def setUp(self):
        self.assertEqual(os.environ.get("PGHOST"), "127.0.0.1")
        self.assertEqual(os.environ.get("PGDATABASE"), "jd_visual_qa")
        self.assertTrue(all(os.environ.get(key) for key in ("PGPORT", "PGUSER", "PGPASSWORD")))
        schema = "accounts_" + uuid4().hex
        self.setup = dict(setup_code=secrets.token_hex(24), store_name="测试店", username="Alice",
                          display_name="店主", password=PASSWORD)
        env = patch.dict(os.environ, {
            "PGHOSTADDR": "127.0.0.1", "PGOPTIONS": f"-c search_path={schema}",
            "JD_RUNTIME_MODE": "server", "JD_PUBLIC_ORIGIN": SITE,
            "JD_HEALTH_TOKEN": secrets.token_hex(), "JD_SETUP_CODE": self.setup["setup_code"],
            "JD_WORKBENCH_USERNAME": "old", "JD_WORKBENCH_PASSWORD": "unused", "JD_SESSION_TOKEN": "old",
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = Store()
        self.query(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(self.query, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        with self.store.database() as connection, connection.cursor() as cursor:
            migrate(cursor)

    def query(self, statement, *values):
        with self.store.database() as connection, connection.cursor() as cursor:
            cursor.execute(statement, values)
            return cursor.fetchall() if cursor.description else []

    def client(self):
        client = TestClient(create_app(), base_url=SITE, headers={"Origin": SITE})
        self.addCleanup(client.close)
        bootstrap = client.get("/api/setup")
        self.assertEqual(bootstrap.status_code, 200)
        client.headers["X-JD-Session"] = bootstrap.json()["csrf_token"]
        return client

    def test_setup_refuses_untrusted_writes_and_audits_without_secrets(self):
        client = self.client()
        for headers, code in [
            ({"Origin": "https://different.test"}, 403),
            ({"X-JD-Session": "bogus"}, 403),
            ({"Origin": ""}, 403),
        ]:
            self.assertEqual(client.post("/api/setup", json=self.setup, headers=headers).status_code, code)
        wrong = dict(self.setup, setup_code="unknown")
        self.assertEqual(client.post("/api/setup", json=wrong).status_code, 403)
        invalid = client.post("/api/setup", json=dict(self.setup, role="owner"))
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn(PASSWORD, invalid.text)
        self.assertEqual(invalid.json()["request_id"], invalid.headers["x-request-id"])
        self.assertFalse(client.get("/api/setup").json()["initialized"])
        rows = self.query("SELECT * FROM audit_events WHERE result='denied'")
        self.assertEqual(len(rows), 5)
        for secret in [self.setup["setup_code"], PASSWORD, "unknown", "bogus"]:
            self.assertNotIn(secret, str(rows))

    def owner(self):
        owner = self.client()
        self.assertEqual(owner.post("/api/setup", json=self.setup).status_code, 200)
        self.login(owner, "alice")
        return owner

    def login(self, client, name, password=PASSWORD):
        response = client.post("/api/auth/login", json={"username": name, "password": password})
        self.assertEqual(response.status_code, 200)
        client.headers["X-JD-Session"] = response.json()["csrf_token"]
        return response

    def test_database_session_survives_restart_and_authenticates_events_and_workbench(self):
        client = self.client()
        self.assertEqual(client.post("/api/setup", json=self.setup).status_code, 200)
        row = self.query("SELECT username_key,status,password_hash FROM users")[0]
        self.assertEqual(row[0:2], ("alice", "active"))
        self.assertTrue(matches(PASSWORD, row[2]))
        prelogin = client.cookies["jd_session"]
        response = self.login(client, "  alice ")
        cookie = client.cookies["jd_session"]
        self.assertNotEqual(cookie, prelogin)
        for flag in ("httponly", "secure", "samesite=strict"):
            self.assertIn(flag, response.headers["set-cookie"].lower())
        identity = response.json()
        self.assertEqual(identity["user"]["role"], "owner")
        self.assertEqual(identity["store"]["name"], "测试店")
        self.assertIsNone(identity["pending_transfer"])
        for secret in [cookie, PASSWORD, "password_hash"]:
            self.assertNotIn(secret, response.text)
        self.assertNotIn(cookie, str(self.query("SELECT * FROM sessions")))
        client = TestClient(create_app(), base_url=SITE, headers={"Origin": SITE}, cookies=client.cookies)
        self.addCleanup(client.close)
        self.assertEqual(client.get("/api/auth/session").json(), identity)
        self.assertEqual(client.get("/api/setup").json()["csrf_token"], identity["csrf_token"])
        self.assertEqual(client.get("/api/session").json()["token"], identity["csrf_token"])
        event = client.get("/api/audit-events").json()["items"][0]
        self.assertEqual(event["action"], "login")
        self.assertEqual(event["actor_id"], identity["user"]["id"])
        self.assertEqual(client.get("/api/jobs").status_code, 200)
        payload = dict(provider_id="isolated-qa", model="test", prompt="test", idempotency_key=str(uuid4()))
        proof = {"X-JD-Session": identity["csrf_token"]}
        result = client.post("/api/jobs", headers=proof, json=payload)
        self.assertEqual(result.status_code, 403)
        self.assertIn("付费", result.json()["detail"])

    def test_only_one_concurrent_setup_creates_an_active_owner(self):
        clients = [self.client(), self.client()]
        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(lambda c: c.post("/api/setup", json=self.setup), clients))
        self.assertEqual(sorted(response.status_code for response in results), [200, 409])
        self.assertTrue(clients[0].get("/api/setup").json()["initialized"])
        self.assertEqual(self.query("SELECT count(*) FROM stores"), [(1,)])
        rows = self.query("SELECT role,status,password_hash FROM users")
        self.assertEqual([(r, s) for r, s, _ in rows], [("owner", "active")])
        self.assertTrue(rows[0][2].startswith("scrypt$"))
        self.assertNotIn(PASSWORD, rows[0][2])
        self.assertEqual(self.query("SELECT action,result FROM audit_events ORDER BY id"),
                         [("account_initialized", "succeeded"), ("account_initialized", "denied")])
