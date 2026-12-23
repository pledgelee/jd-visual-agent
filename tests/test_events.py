"""Run the database cases through scripts/testing/local_services.py.

The fixture supplies JD_QA_ROOT and loopback PostgreSQL settings. Each test
creates and drops its own schema.
"""

from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import unittest
from uuid import uuid4

import psycopg2
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg2 import sql

from backend.event_routes import create_events_router
from backend.events import (
    AuditAction, ErrorCode, EventAccess, EventContext, EventFilters, JobPhase, JobStatus, ObjectType,
    SystemComponent, append_audit_event, append_job_event, append_legacy_generation_event, append_system_error,
    list_audit_events, list_job_events, new_request_id,
)


MIGRATION = Path(__file__).resolve().parents[1] / "migrations/0003_events.sql"


class EventApiTests(unittest.TestCase):
    def test_missing_account_dependency_denies_shared_workbench_token(self):
        def unexpected_database():
            self.fail("anonymous event request reached the database")

        app = FastAPI()
        app.include_router(create_events_router(unexpected_database))
        claimed_request_id = str(uuid4())
        response = TestClient(app).get("/api/audit-events", headers={
            "X-JD-Session": "shared-workbench-token", "X-Request-ID": claimed_request_id,
        })
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "login_required")
        self.assertEqual(response.json()["request_id"], response.headers["X-Request-ID"])
        self.assertNotEqual(response.json()["request_id"], claimed_request_id)

    def test_api_errors_omit_invalid_input_and_database_diagnostics(self):
        def disconnected_database():
            raise psycopg2.OperationalError("postgresql://test:fake-password@host/db")

        owner = EventAccess(user_id=uuid4(), store_id=uuid4(), role="owner")
        app = FastAPI()
        app.include_router(create_events_router(disconnected_database, current_access=lambda: owner))
        client = TestClient(app)

        invalid = client.get("/api/system/errors", params={"request_id": "fake-secret"})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["code"], "invalid_event_request")
        self.assertNotIn("fake-secret", invalid.text)
        unavailable = client.get("/api/system/errors")
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(unavailable.json()["code"], "event_store_unavailable")
        self.assertEqual(unavailable.json()["request_id"], unavailable.headers["X-Request-ID"])
        self.assertNotIn("fake-password", unavailable.text)

    def test_unreadable_json_returns_request_id_and_safe_headers(self):
        def unexpected_database():
            self.fail("unreadable export JSON reached the database")

        app = FastAPI()
        owner = EventAccess(user_id=uuid4(), store_id=uuid4(), role="owner", reauthenticated=True)
        app.include_router(create_events_router(
            unexpected_database, current_access=lambda: owner, verify_export_csrf=lambda: True,
        ))
        response = TestClient(app).post(
            "/api/internal/event-exports", content=b'{"kind":"\xff"}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json().get("code"), "invalid_event_request")
        self.assertEqual(response.json()["request_id"], response.headers["X-Request-ID"])
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")


@unittest.skipUnless(os.environ.get("JD_QA_ROOT"), "requires the isolated local_services.py fixture")
class EventDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.store_id = uuid4()
        self.user_id = uuid4()
        self.project_id = uuid4()
        self.owner = EventAccess(user_id=self.user_id, store_id=self.store_id, role="owner")
        self.schema = "events_" + uuid4().hex
        with self.database(scoped=False) as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self.drop_schema)
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute(MIGRATION.read_text(encoding="utf-8"))

    @contextmanager
    def database(self, scoped=True):
        if not os.environ.get("JD_QA_ROOT") or os.environ.get("PGHOST") != "127.0.0.1":
            raise RuntimeError("event database tests require the isolated loopback PostgreSQL fixture")
        if not all(os.environ.get(name) for name in ("PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE")):
            raise RuntimeError("isolated PostgreSQL connection settings are incomplete")
        options = f"-c search_path={self.schema}" if scoped else ""
        with closing(psycopg2.connect(
            host="127.0.0.1", hostaddr="127.0.0.1", port=int(os.environ["PGPORT"]),
            user=os.environ["PGUSER"], password=os.environ["PGPASSWORD"], dbname=os.environ["PGDATABASE"],
            connect_timeout=3, sslmode="disable", gssencmode="disable", options=options,
        )) as connection, connection:
            yield connection

    def drop_schema(self):
        with self.database(scoped=False) as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

    def test_audit_commits_and_rolls_back_with_business_change(self):
        committed = EventContext(new_request_id(), store_id=self.store_id, actor_id=self.user_id)
        aborted = EventContext(new_request_id(), store_id=self.store_id, actor_id=self.user_id)
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("CREATE TABLE business (version integer NOT NULL)")
            cursor.execute("INSERT INTO business VALUES (1)")
            event_id = append_audit_event(
                connection, committed, AuditAction.PROJECT_UPDATED, object_type=ObjectType.PROJECT,
                object_id=self.project_id,
                object_version=1,
            )
        with self.assertRaisesRegex(RuntimeError, "^abort business change$"):
            with self.database() as connection, connection.cursor() as cursor:
                cursor.execute("UPDATE business SET version = 2")
                append_audit_event(
                    connection, aborted, AuditAction.PROJECT_UPDATED, object_type=ObjectType.PROJECT,
                    object_id=self.project_id,
                    object_version=2,
                )
                raise RuntimeError("abort business change")

        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT version FROM business")
            self.assertEqual(cursor.fetchone(), (1,))
            events = list_audit_events(connection, self.owner)["items"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["id"], event_id)
        self.assertEqual(events[0]["request_id"], str(committed.request_id))
        self.assertEqual(events[0]["object_version"], 1)

    def test_only_allowlisted_usage_and_diagnostic_codes_are_persisted(self):
        context = EventContext(new_request_id(), store_id=self.store_id, project_id=self.project_id)
        with self.database() as connection, connection.cursor() as cursor:
            append_job_event(
                connection, context, uuid4(), JobPhase.RESPONDED, JobStatus.UNCERTAIN,
                error_code=ErrorCode.PROVIDER_TIMEOUT, usage={
                    "input_tokens": 8, "output_tokens": "Bearer fake-token",
                    "image_count": True, "password": "fake-password",
                    "prompt": "private prompt", "response": {"media": "fake-base64"},
                },
            )
            append_system_error(connection, context, SystemComponent.PROVIDER, ErrorCode.PROVIDER_TIMEOUT)
            cursor.execute("SELECT kind, to_jsonb(events) FROM events ORDER BY id")
            stored = dict(cursor.fetchall())
        self.assertIn("job", stored)
        self.assertEqual(stored["job"]["usage"], {"input_tokens": 8})
        self.assertEqual(stored["system_error"]["error_code"], "provider_timeout")
        for secret in ("fake-token", "fake-password", "private prompt", "fake-base64"):
            self.assertNotIn(secret, json.dumps(stored))

    def test_autocommit_connections_cannot_append_events(self):
        context = EventContext(new_request_id(), store_id=self.store_id)
        with self.database() as connection:
            connection.autocommit = True
            with self.assertRaisesRegex(ValueError, "require a transaction"):
                append_audit_event(connection, context, AuditAction.LOGIN, object_type=ObjectType.USER)
        with self.database() as connection:
            self.assertEqual(list_audit_events(connection, self.owner)["items"], [])

    def test_formal_event_writers_require_a_store_id(self):
        context = EventContext(new_request_id())
        with self.database() as connection:
            with self.assertRaisesRegex(ValueError, "store_id"):
                append_audit_event(connection, context, AuditAction.LOGIN, object_type=ObjectType.USER)
            with self.assertRaisesRegex(ValueError, "store_id"):
                append_job_event(connection, context, uuid4(), JobPhase.CREATED, JobStatus.QUEUED)

    def test_database_rejects_unscoped_formal_events(self):
        for kind, object_type in (("job", "job"), ("audit", "project")):
            with self.subTest(kind=kind):
                with self.assertRaises(psycopg2.errors.CheckViolation):
                    with self.database() as connection, connection.cursor() as cursor:
                        cursor.execute("""
                            INSERT INTO events (kind, request_id, object_type, object_id, action, result)
                            VALUES (%s, %s, %s, %s, 'created', 'queued')
                        """, (kind, str(uuid4()), object_type, str(uuid4())))

    def test_database_rejects_store_or_business_fields_on_legacy_records(self):
        for field, value in (
            ("store_id", str(self.store_id)),
            ("project_id", str(self.project_id)),
            ("actor_id", str(self.user_id)),
            ("object_version", 1),
            ("attempt_no", 1),
            ("charge_record_id", str(uuid4())),
            ("usage", '{"image_count":1}'),
        ):
            with self.subTest(field=field):
                with self.assertRaises(psycopg2.errors.CheckViolation):
                    with self.database() as connection, connection.cursor() as cursor:
                        cursor.execute(sql.SQL("""
                            INSERT INTO events (kind, request_id, object_type, object_id, action, result, {})
                            VALUES ('legacy_generation', %s, 'job', %s, 'created', 'queued', %s)
                        """).format(sql.Identifier(field)), (str(uuid4()), str(uuid4()), value))

    def test_legacy_generation_and_unscoped_diagnostics_stay_internal(self):
        request_id, job_id = new_request_id(), uuid4()
        context = EventContext(request_id, store_id=self.store_id, project_id=self.project_id)
        with self.database() as connection, connection.cursor() as cursor:
            legacy = append_legacy_generation_event(
                connection, request_id, job_id, JobPhase.RESPONDED, JobStatus.UNCERTAIN,
                error_code=ErrorCode.PROVIDER_TIMEOUT,
            )
            append_system_error(connection, EventContext(request_id), SystemComponent.DATABASE,
                                ErrorCode.DATABASE_UNAVAILABLE)
            formal = append_job_event(connection, context, job_id, JobPhase.CREATED, JobStatus.QUEUED)
            cursor.execute("""
                SELECT kind, request_id, object_id, store_id, project_id, action, result, error_code
                FROM events WHERE id = %s
            """, (legacy,))
            self.assertEqual(cursor.fetchone(), (
                "legacy_generation", str(request_id), str(job_id), None, None,
                "responded", "uncertain", "provider_timeout",
            ))

        app = FastAPI()
        owner = replace(self.owner, reauthenticated=True)
        app.include_router(create_events_router(
            self.database, current_access=lambda: owner, verify_export_csrf=lambda: True,
            resolve_job_project=lambda connection, store_id, target_job: self.project_id,
        ))
        client = TestClient(app)
        query = {"request_id": str(request_id)}
        job_events = client.get(f"/api/jobs/{job_id}/events", params=query)
        self.assertEqual([row["id"] for row in job_events.json()["items"]], [formal])
        errors = client.get("/api/system/errors", params=query)
        self.assertEqual(errors.json()["items"], [])
        exported = client.post("/api/internal/event-exports", json={**query, "kind": "job"})
        self.assertEqual([row["id"] for row in exported.json()["items"]], [formal])
        system_export = client.post("/api/internal/event-exports", json={**query, "kind": "system_error"})
        self.assertEqual(system_export.json()["items"], [])
        self.assertEqual(client.post("/api/internal/event-exports", json={
            **query, "kind": "legacy_generation",
        }).status_code, 422)

    def test_existing_events_cannot_be_changed_or_removed(self):
        context = EventContext(new_request_id(), store_id=self.store_id, actor_id=self.user_id)
        with self.database() as connection:
            append_audit_event(connection, context, AuditAction.LOGIN, object_type=ObjectType.USER)

        for statement in (
            "UPDATE events SET action = 'logout'",
            "DELETE FROM audit_events",
            "TRUNCATE audit_events",
            "TRUNCATE events",
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(psycopg2.errors.ObjectNotInPrerequisiteState):
                    with self.database() as connection, connection.cursor() as cursor:
                        cursor.execute(statement)

        with self.database() as connection:
            events = list_audit_events(connection, self.owner)["items"]
        self.assertEqual([event["action"] for event in events], ["login"])

    def test_request_number_correlates_original_job_and_charge_across_pages(self):
        context = EventContext(new_request_id(), store_id=self.store_id, project_id=self.project_id)
        job_id, charge_id = uuid4(), uuid4()
        with self.database() as connection:
            append_job_event(connection, context, job_id, JobPhase.PREPARED, JobStatus.RUNNING, attempt_no=1)
            append_job_event(
                connection, context, job_id, JobPhase.RESPONDED, JobStatus.UNCERTAIN, attempt_no=1,
                charge_record_id=charge_id, error_code=ErrorCode.PROVIDER_TIMEOUT,
            )
            append_audit_event(
                connection, context, AuditAction.CHARGE_RECORDED, object_type=ObjectType.CHARGE_RECORD,
                object_id=charge_id,
            )
            unrelated = EventContext(new_request_id(), store_id=self.store_id, project_id=self.project_id)
            append_job_event(connection, unrelated, job_id, JobPhase.STATUS_CHANGED, JobStatus.UNCERTAIN)

        with self.database() as connection:
            page = list_job_events(
                connection, self.owner, job_id, self.project_id,
                EventFilters(request_id=context.request_id, limit=1),
            )
            self.assertEqual([event["action"] for event in page["items"]], ["responded"])
            self.assertEqual(page["items"][0]["charge_record_id"], str(charge_id))
            second = list_job_events(
                connection, self.owner, job_id, self.project_id,
                EventFilters(request_id=context.request_id, limit=1, before_id=page["next_before_id"]),
            )
            self.assertEqual([event["action"] for event in second["items"]], ["prepared"])
            self.assertIsNone(second["next_before_id"])
            timed_out = list_job_events(
                connection, self.owner, job_id, self.project_id,
                EventFilters(error_code=ErrorCode.PROVIDER_TIMEOUT, from_time=datetime(2000, 1, 1, tzinfo=timezone.utc)),
            )
            self.assertEqual([event["id"] for event in timed_out["items"]], [page["items"][0]["id"]])
            charges = list_audit_events(
                connection, self.owner, EventFilters(request_id=context.request_id, object_id=charge_id),
            )
            self.assertEqual([event["object_id"] for event in charges["items"]], [str(charge_id)])

    def test_audit_query_combines_project_object_and_half_open_time_filters(self):
        object_id = str(uuid4())
        from_time = "2026-01-02T00:00:00Z"
        until_time = "2026-01-04T00:00:00Z"
        inside = "2026-01-03T00:00:00Z"
        rows = [
            (str(self.project_id), "asset_version", object_id, from_time),
            (str(self.project_id), "asset_version", object_id, inside),
            (str(uuid4()), "asset_version", object_id, inside),
            (str(self.project_id), "project", object_id, inside),
            (str(self.project_id), "asset_version", str(uuid4()), inside),
            (str(self.project_id), "asset_version", object_id, "2026-01-01T23:59:59Z"),
            (str(self.project_id), "asset_version", object_id, until_time),
        ]
        event_ids = []
        with self.database() as connection, connection.cursor() as cursor:
            for record in rows:
                cursor.execute("""
                    INSERT INTO audit_events (kind, store_id, request_id, action, result,
                                              project_id, object_type, object_id, occurred_at)
                    VALUES ('audit', %s, %s, 'asset_saved', 'succeeded', %s, %s, %s, %s)
                    RETURNING id
                """, (str(self.store_id), str(new_request_id()), *record))
                event_ids.append(cursor.fetchone()[0])

        app = FastAPI()
        app.include_router(create_events_router(self.database, current_access=lambda: self.owner))
        response = TestClient(app).get("/api/audit-events", params={
            "project_id": str(self.project_id), "object_type": "asset_version", "object_id": object_id,
            "from_time": from_time, "until_time": until_time,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.json()["items"]], [event_ids[1], event_ids[0]])

    def test_job_query_requires_a_specific_job(self):
        context = EventContext(new_request_id(), store_id=self.store_id, project_id=self.project_id)
        with self.database() as connection:
            append_job_event(connection, context, uuid4(), JobPhase.CREATED, JobStatus.QUEUED)
        with self.database() as connection, self.assertRaises(PermissionError):
            list_job_events(connection, self.owner, None, self.project_id)

    def test_operator_sees_only_current_project_events_and_business_timeline(self):
        project_b, other_store, job_id, charge_id = uuid4(), uuid4(), uuid4(), uuid4()
        context = EventContext(new_request_id(), store_id=self.store_id, project_id=self.project_id)
        with self.database() as connection:
            append_audit_event(
                connection, context, AuditAction.PROJECT_UPDATED, object_type=ObjectType.PROJECT,
                object_id=self.project_id,
            )
            append_audit_event(
                connection, context, AuditAction.LOGIN, object_type=ObjectType.USER, object_id=self.user_id,
            )
            append_audit_event(
                connection, replace(context, store_id=other_store), AuditAction.PROJECT_UPDATED,
                object_type=ObjectType.PROJECT, object_id=self.project_id,
            )
            append_job_event(
                connection, context, job_id, JobPhase.RESPONDED, JobStatus.WAITING, charge_record_id=charge_id,
            )
            append_system_error(connection, context, SystemComponent.PROVIDER, ErrorCode.PROVIDER_TIMEOUT)

        access = replace(self.owner, role="operator", project_ids=frozenset({self.project_id}))
        job_project = self.project_id

        def resolve_job_project(connection, store_id, target_job):
            return job_project if (store_id, target_job) == (self.store_id, job_id) else None

        app = FastAPI()
        app.include_router(create_events_router(
            self.database, current_access=lambda: access, resolve_job_project=resolve_job_project,
        ))
        client = TestClient(app)
        timeline = f"/api/projects/{self.project_id}/timeline"
        job_events = f"/api/jobs/{job_id}/events"
        response = client.get(timeline)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([event["action"] for event in response.json()["items"]], ["project_updated"])
        self.assertEqual(client.get(f"/api/projects/{project_b}/timeline").status_code, 403)
        response = client.get(job_events)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([event["action"] for event in response.json()["items"]], ["responded"])
        self.assertNotIn("charge_record_id", response.json()["items"][0])
        self.assertEqual(client.get("/api/audit-events").status_code, 403)
        self.assertEqual(client.get("/api/system/errors").status_code, 403)

        job_project = project_b
        self.assertEqual(client.get(job_events).status_code, 403)
        access = replace(access, project_ids=frozenset())
        self.assertEqual(client.get(timeline).status_code, 403)
        access = self.owner
        self.assertEqual([event["action"] for event in client.get("/api/audit-events").json()["items"]],
                         ["login", "project_updated"])
        self.assertEqual([event["error_code"] for event in client.get("/api/system/errors").json()["items"]],
                         ["provider_timeout"])

    def test_internal_export_requires_recent_owner_and_bound_csrf_and_records_delivery(self):
        context = EventContext(new_request_id(), store_id=self.store_id, actor_id=self.user_id)
        with self.database() as connection:
            append_audit_event(connection, context, AuditAction.LOGIN, object_type=ObjectType.USER)
            append_audit_event(
                connection, replace(context, request_id=new_request_id()), AuditAction.LOGOUT,
                object_type=ObjectType.USER,
            )
        access = replace(self.owner, role="operator", reauthenticated=True)
        csrf_valid = True
        app = FastAPI()
        app.include_router(create_events_router(
            self.database, current_access=lambda: access, verify_export_csrf=lambda: csrf_valid,
        ))
        client = TestClient(app)
        path = "/api/internal/event-exports"
        filters = {"kind": "audit", "request_id": str(context.request_id)}

        self.assertEqual(client.post(path, json=filters).status_code, 403)
        access = self.owner
        denied = client.post(path, json=filters)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["code"], "reauthentication_required")
        access = replace(self.owner, reauthenticated=True)
        csrf_valid = False
        self.assertEqual(client.post(path, json=filters).status_code, 403)
        csrf_valid = True

        exported = client.post(path, json=filters)
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.headers["Cache-Control"], "private, no-store")
        self.assertIn("attachment", exported.headers["Content-Disposition"])
        self.assertEqual([event["action"] for event in exported.json()["items"]], ["login"])
        self.assertEqual(exported.json()["request_id"], exported.headers["X-Request-ID"])
        audit = client.get("/api/audit-events").json()["items"]
        downloads = [event for event in audit if event["action"] == "export_download_issued"]
        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]["object_id"], exported.json()["export_id"])
        self.assertEqual(downloads[0]["actor_id"], str(self.user_id))
        self.assertEqual(downloads[0]["request_id"], exported.json()["request_id"])

    def test_internal_export_is_withheld_when_its_audit_cannot_commit(self):
        @contextmanager
        def failed_commit():
            with self.database() as connection:
                yield connection
                raise psycopg2.OperationalError("simulated commit failure")

        owner = replace(self.owner, reauthenticated=True)
        app = FastAPI()
        app.include_router(create_events_router(
            failed_commit, current_access=lambda: owner, verify_export_csrf=lambda: True,
        ))
        response = TestClient(app).post("/api/internal/event-exports", json={})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Content-Disposition", response.headers)
        with self.database() as connection:
            self.assertEqual(list_audit_events(connection, owner)["items"], [])
