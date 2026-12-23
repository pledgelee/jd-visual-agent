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

    def invite(self, owner, username, display_name="运营"):
        token = secrets.token_hex(32)
        result = owner.post("/api/members", json={"username": username, "display_name": display_name, "token": token})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn(token, result.text)
        return result.json()["member"]["id"], token

    def activate(self, token, password="member-password"):
        client = self.client()
        result = client.post("/api/invitations/accept", json={"token": token, "password": password})
        self.assertEqual(result.status_code, 200, result.text)
        return client

    def reauth(self, client, password=PASSWORD):
        result = client.post("/api/auth/reauthenticate", json={"password": password})
        self.assertEqual(result.status_code, 200, result.text)

    def test_invitation_is_hashed_one_time_casefolded_and_replay_is_audited(self):
        owner = self.owner()
        member_id, token = self.invite(owner, "Bob")
        rows = self.query("SELECT token_hash,expires_at FROM invitations WHERE user_id=%s", member_id)
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0][0].hex(), token)
        self.assertNotIn(token, str(self.query("SELECT * FROM audit_events")))
        member = self.activate(token)
        identity = self.login(member, " BOB ", "member-password").json()
        self.assertEqual(identity["user"]["id"], member_id)
        replay = self.client().post("/api/invitations/accept", json={"token": token, "password": "another-password"})
        self.assertEqual(replay.status_code, 410)
        row = self.query("SELECT action,result FROM audit_events WHERE action='account_activated' ORDER BY id")
        self.assertEqual(row, [("account_activated", "succeeded"), ("account_activated", "denied")])

    def test_reset_revokes_sessions_and_failed_login_is_rate_limited(self):
        owner = self.owner()
        member_id, token = self.invite(owner, "bob")
        member = self.activate(token)
        self.login(member, "bob", "member-password")
        reset_token = secrets.token_hex(32)
        reset = owner.post(f"/api/members/{member_id}/reset-password",
                           json={"expected_version": 2, "token": reset_token})
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertNotIn(reset_token, reset.text)
        live_sessions = self.query("SELECT id,revoked_at FROM sessions WHERE user_id=%s", member_id)
        self.assertTrue(live_sessions and all(row[1] is None for row in live_sessions), live_sessions)
        self.assertEqual(member.get("/api/auth/session").status_code, 200)
        first = self.client().post("/api/auth/reset-password",
                                   json={"token": reset_token, "password": "new-member-password"})
        self.assertEqual(first.status_code, 200, first.text)
        live_sessions = self.query("SELECT id,revoked_at FROM sessions WHERE user_id=%s", member_id)
        self.assertTrue(live_sessions and all(row[1] is not None for row in live_sessions), live_sessions)
        self.assertIsNotNone(self.query("SELECT used_at FROM password_reset_tokens WHERE user_id=%s", member_id)[0][0])
        self.assertEqual(member.get("/api/auth/session").status_code, 401)
        replay = self.client().post("/api/auth/reset-password",
                                    json={"token": reset_token, "password": "new-member-password"})
        self.assertEqual(replay.status_code, 410)
        authenticated = self.client()
        self.assertEqual(self.login(authenticated, "bob", "new-member-password").status_code, 200)
        login = self.client()
        for _ in range(5):
            response = login.post("/api/auth/login", json={"username": "bob", "password": "wrong-password"})
            self.assertEqual(response.status_code, 401)
        response = login.post("/api/auth/login", json={"username": "bob", "password": "new-member-password"})
        self.assertEqual(response.status_code, 429)
        self.assertNotIn("bob", str(self.query("SELECT * FROM login_attempts")))

    def test_reauthentication_guards_disable_reassignment_and_atomic_owner_transfer(self):
        owner = self.owner()
        first_id, first_token = self.invite(owner, "first")
        second_id, second_token = self.invite(owner, "second")
        first_client = self.activate(first_token)
        self.login(first_client, "first", "member-password")
        second_client = self.activate(second_token)
        self.login(second_client, "second", "member-password")
        self.query("""INSERT INTO account_assignments(store_id,user_id,kind,target_id)
            SELECT store_id,id,'todo',gen_random_uuid() FROM users WHERE id=%s""", first_id)
        self.query("""UPDATE sessions SET verified_at=now()-interval '16 minutes' WHERE user_id=%s
            AND revoked_at IS NULL""", owner.get("/api/auth/session").json()["user"]["id"])
        denied = owner.post(f"/api/members/{first_id}/disable", json={"expected_version": 2})
        self.assertEqual(denied.status_code, 403)
        self.reauth(owner)
        blocked = owner.post(f"/api/members/{first_id}/disable", json={"expected_version": 2})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(len(owner.get(f"/api/members/{first_id}/impact").json()["assignments"]), 1)
        moved = owner.post(f"/api/members/{first_id}/reassign",
                           json={"expected_version": 2, "target_id": second_id})
        self.assertEqual(moved.status_code, 200, moved.text)
        disabled = owner.post(f"/api/members/{first_id}/disable", json={"expected_version": 3})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(first_client.get("/api/auth/session").status_code, 401)
        current_owner_id = owner.get("/api/auth/session").json()["user"]["id"]
        self.reauth(owner)
        requested = owner.post("/api/owner-transfers", json={"target_id": second_id, "expected_version": 2})
        self.assertEqual(requested.status_code, 200, requested.text)
        transfer_id = requested.json()["transfer"]["id"]
        conflict = owner.post("/api/owner-transfers", json={"target_id": first_id, "expected_version": 4})
        self.assertEqual(conflict.status_code, 409)
        self.reauth(second_client, "member-password")
        accepted = second_client.post(f"/api/owner-transfers/{transfer_id}/accept", json={})
        self.assertEqual(accepted.status_code, 200, accepted.text)
        roles = self.query("SELECT username,role FROM users ORDER BY username")
        self.assertEqual(dict(roles)["second"], "owner")
        self.assertEqual(dict(roles)["Alice"], "operator")
        self.assertEqual(owner.get("/api/auth/session").status_code, 401)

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
