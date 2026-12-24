"""T-02 public HTTP, migration and transactional audit contracts on isolated PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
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
        self.assertEqual(self.query("SELECT user_id FROM account_assignments WHERE completed_at IS NULL"), [(second_id,)])
        disabled = owner.post(f"/api/members/{first_id}/disable", json={"expected_version": 3})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(first_client.get("/api/auth/session").status_code, 401)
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

    def test_permissions_and_session_bound_csrf_fail_with_actor_and_safe_code(self):
        owner = self.owner()
        uid, token = self.invite(owner, "operator")
        operator = self.activate(token)
        self.login(operator, "operator", "member-password")
        for path in ("/api/jobs", "/api/audit-events", "/api/members"):
            self.assertEqual(operator.get(path).status_code, 403)
        new = {"username": "other", "display_name": "private name", "token": secrets.token_hex(32)}
        response = operator.post("/api/members", json=new)
        self.assertEqual(response.status_code, 403)
        bad = owner.post("/api/members", json=new, headers={"X-JD-Session": operator.headers["X-JD-Session"]})
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(self.query("SELECT actor_id,error_code FROM audit_events WHERE result='denied' ORDER BY id"),
                         [(uid, "access_denied"), (owner.get("/api/auth/session").json()["user"]["id"], "csrf_invalid")])
        self.assertEqual(len(owner.get("/api/members").json()["members"]), 2)
        for secret in (new["token"], new["display_name"], "member-password"):
            self.assertNotIn(secret, str(self.query("SELECT * FROM audit_events")))
        invalid = owner.post("/api/members/bad-id/reset-password", json={"expected_version": 2, "token": new["token"]})
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn(new["token"], invalid.text)

    def test_invitation_expiry_revocation_duplicate_and_no_account_change_on_audit_failure(self):
        owner = self.owner()
        uid, token = self.invite(owner, "bob")
        duplicate = owner.post("/api/members", json={
            "username": " BOB ", "display_name": "重名", "token": secrets.token_hex(32),
        })
        self.assertEqual(duplicate.status_code, 409)
        self.query("UPDATE invitations SET expires_at=now()-interval '1 second' WHERE user_id=%s", uid)
        expired = self.client().post("/api/invitations/accept",
                                     json={"token": token, "password": "invitation-password"})
        self.assertEqual(expired.status_code, 410)
        reissued = secrets.token_hex(32)
        again = owner.post(f"/api/members/{uid}/invite", json={"expected_version": 1, "token": reissued})
        self.assertEqual(again.status_code, 200, again.text)
        revoked = owner.post(f"/api/members/{uid}/revoke-invitation", json={"expected_version": 1})
        self.assertEqual(revoked.status_code, 200, revoked.text)
        refused = self.client().post("/api/invitations/accept",
                                     json={"token": reissued, "password": "invitation-password"})
        self.assertEqual(refused.status_code, 410)
        self.query("""CREATE FUNCTION fail_account_audit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.action='invitation_created' THEN RAISE EXCEPTION 'synthetic audit failure'; END IF;
            RETURN NEW; END $$;
            CREATE TRIGGER fail_account_audit BEFORE INSERT ON audit_events
            FOR EACH ROW EXECUTE FUNCTION fail_account_audit();""")
        with self.assertLogs("jdvisual.web", "WARNING") as log:
            failed = owner.post("/api/members", json={
                "username": "rollback", "display_name": "not persisted", "token": secrets.token_hex(32),
            })
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn("synthetic audit failure", failed.text + str(log.output))
        self.assertEqual(self.query("SELECT count(*) FROM users WHERE username_key='rollback'"), [(0,)])
        self.assertEqual(self.query("SELECT count(*) FROM audit_events WHERE action='invitation_created' AND result='succeeded'"), [(1,)])

    def test_revoke_other_session_change_password_and_logout(self):
        owner = self.owner()
        other = self.client()
        self.login(other, "alice")
        entries = owner.get("/api/auth/sessions")
        self.assertEqual(entries.status_code, 200, entries.text)
        sessions = entries.json()["sessions"]
        self.assertEqual(len(sessions), 2)
        other_id = next(row["id"] for row in sessions if not row["current"])
        response = owner.post(f"/api/auth/sessions/{other_id}/revoke", json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(other.get("/api/auth/session").status_code, 401)
        other = self.client()
        self.login(other, "alice")
        changed = owner.post("/api/auth/change-password",
                             json={"current_password": PASSWORD, "password": "updated-owner-password"})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(owner.get("/api/auth/session").status_code, 401)
        self.assertEqual(other.get("/api/auth/session").status_code, 401)
        fresh = self.client()
        self.login(fresh, "alice", "updated-owner-password")
        self.assertEqual(fresh.post("/api/auth/logout", json={}).status_code, 200)
        self.assertEqual(fresh.get("/api/auth/session").status_code, 401)

    def test_invalid_reset_expiry_revoke_and_reissue(self):
        owner = self.owner()
        uid, token = self.invite(owner, "bob")
        self.activate(token)
        code = secrets.token_hex(32)
        issued = owner.post(f"/api/members/{uid}/reset-password", json={"expected_version": 2, "token": code})
        self.assertEqual(issued.status_code, 200, issued.text)
        self.query("UPDATE password_reset_tokens SET expires_at=now()-interval '1 second' WHERE user_id=%s", uid)
        expired = self.client().post("/api/auth/reset-password", json={"token": code, "password": "updated-password"})
        self.assertEqual(expired.status_code, 410)
        code = secrets.token_hex(32)
        issued = owner.post(f"/api/members/{uid}/reset-password", json={"expected_version": 2, "token": code})
        self.assertEqual(issued.status_code, 200, issued.text)
        revoked = owner.post(f"/api/members/{uid}/revoke-reset", json={"expected_version": 2})
        self.assertEqual(revoked.status_code, 200, revoked.text)
        refused = self.client().post("/api/auth/reset-password", json={"token": code, "password": "updated-password"})
        self.assertEqual(refused.status_code, 410)

    def test_pending_transfer_protects_target_and_moves_open_owner_assignments(self):
        owner = self.owner()
        uid, code = self.invite(owner, "operator")
        member = self.activate(code)
        self.login(member, "operator", "member-password")
        self.query("""INSERT INTO account_assignments(store_id,user_id,kind,target_id)
            SELECT store_id,id,'approval',gen_random_uuid() FROM users WHERE role='owner'""")
        payload = {"target_id": uid, "expected_version": 2}
        transfer = owner.post("/api/owner-transfers", json=payload).json()["transfer"]
        self.assertEqual(owner.get("/api/members").json()["pending_transfer"], transfer)
        self.assertEqual(member.get("/api/auth/session").json()["pending_transfer"], transfer)
        self.assertEqual(owner.post("/api/owner-transfers", json=payload).status_code, 409)
        self.assertEqual(owner.post(f"/api/members/{uid}/disable", json={"expected_version": 2}).status_code, 409)
        path = "/api/owner-transfers/" + transfer["id"]
        self.assertEqual(owner.post(path + "/accept", json={}).status_code, 403)
        self.assertEqual(member.post(path + "/cancel", json={}).status_code, 403)
        self.assertEqual(owner.post(path + "/cancel", json={}).status_code, 200)
        self.assertEqual(member.post(path + "/accept", json={}).status_code, 409)
        transfer = owner.post("/api/owner-transfers", json=payload).json()["transfer"]
        path = "/api/owner-transfers/" + transfer["id"] + "/accept"
        self.assertEqual(member.post(path, json={}).status_code, 200)
        self.assertEqual(self.query("SELECT user_id FROM account_assignments WHERE completed_at IS NULL"), [(uid,)])
        self.assertEqual(member.get("/api/auth/session").status_code, 401)
        self.assertEqual(owner.get("/api/auth/session").status_code, 401)
        self.assertEqual(self.login(self.client(), "operator", "member-password").json()["user"]["role"], "owner")

    def test_member_status_and_token_scope_are_guarded(self):
        owner = self.owner()
        uid, code = self.invite(owner, "operator")
        base = f"/api/members/{uid}/"
        self.assertEqual(owner.post(base + "enable", json={"expected_version": 1}).status_code, 409)
        self.assertEqual(owner.post(base + "invite", json={"expected_version": 1, "token": code}).status_code, 409)
        self.assertEqual(owner.post(base + "revoke-invitation", json={"expected_version": 2}).status_code, 409)
        self.activate(code)
        self.assertEqual(owner.post(base + "invite", json={
            "expected_version": 2, "token": secrets.token_hex(32)}).status_code, 409)
        reset = secrets.token_hex(32)
        self.assertEqual(owner.post(base + "reset-password", json={"expected_version": 2, "token": reset}).status_code, 200)
        self.assertEqual(owner.post(base + "disable", json={"expected_version": 2}).status_code, 200)
        self.assertEqual(owner.post(base + "enable", json={"expected_version": 3}).status_code, 200)
        self.assertEqual(self.client().post("/api/auth/reset-password",
                         json={"token": reset, "password": "member-password"}).status_code, 410)

    def test_host_owner_recovery_records_reason_and_revokes_access(self):
        import subprocess
        import sys

        owner = self.owner()
        result = subprocess.run([sys.executable, "-B", "-m", "ops.recover_owner", "--password-stdin",
                                 "--operator", "qa-admin", "--reason", "forgotten_password"],
                                input="recovered-password\nrecovered-password\n", text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("recovered-password", result.stdout + result.stderr)
        self.assertEqual(owner.get("/api/auth/session").status_code, 401)
        self.login(self.client(), "alice", "recovered-password")
        self.assertEqual(self.query("""SELECT r.operator_name,r.reason,e.action FROM owner_recoveries r
                          JOIN audit_events e ON e.request_id=r.request_id"""),
                         [("qa-admin", "forgotten_password", "owner_recovered")])

    def test_cannot_assign_new_work_to_disabled_account(self):
        import psycopg2

        owner = self.owner()
        uid, code = self.invite(owner, "operator")
        self.activate(code)
        self.assertEqual(owner.post(f"/api/members/{uid}/disable", json={"expected_version": 2}).status_code, 200)
        with self.assertRaises(psycopg2.errors.CheckViolation):
            self.query("""INSERT INTO account_assignments(store_id,user_id,kind,target_id)
                SELECT store_id,id,'todo',gen_random_uuid() FROM users WHERE id=%s""", uid)

    def test_export_requires_recent_password_and_audits_denials(self):
        owner = self.owner()
        actor = owner.get("/api/auth/session").json()["user"]["id"]
        self.query("UPDATE sessions SET verified_at=now()-interval '16 minutes'")
        path = "/api/internal/event-exports"
        self.assertEqual(owner.post(path, json={}, headers={"X-JD-Session": "invalid"}).status_code, 403)
        self.assertEqual(owner.post(path, json={}).json()["code"], "reauthentication_required")
        self.reauth(owner)
        self.assertEqual(owner.post(path, json={}).status_code, 200)
        self.assertEqual(self.query("""SELECT actor_id,result,error_code FROM audit_events
            WHERE action='export_download_issued' ORDER BY id"""),
            [(actor, "denied", "csrf_invalid"), (actor, "denied", "reauthentication_required"),
             (actor, "succeeded", None)])

    def test_only_one_concurrent_redemption_succeeds_and_sessions_expire(self):
        owner = self.owner()
        _, code = self.invite(owner, "race")
        clients = [self.client(), self.client()]
        payload = {"token": code, "password": PASSWORD}
        with ThreadPoolExecutor(2) as workers:
            responses = list(workers.map(lambda c: c.post("/api/invitations/accept", json=payload), clients))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 410])
        self.login(clients[0], "race")
        self.query("UPDATE sessions SET last_seen_at=now()-interval '13 hours'")
        self.assertEqual(clients[0].get("/api/auth/session").status_code, 401)
        self.login(clients[1], "race")
        self.query("UPDATE sessions SET expires_at=now()-interval '1 second'")
        self.assertEqual(clients[1].get("/api/auth/session").status_code, 401)

    def test_identity_refresh_preserves_idle_deadline_and_absolute_expiry(self):
        owner = self.owner()
        session_id = owner.get("/api/auth/sessions").json()["sessions"][0]["id"]
        self.query("""UPDATE sessions SET last_seen_at=clock_timestamp()-interval '11 hours 59 minutes 30 seconds'
            WHERE id=%s""", session_id)
        self.assertEqual(owner.get("/api/auth/session").status_code, 200)
        self.assertEqual(owner.get("/api/setup").status_code, 200)
        self.query("UPDATE sessions SET last_seen_at=last_seen_at-interval '30 seconds' WHERE id=%s", session_id)
        self.assertEqual(owner.get("/api/auth/session").status_code, 401)
        self.assertEqual(owner.get("/api/auth/sessions").status_code, 401)

        active = self.client()
        self.login(active, "alice")
        current = active.get("/api/auth/sessions").json()["sessions"][0]
        session_id = current["id"]
        self.assertEqual(datetime.fromisoformat(current["expires_at"]) - datetime.fromisoformat(current["created_at"]),
                         timedelta(days=7))
        self.query("""UPDATE sessions SET last_seen_at=clock_timestamp()-interval '11 hours 59 minutes 30 seconds'
            WHERE id=%s""", session_id)
        renewed = active.get("/api/auth/sessions").json()["sessions"][0]
        self.assertEqual(renewed["expires_at"], current["expires_at"])
        self.query("UPDATE sessions SET last_seen_at=last_seen_at-interval '30 seconds' WHERE id=%s", session_id)
        self.assertEqual(active.get("/api/auth/session").status_code, 200)
        self.query("UPDATE sessions SET expires_at=clock_timestamp() WHERE id=%s", session_id)
        self.assertEqual(active.get("/api/auth/session").status_code, 401)
        self.assertEqual(active.get("/api/auth/sessions").status_code, 401)

    def test_workbench_poll_preserves_idle_deadline_and_only_applies_to_list_gets(self):
        owner = self.owner()
        project = owner.post("/api/projects", json={"name": "轮询测试项目"}).json()["project"]["id"]
        session_id = owner.get("/api/auth/sessions").json()["sessions"][0]["id"]
        poll = {"X-JD-Workbench-Poll": "1"}
        lists = ("/api/jobs", f"/api/projects/{project}/authorizations")

        def age():
            return self.query("""
                UPDATE sessions SET last_seen_at=clock_timestamp()-interval '11 hours 59 minutes 30 seconds'
                WHERE id=%s RETURNING last_seen_at, expires_at
            """, session_id)[0]

        def times():
            return self.query("SELECT last_seen_at, expires_at FROM sessions WHERE id=%s", session_id)[0]

        original = age()
        for path in lists:
            self.assertEqual(owner.get(path, headers=poll).status_code, 200)
            self.assertEqual(times(), original)

        for path in (*lists, "/api/projects", f"/api/projects/{project}/timeline"):
            original = age()
            headers = {} if path in lists else poll
            self.assertEqual(owner.get(path, headers=headers).status_code, 200)
            last_seen, expires = times()
            self.assertGreater(last_seen, original[0])
            self.assertEqual(expires, original[1])

        # Exercise a write to the same path that accepts passive GETs.
        self.assertEqual(owner.post(lists[0], headers={**poll, "X-JD-Session": "bad"}).status_code, 403)
        original = age()
        self.assertEqual(owner.post(lists[0], headers=poll, json={}).status_code, 422)
        self.assertGreater(times()[0], original[0])
        self.assertEqual(times()[1], original[1])

        age()
        self.assertEqual(owner.get(lists[0], headers=poll).status_code, 200)
        self.query("UPDATE sessions SET last_seen_at=last_seen_at-interval '30 seconds' WHERE id=%s", session_id)
        for path in lists:
            self.assertEqual(owner.get(path, headers=poll).status_code, 401)

    def test_guest_bootstrap_in_second_tab_preserves_cookie_binding(self):
        tab_a = self.client()
        self.assertEqual(tab_a.post("/api/setup", json=self.setup).status_code, 200)
        guest_cookie = tab_a.cookies["jd_session"]
        cookie_proof = tab_a.headers["X-JD-Session"]
        tab_b_bootstrap = tab_a.get("/api/setup")
        self.assertEqual(tab_b_bootstrap.json()["csrf_token"], cookie_proof)
        self.assertEqual(tab_a.cookies["jd_session"], guest_cookie)
        self.assertNotIn("set-cookie", tab_b_bootstrap.headers)
        self.login(tab_a, "alice")
        self.assertNotEqual(tab_a.cookies["jd_session"], guest_cookie)
        rejected = tab_a.post("/api/auth/login", headers={"X-JD-Session": cookie_proof},
                              json={"username": "alice", "password": PASSWORD})
        self.assertEqual((rejected.status_code, rejected.json()["code"]), (403, "csrf_invalid"))

    def test_rate_limit_cannot_be_bypassed_by_reauth_or_password_change(self):
        owner = self.owner()
        for _ in range(5):
            result = owner.post("/api/auth/reauthenticate", json={"password": "incorrect"})
            self.assertEqual(result.status_code, 401)
        result = owner.post("/api/auth/change-password", json={
            "current_password": PASSWORD, "password": "replacement-password"})
        self.assertEqual(result.status_code, 429)
        self.query("UPDATE login_attempts SET window_at=now()-interval '16 minutes'")
        self.reauth(owner)

    def test_host_recovery_invalidates_preexisting_login_limit(self):
        import subprocess
        import sys

        owner = self.owner()
        for _ in range(5):
            self.assertEqual(owner.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code,
                             401)
        result = subprocess.run([sys.executable, "-B", "-m", "ops.recover_owner", "--password-stdin",
                                 "--operator", "qa-admin", "--reason", "forgotten_password"],
                                input="recovered-password\nrecovered-password\n", text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0)
        self.login(self.client(), "alice", "recovered-password")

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
