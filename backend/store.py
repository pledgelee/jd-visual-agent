from contextlib import contextmanager
from hashlib import sha256
import logging
import os
import uuid

import botocore.session
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
import psycopg2
from psycopg2.extras import Json, RealDictCursor

from backend.events import (
    AuditAction, AuditOutcome, ErrorCode, EventContext, JobPhase, JobStatus, ObjectType, SystemComponent,
    append_audit_event, append_job_event, append_legacy_generation_event, append_system_error,
)

from backend.migrations import SchemaMismatch, check_schema
from backend.permissions import matches_execution_scope, reference_in_project
from backend.settings import generation_storage


logger = logging.getLogger("jdvisual.store")
EXPIRED_DENIAL_BATCH_SIZE = 4


class StorageUnavailable(RuntimeError):
    pass


class LeaseLost(RuntimeError):
    pass


class AuthorizationDenied(RuntimeError):
    def __init__(self, reason: str, *, error_code: ErrorCode = ErrorCode.AUTHORIZATION_INVALID):
        super().__init__(reason)
        self.error_code = error_code


class Store:
    @contextmanager
    def database(self, connect_timeout: int = 8):
        connection = psycopg2.connect(connect_timeout=connect_timeout)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def check_schema(self):
        with self.database() as connection, connection.cursor() as cursor:
            check_schema(cursor)

    def runtime_status(self, *, include_details: bool = True) -> dict:
        result = {"database": "unavailable", "schema": "unknown", "worker": "unknown"}
        if include_details:
            result.update(last_heartbeat_at=None, worker_heartbeats=None, queue=None, recent_job_error=None)
        try:
            with self.database(connect_timeout=2) as connection, connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '2s'")
                result["database"] = "ok"
                check_schema(cursor)
                result["schema"] = "ok"
                cursor.execute("""
                    SELECT max(seen_at), count(*) FILTER (WHERE seen_at > now()-interval '90 seconds'),
                        count(*) FILTER (WHERE seen_at <= now()-interval '90 seconds')
                    FROM generation_worker_heartbeats
                """)
                heartbeat, fresh, stale = cursor.fetchone()
                result["worker"] = "ok" if fresh else "stale"
                if not include_details:
                    return result
                cursor.execute("""
                    SELECT status, count(*) FROM generation_jobs
                    WHERE status IN ('queued', 'running', 'waiting', 'uncertain', 'save_failed') GROUP BY status
                """)
                counts = dict(cursor.fetchall())
                cursor.execute("""
                    SELECT id, status, updated_at FROM generation_jobs
                    WHERE status IN ('failed', 'uncertain', 'save_failed') ORDER BY updated_at DESC LIMIT 1
                """)
                recent = cursor.fetchone()
                result.update(
                    last_heartbeat_at=heartbeat.isoformat() if heartbeat else None,
                    worker_heartbeats={"fresh": fresh, "stale": stale},
                    queue={key: counts.get(key, 0) for key in ("queued", "running", "waiting", "uncertain", "save_failed")},
                    recent_job_error={"job_id": recent[0], "status": recent[1], "at": recent[2].isoformat()} if recent else None,
                )
        except SchemaMismatch:
            result["schema"] = "migration_required"
        except psycopg2.Error:
            result["database"] = "unavailable"
        return result

    def heartbeat(self, worker_id: str):
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO generation_worker_heartbeats(worker_id) VALUES (%s)
                ON CONFLICT (worker_id) DO UPDATE SET seen_at=now()
            """, (worker_id,))

    def clear_heartbeat(self, worker_id: str):
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("DELETE FROM generation_worker_heartbeats WHERE worker_id=%s", (worker_id,))

    def create_job(self, payload: dict, idempotency_key: str, fingerprint: str,
                   *, request_id: uuid.UUID | None = None) -> tuple[dict, bool]:
        job_id = str(uuid.uuid4())
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                INSERT INTO generation_jobs(id, project_id, project_id_uuid, authorization_id, requested_by,
                                            status, request, idempotency_key, fingerprint,
                                            output_storage, event_request_id)
                VALUES (%s, %s, %s, %s, %s, 'queued', %s, %s, %s, %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING RETURNING *
            """, (job_id, payload["project_id"], payload.get("project_id_uuid"), payload.get("authorization_id"),
                  payload.get("requested_by"), Json(payload), idempotency_key, fingerprint,
                  generation_storage(), str(request_id or uuid.uuid4())))
            created = cursor.fetchone()
            if created:
                self._append_generation_event(connection, created, JobPhase.CREATED)
                return dict(created), True
            cursor.execute("SELECT * FROM generation_jobs WHERE idempotency_key = %s", (idempotency_key,))
            existing = dict(cursor.fetchone())
            if existing["fingerprint"] != fingerprint:
                raise ValueError("相同请求编号对应了不同参数，请重新建立请求")
            return existing, False

    def jobs(self, limit: int = 60, *, project_ids=None, include_legacy: bool = False) -> list[dict]:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            if project_ids is None:
                cursor.execute("SELECT * FROM generation_jobs WHERE (%s OR project_id_uuid IS NOT NULL) ORDER BY created_at DESC LIMIT %s",
                               (include_legacy, limit))
            elif project_ids:
                cursor.execute("SELECT * FROM generation_jobs WHERE project_id_uuid = ANY(%s::uuid[]) ORDER BY created_at DESC LIMIT %s",
                               ([str(project_id) for project_id in project_ids], limit))
            else:
                return []
            return [dict(row) for row in cursor.fetchall()]

    def job(self, job_id: str) -> dict | None:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT * FROM generation_jobs WHERE id=%s", (job_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    @staticmethod
    def resolve_job_project(connection, store_id: uuid.UUID, job_id: uuid.UUID) -> uuid.UUID | None:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT project.id
                FROM generation_jobs AS job JOIN projects AS project ON project.id=job.project_id_uuid
                JOIN users AS requester ON requester.id=job.requested_by AND requester.store_id=project.store_id
                WHERE job.id=%s AND project.store_id=%s
            """, (str(job_id), str(store_id)))
            row = cursor.fetchone()
            return uuid.UUID(row[0]) if row else None

    def job_by_request(self, idempotency_key: str) -> dict | None:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT * FROM generation_jobs WHERE idempotency_key=%s", (idempotency_key,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def execution_authorization(self, authorization_id: str, *, project_id=None, request: dict | None = None):
        """Read a current authorization and validate its frozen request scope."""
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT * FROM execution_authorizations
                WHERE id=%s AND (%s::uuid IS NULL OR project_id=%s::uuid)
                  AND status='approved' AND approved_at <= clock_timestamp()
                  AND expires_at > clock_timestamp() AND revoked_at IS NULL
            """, (authorization_id, project_id, project_id))
            row = cursor.fetchone()
            if not row:
                return None, "authorization_invalid"
            if request is not None and not matches_execution_scope(row, project_id, request):
                return None, "authorization_scope_mismatch"
            if request is not None and (row["used_calls"] >= row["max_calls"]
                                        or row["used_images"] + request["count"] > row["max_images"]):
                return None, "authorization_exhausted"
            return dict(row), None

    def create_execution_authorization(self, *, store_id: str, project_id: str, approved_by: str,
                                       values: dict, request_id: uuid.UUID | None = None) -> dict:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                INSERT INTO execution_authorizations(
                    store_id, project_id, provider_id, model, modality, operation, size, quality,
                    scope, max_calls, max_images, expires_at, approved_by
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id, project_id, provider_id, model, modality, operation, size, quality,
                          max_calls, max_images, used_calls, used_images, status, expires_at
            """, (store_id, project_id, values["provider_id"], values["model"], values["modality"],
                  values["operation"], values["size"], values["quality"], Json(values.get("scope") or {}),
                  values["max_calls"], values["max_images"], values["expires_at"], approved_by))
            authorization = dict(cursor.fetchone())
            append_audit_event(
                connection, EventContext(request_id or uuid.uuid4(), store_id=uuid.UUID(store_id),
                                         project_id=uuid.UUID(project_id), actor_id=uuid.UUID(approved_by)),
                AuditAction.BUDGET_RESERVED, object_type=ObjectType.BUDGET_AUTHORIZATION,
                object_id=uuid.UUID(str(authorization["id"])),
            )
            return authorization

    def project_authorizations(self, *, store_id: str, project_id: str) -> list[dict] | None:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT a.id, p.id AS project_id, a.provider_id, a.model, a.modality, a.operation,
                       a.size, a.quality, a.max_calls, a.max_images, a.used_calls, a.used_images,
                       a.expires_at, a.status, a.scope
                FROM projects p
                LEFT JOIN execution_authorizations a ON a.store_id=p.store_id AND a.project_id=p.id
                WHERE p.store_id=%s AND p.id=%s
                ORDER BY a.approved_at DESC, a.id DESC
            """, (store_id, project_id))
            rows = cursor.fetchall()
            return [dict(row) for row in rows if row["id"] is not None] if rows else None

    def create_project(self, *, store_id: str, created_by: str, name: str,
                       request_id: uuid.UUID | None = None) -> dict:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                INSERT INTO projects(store_id, created_by, name)
                VALUES (%s,%s,%s) RETURNING id, store_id, name, status, created_by, version, created_at
            """, (store_id, created_by, name.strip()))
            project = dict(cursor.fetchone())
            cursor.execute("""
                INSERT INTO project_members(store_id, project_id, user_id)
                VALUES (%s,%s,%s)
            """, (store_id, project["id"], created_by))
            append_audit_event(
                connection, EventContext(request_id or uuid.uuid4(), store_id=uuid.UUID(store_id),
                                         project_id=uuid.UUID(str(project["id"])), actor_id=uuid.UUID(created_by)),
                AuditAction.PROJECT_UPDATED, object_type=ObjectType.PROJECT,
                object_id=uuid.UUID(str(project["id"])), object_version=project["version"],
            )
            return project

    def projects(self, *, store_id: str, project_ids=None) -> list[dict]:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            if project_ids is None:
                cursor.execute("""
                    SELECT id, store_id, name, status, created_by, version, created_at, archived_at
                    FROM projects WHERE store_id=%s AND status='active' ORDER BY created_at DESC
                """, (store_id,))
            elif project_ids:
                cursor.execute("""
                    SELECT id, store_id, name, status, created_by, version, created_at, archived_at
                    FROM projects WHERE store_id=%s AND id=ANY(%s::uuid[]) AND status='active' ORDER BY created_at DESC
                """, (store_id, [str(project_id) for project_id in project_ids]))
            else:
                return []
            return [dict(row) for row in cursor.fetchall()]

    def add_project_member(self, *, store_id: str, project_id: str, user_id: str,
                           actor_id: str | None = None, request_id: uuid.UUID | None = None) -> dict:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT id FROM users WHERE store_id=%s AND id=%s AND status='active' AND role='operator'
                FOR SHARE
            """, (store_id, user_id))
            if cursor.fetchone() is None:
                raise ValueError("member_not_found")
            cursor.execute("""
                INSERT INTO project_members(store_id, project_id, user_id) VALUES (%s,%s,%s)
                ON CONFLICT (store_id, project_id, user_id) DO NOTHING RETURNING *
            """, (store_id, project_id, user_id))
            row = cursor.fetchone()
            action = AuditAction.PROJECT_MEMBER_ADDED
            if row is None:
                cursor.execute("""
                    SELECT * FROM project_members WHERE store_id=%s AND project_id=%s AND user_id=%s FOR UPDATE
                """, (store_id, project_id, user_id))
                row = cursor.fetchone()
                if row["status"] == "active":
                    return dict(row)
                cursor.execute("""
                    UPDATE project_members SET status='active', removed_at=NULL WHERE id=%s RETURNING *
                """, (row["id"],))
                row = cursor.fetchone()
                action = AuditAction.PROJECT_MEMBER_RESTORED
            append_audit_event(
                connection, EventContext(request_id or uuid.uuid4(), store_id=uuid.UUID(store_id),
                                         project_id=uuid.UUID(project_id), actor_id=uuid.UUID(actor_id) if actor_id else None),
                action, object_type=ObjectType.USER, object_id=uuid.UUID(user_id),
            )
            return dict(row)

    def remove_project_member(self, *, store_id: str, project_id: str, user_id: str,
                              actor_id: str | None = None, request_id: uuid.UUID | None = None) -> bool:
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                UPDATE project_members SET status='removed', removed_at=clock_timestamp()
                WHERE store_id=%s AND project_id=%s AND user_id=%s AND status='active'
            """, (store_id, project_id, user_id))
            changed = cursor.rowcount == 1
            if changed:
                append_audit_event(
                    connection, EventContext(request_id or uuid.uuid4(), store_id=uuid.UUID(store_id),
                                             project_id=uuid.UUID(project_id), actor_id=uuid.UUID(actor_id) if actor_id else None),
                    AuditAction.PROJECT_MEMBER_REMOVED, object_type=ObjectType.USER, object_id=uuid.UUID(user_id),
                )
            return changed

    def revoke_execution_authorization(self, *, store_id: str, project_id: str, authorization_id: str,
                                       actor_id: str | None = None, request_id: uuid.UUID | None = None) -> bool:
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                UPDATE execution_authorizations SET status='revoked', revoked_at=clock_timestamp()
                WHERE store_id=%s AND project_id=%s AND id=%s AND status='approved'
            """, (store_id, project_id, authorization_id))
            changed = cursor.rowcount == 1
            if changed:
                cursor.execute("SELECT project_id FROM execution_authorizations WHERE store_id=%s AND id=%s",
                               (store_id, authorization_id))
                row = cursor.fetchone()
                if row:
                    append_audit_event(
                        connection, EventContext(request_id or uuid.uuid4(), store_id=uuid.UUID(store_id),
                                                 project_id=uuid.UUID(str(row[0])),
                                                 actor_id=uuid.UUID(actor_id) if actor_id else None),
                        AuditAction.AUTHORIZATION_REVOKED, object_type=ObjectType.BUDGET_AUTHORIZATION,
                        object_id=uuid.UUID(authorization_id),
                    )
            return changed

    def create_approval(self, *, store_id: str, project_id: str, submitted_by: str,
                        values: dict, decided_by: str | None = None,
                        request_id: uuid.UUID | None = None) -> dict:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            decision = values["decision"]
            source_id = values.get("source_approval_id")
            if values["approval_type"] == "owner_adoption":
                cursor.execute("""
                    SELECT id, approval_type, decision, target_type, target_id, target_version, adopted_at
                    FROM approvals
                    WHERE id=%s AND store_id=%s AND project_id=%s
                    FOR UPDATE
                """, (source_id, store_id, project_id))
                source = cursor.fetchone()
                if (not source or source["approval_type"] != "operator_review" or source["decision"] != "pending"
                        or source["adopted_at"] is not None or source["target_type"] != values["target_type"]
                        or str(source["target_id"]) != str(values["target_id"])
                        or source["target_version"] != values.get("target_version")):
                    raise ValueError("source_approval_unavailable_store")
            cursor.execute("""
                INSERT INTO approvals(
                    store_id, project_id, approval_type, target_type, target_id, target_version,
                    submitted_by, decided_by, source_approval_id, decision, reason, decided_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                          CASE WHEN %s IS NULL THEN NULL ELSE clock_timestamp() END)
                RETURNING *
            """, (store_id, project_id, values["approval_type"], values["target_type"], values["target_id"],
                  values.get("target_version"), submitted_by, decided_by, values.get("source_approval_id"),
                  decision, values.get("reason"), decided_by))
            approval = dict(cursor.fetchone())
            if values["approval_type"] == "owner_adoption":
                cursor.execute("""
                    UPDATE approvals SET adopted_by=%s, adopted_at=clock_timestamp()
                    WHERE id=%s AND adopted_at IS NULL
                """, (decided_by, source_id))
                if cursor.rowcount != 1:
                    raise ValueError("source_approval_unavailable_store")
            append_audit_event(
                connection, EventContext(request_id or uuid.uuid4(), store_id=uuid.UUID(store_id),
                                         project_id=uuid.UUID(project_id), actor_id=uuid.UUID(submitted_by)),
                AuditAction.APPROVAL_DECIDED, object_type=ObjectType.APPROVAL,
                object_id=uuid.UUID(str(approval["id"])),
            )
            return approval

    def approvals(self, *, store_id: str, project_id: str) -> list[dict]:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT id, project_id, approval_type, target_type, target_id, target_version,
                       submitted_by, decided_by, decision, reason, created_at, decided_at
                FROM approvals WHERE store_id=%s AND project_id=%s ORDER BY created_at DESC
            """, (store_id, project_id))
            return [dict(row) for row in cursor.fetchall()]

    def approval(self, *, store_id: str, project_id: str, approval_id: str) -> dict | None:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT * FROM approvals WHERE store_id=%s AND project_id=%s AND id=%s
            """, (store_id, project_id, approval_id))
            row = cursor.fetchone()
            return dict(row) if row else None

    def consume_execution_authorization(self, job_id: str, worker_id: str, *,
                                        prepared_job: dict | None = None) -> tuple[bool, str | None]:
        """Atomically consume one call and the requested image count for a job."""
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT id, project_id_uuid, authorization_id, authorization_consumed, request, event_request_id
                FROM generation_jobs WHERE id=%s AND claimed_by=%s AND status='running'
                    AND lease_until > clock_timestamp() AND dispatch_id IS NULL
                FOR UPDATE
            """, (job_id, worker_id))
            job = cursor.fetchone()
            if not job:
                return False, "job_lease_lost"
            if prepared_job is not None and not self._same_submission(job, prepared_job):
                return False, "authorization_scope_mismatch"
            if not job["authorization_id"]:
                return False, "authorization_missing"
            refusal = self._dispatch_authorization_refusal(cursor, job)
            if refusal:
                return False, refusal
            if job["authorization_consumed"]:
                return True, None
            count = job["request"]["count"]
            cursor.execute("""
                UPDATE execution_authorizations
                SET used_calls=used_calls+1, used_images=used_images+%s
                WHERE id=%s AND status='approved' AND revoked_at IS NULL
                  AND expires_at>clock_timestamp()
                  AND used_calls+1<=max_calls AND used_images+%s<=max_images
                RETURNING id
            """, (count, job["authorization_id"], count))
            if not cursor.fetchone():
                return False, "authorization_exhausted"
            cursor.execute("UPDATE generation_jobs SET authorization_consumed=true WHERE id=%s", (job_id,))
            self._append_quota_audit(connection, job, AuditAction.QUOTA_CONSUMED, job["authorization_id"], count)
            return True, None

    @staticmethod
    def _same_submission(job, prepared_job) -> bool:
        return all(job[key] == prepared_job.get(key) for key in ("project_id_uuid", "authorization_id", "request"))

    @staticmethod
    def _dispatch_authorization_refusal(cursor, job) -> str | None:
        cursor.execute("""
            SELECT *, approved_at <= clock_timestamp() AND expires_at > clock_timestamp() AS current
            FROM execution_authorizations WHERE id=%s FOR UPDATE
        """, (job["authorization_id"],))
        authorization = cursor.fetchone()
        if (not authorization or authorization["status"] != "approved"
                or authorization["revoked_at"] is not None or not authorization["current"]):
            return "authorization_invalid"
        if not matches_execution_scope(authorization, job["project_id_uuid"], job["request"]):
            return "authorization_scope_mismatch"
        return None

    def record_permission_denial(self, *, request_id: uuid.UUID, access, action: str,
                                 project_id=None, job_id=None, authorization_id=None, reason: str):
        """Write a safe denial event without persisting submitted credentials or prompts."""
        try:
            with self.database() as connection, connection.cursor() as cursor:
                resolved_project = uuid.UUID(str(project_id)) if project_id else None
                resolved_job = uuid.UUID(str(job_id)) if job_id else None
                if resolved_project and access:
                    cursor.execute("SELECT 1 FROM projects WHERE store_id=%s AND id=%s",
                                   (str(access.store_id), str(resolved_project)))
                    if not cursor.fetchone():
                        resolved_project = resolved_job = None
                append_audit_event(
                    connection,
                    EventContext(request_id, store_id=access.store_id if access else None,
                                 project_id=resolved_project, actor_id=access.user_id if access else None),
                    AuditAction.PERMISSION_DENIED, object_type=ObjectType.JOB if resolved_job else ObjectType.PROJECT,
                    object_id=resolved_job or resolved_project,
                    outcome=AuditOutcome.DENIED,
                    error_code=(
                        ErrorCode.PROJECT_ACCESS_DENIED if reason.startswith("project") else
                        ErrorCode.AUTHORIZATION_INVALID if reason.startswith("authorization") else
                        ErrorCode.ACCESS_DENIED
                    ),
                )
        except (psycopg2.Error, ValueError):
            return

    @staticmethod
    def _record_dispatch_denial(cursor, job_id, worker_id, reservation, error_code):
        authorization_id, count = reservation or (None, None)
        cursor.execute("""
            UPDATE generation_provider_attempts AS attempt
            SET denial_code=%s, denied_authorization_id=%s, denied_image_count=%s
            FROM generation_jobs AS job
            WHERE job.id=%s AND job.claimed_by=%s AND job.status='running'
              AND job.lease_until > clock_timestamp()
              AND job.remote_id IS NULL AND job.dispatch_receipt_status IS NULL
              AND attempt.id=job.dispatch_id AND attempt.job_id=job.id AND attempt.kind='submit'
              AND attempt.attempt_no IS NOT NULL AND attempt.handed_off_at IS NULL
              AND attempt.receipt_status IS NULL AND attempt.denial_code IS NULL
              AND job.authorization_consumed = (%s IS NOT NULL)
        """, (error_code, authorization_id, count, job_id, worker_id, authorization_id))

    def deny_job_submission(self, job_id: str, worker_id: str, *, reservation: tuple[str, int] | None,
                            error_code: ErrorCode = ErrorCode.AUTHORIZATION_INVALID):
        """Persist a confirmed denial before settling its quota and events."""
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(18001832, hashtext(%s))", (job_id,))
            cursor.execute("""
                SELECT dispatch_id FROM generation_jobs
                WHERE id=%s AND claimed_by=%s AND status='running' AND lease_until > clock_timestamp()
                  AND remote_id IS NULL AND dispatch_receipt_status IS NULL FOR UPDATE
            """, (job_id, worker_id))
            row = cursor.fetchone()
            if row is None:
                return
            if row["dispatch_id"] is None:
                self._finish_submission_denial(connection, cursor, job_id, error_code, reservation)
                return
            self._record_dispatch_denial(cursor, job_id, worker_id, reservation, error_code)

        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(18001832, hashtext(%s))", (job_id,))
            cursor.execute("""
                SELECT id FROM generation_jobs
                WHERE id=%s AND claimed_by=%s AND status='running' AND lease_until > clock_timestamp()
                  AND remote_id IS NULL AND dispatch_receipt_status IS NULL FOR UPDATE
            """, (job_id, worker_id))
            if cursor.fetchone():
                self._settle_dispatch_denial(connection, cursor, job_id)

    def _settle_dispatch_denial(self, connection, cursor, job_id):
        cursor.execute("""
            SELECT attempt.denial_code, attempt.denied_authorization_id, attempt.denied_image_count
            FROM generation_jobs AS job
            JOIN generation_provider_attempts AS attempt ON attempt.id=job.dispatch_id AND attempt.job_id=job.id
            WHERE job.id=%s AND job.remote_id IS NULL AND job.dispatch_receipt_status IS NULL
              AND attempt.denial_code IS NOT NULL
        """, (job_id,))
        row = cursor.fetchone()
        if row:
            reservation = (row["denied_authorization_id"], row["denied_image_count"])
            self._finish_submission_denial(connection, cursor, job_id, ErrorCode(row["denial_code"]), reservation)

    def _finish_submission_denial(self, connection, cursor, job_id, error_code, reservation):
        authorization_id, count = reservation or (None, None)
        error = "提交前无法读取参考素材" if error_code == ErrorCode.STORAGE_UNAVAILABLE else "当前调用授权已失效或超出批准范围"
        cursor.execute("""
            UPDATE generation_jobs
            SET status='failed', error=%s, updated_at=now(), claimed_by=NULL, lease_until=NULL,
                authorization_consumed=authorization_consumed AND NOT %s
            WHERE id=%s AND status='running' AND (NOT %s OR authorization_consumed)
            RETURNING id, event_request_id, status
        """, (error, authorization_id is not None, job_id, authorization_id is not None))
        row = cursor.fetchone()
        if row is None:
            return
        if authorization_id is not None:
            cursor.execute("""
                UPDATE execution_authorizations SET used_calls=used_calls-1, used_images=used_images-%s
                WHERE id=%s
            """, (count, authorization_id))
            self._append_quota_audit(connection, row, AuditAction.QUOTA_RELEASED, authorization_id, count)
        self._append_generation_event(connection, row, JobPhase.STATUS_CHANGED, error_code=error_code)
        context = self._generation_event_context(connection, row)
        if context.store_id and error_code == ErrorCode.AUTHORIZATION_INVALID:
            append_audit_event(
                connection, context, AuditAction.AUTHORIZATION_DENIED, object_type=ObjectType.JOB,
                object_id=uuid.UUID(job_id), outcome=AuditOutcome.DENIED, error_code=error_code,
            )

    def _retry_expired_denials(self):
        skipped = []
        for _ in range(EXPIRED_DENIAL_BATCH_SIZE):
            with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("""
                    SELECT job.id, job.event_request_id, attempt.id AS attempt_id
                    FROM generation_jobs AS job
                    JOIN generation_provider_attempts AS attempt ON attempt.id=job.dispatch_id AND attempt.job_id=job.id
                    WHERE job.status='running' AND (job.lease_until IS NULL OR job.lease_until <= now())
                      AND job.remote_id IS NULL AND job.dispatch_receipt_status IS NULL
                      AND attempt.denial_code IS NOT NULL
                      AND (attempt.denial_retry_at IS NULL OR attempt.denial_retry_at <= now())
                      AND NOT (job.id=ANY(%s))
                    ORDER BY COALESCE(attempt.denial_retry_at, job.lease_until, '-infinity'), job.id
                    LIMIT 1 FOR UPDATE OF job SKIP LOCKED
                """, (skipped,))
                job = cursor.fetchone()
                if job is None:
                    return
                cursor.execute("SELECT pg_try_advisory_xact_lock(18001832, hashtext(%s)) AS locked", (job["id"],))
                if not cursor.fetchone()["locked"]:
                    skipped.append(job["id"])
                    continue

                cursor.execute("SET LOCAL lock_timeout = '500ms'")
                cursor.execute("SET LOCAL statement_timeout = '2s'")
                cursor.execute("SAVEPOINT settle_denial")
                try:
                    self._settle_dispatch_denial(connection, cursor, job["id"])
                    cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
                except psycopg2.Error as error:
                    # Roll back quota, status and events together, keeping the job lock
                    # and dispatch fence while scheduling this job's next attempt.
                    cursor.execute("ROLLBACK TO SAVEPOINT settle_denial")
                    cursor.execute("""
                        UPDATE generation_provider_attempts SET denial_retry_at=clock_timestamp()+interval '30 seconds'
                        WHERE id=%s
                    """, (job["attempt_id"],))
                    logger.error("Quota denial settlement deferred job_id=%s request_id=%s sqlstate=%s",
                                 job["id"], job["event_request_id"], error.pgcode)

    def claim(self, worker_id: str) -> dict | None:
        self._retry_expired_denials()
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                WITH expired AS MATERIALIZED (
                    SELECT job.id FROM generation_jobs AS job
                    WHERE job.status='running' AND (job.lease_until IS NULL OR job.lease_until <= now())
                      AND NOT EXISTS (
                          SELECT 1 FROM generation_provider_attempts AS attempt
                          WHERE attempt.id=job.dispatch_id AND attempt.denial_code IS NOT NULL
                      )
                    FOR UPDATE OF job SKIP LOCKED
                )
                SELECT id FROM expired WHERE pg_try_advisory_xact_lock(18001832, hashtext(id))
            """)
            expired_ids = [row["id"] for row in cursor.fetchall()]
            if expired_ids:
                # Recheck after acquiring the fence so newly committed denials stay
                # eligible for settlement, including those waiting for their next retry.
                cursor.execute("""
                    UPDATE generation_jobs
                    SET status=CASE WHEN remote_pollable AND NOT recover_only THEN 'waiting' ELSE 'uncertain' END,
                        error=CASE WHEN NOT (remote_pollable AND NOT recover_only)
                                   THEN '执行进程中断，请核对供应商使用记录；已有响应可恢复保存' END,
                        updated_at=now(), claimed_by=NULL, lease_until=NULL
                    WHERE id=ANY(%s) AND status='running'
                      AND NOT EXISTS (
                          SELECT 1 FROM generation_provider_attempts AS attempt
                          WHERE attempt.id=generation_jobs.dispatch_id AND attempt.denial_code IS NOT NULL
                      )
                    RETURNING id, event_request_id, status
                """, (expired_ids,))
                for expired in cursor.fetchall():
                    self._append_generation_event(connection, expired, JobPhase.STATUS_CHANGED)
            cursor.execute("""
                WITH candidate AS (
                    SELECT id FROM generation_jobs
                    WHERE status='queued' OR (status='waiting' AND remote_pollable
                          AND (lease_until IS NULL OR lease_until <= now()))
                    ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1
                )
                UPDATE generation_jobs SET status='running', claimed_by=%s,
                    lease_until=now()+interval '10 minutes', updated_at=now()
                WHERE id=(SELECT id FROM candidate) RETURNING *
            """, (worker_id,))
            row = cursor.fetchone()
            if row:
                self._append_generation_event(connection, row, JobPhase.CLAIMED)
            return dict(row) if row else None

    def update_job(self, job_id: str, status: str, *, worker_id: str, remote_id: str | None = None,
                   usage: dict | None = None, error: str | None = None,
                   phase: JobPhase = JobPhase.STATUS_CHANGED, error_code: ErrorCode | None = None) -> bool:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                UPDATE generation_jobs SET status=%s, remote_id=COALESCE(%s,remote_id),
                    usage=usage || %s, error=%s, updated_at=now(), claimed_by=NULL,
                    lease_until=CASE WHEN %s='waiting' THEN now()+interval '5 seconds' ELSE NULL END
                WHERE id=%s AND status='running' AND claimed_by=%s AND lease_until > clock_timestamp()
                RETURNING id, event_request_id, status
            """, (status, remote_id, Json(usage or {}), error, status, job_id, worker_id))
            changed = cursor.fetchone()
            if changed:
                self._append_generation_event(connection, changed, phase, error_code=error_code, usage=usage)
            return changed is not None

    def renew(self, job_id: str, worker_id: str) -> bool:
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                UPDATE generation_jobs SET lease_until=now()+interval '10 minutes'
                WHERE id=%s AND claimed_by=%s AND status='running' AND lease_until > clock_timestamp()
            """, (job_id, worker_id))
            return cursor.rowcount == 1

    def cancel_job(self, job_id: str, *, request_id: uuid.UUID | None = None,
                   actor_id: uuid.UUID | None = None) -> bool:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                UPDATE generation_jobs SET status='cancelled', updated_at=now()
                WHERE id=%s AND status='queued' AND NOT recover_only AND dispatch_id IS NULL AND remote_id IS NULL
                RETURNING id, event_request_id, status
            """, (job_id,))
            changed = cursor.fetchone()
            if changed:
                self._append_generation_event(connection, changed, JobPhase.STATUS_CHANGED)
                self._append_job_operation(connection, changed, AuditAction.JOB_CANCELLED, request_id, actor_id)
            return changed is not None

    def recover_job(self, job_id: str, *, from_cache: bool = True,
                    request_id: uuid.UUID | None = None, actor_id: uuid.UUID | None = None) -> bool:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                UPDATE generation_jobs SET status='queued', recover_only=%s, error=NULL,
                    claimed_by=NULL, lease_until=NULL, updated_at=now()
                WHERE id=%s AND status IN ('save_failed','uncertain') AND (%s OR remote_pollable)
                RETURNING id, event_request_id, status
            """, (from_cache, job_id, from_cache))
            changed = cursor.fetchone()
            if changed:
                self._append_generation_event(connection, changed, JobPhase.RECOVERED)
                self._append_job_operation(connection, changed, AuditAction.JOB_RECOVERED, request_id, actor_id)
            return changed is not None

    def prepare_job_submission(self, job_id: str, worker_id: str):
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT id, event_request_id, status FROM generation_jobs
                WHERE id=%s AND status='running' AND claimed_by=%s AND lease_until > clock_timestamp()
                  AND NOT recover_only AND remote_id IS NULL
                FOR UPDATE
            """, (job_id, worker_id))
            row = cursor.fetchone()
            if row is None:
                raise LeaseLost("Generation job lease expired")
            self._append_generation_event(connection, row, JobPhase.PREPARED)

    def begin_job_dispatch(self, job_id: str, worker_id: str) -> str:
        """Consume the sole dispatch permission and renew the lease at the handoff."""
        dispatch_id = str(uuid.uuid4())
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT id FROM generation_jobs WHERE id=%s FOR UPDATE", (job_id,))
            cursor.execute("""
                UPDATE generation_jobs SET dispatch_id=%s, lease_until=clock_timestamp()+interval '10 minutes'
                WHERE id=%s AND status='running' AND claimed_by=%s AND lease_until > clock_timestamp()
                  AND NOT recover_only AND remote_id IS NULL AND dispatch_id IS NULL
            """, (dispatch_id, job_id, worker_id))
            if cursor.rowcount != 1:
                raise LeaseLost("Generation job cannot begin dispatch")
            cursor.execute("""
                INSERT INTO generation_provider_attempts (id, job_id, kind, attempt_no) VALUES (%s,%s,'submit',1)
            """, (dispatch_id, job_id))
        return dispatch_id

    @contextmanager
    def dispatch_handoff(self, job_id: str, worker_id: str, dispatch_id: str, *,
                         prepared_job: dict | None = None, reservation: tuple[str, int] | None = None):
        # Reclamation takes the same lock. Keep it through the adapter call; leases and
        # their heartbeats can still be renewed on a separate connection.
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(18001832, hashtext(%s))", (job_id,))

            def verify_submission():
                try:
                    cursor.execute("""
                        SELECT project_id_uuid, authorization_id, authorization_consumed, request
                        FROM generation_jobs
                        WHERE id=%s AND claimed_by=%s AND dispatch_id=%s
                          AND status='running' AND lease_until > clock_timestamp()
                    """, (job_id, worker_id, dispatch_id))
                except (psycopg2.InterfaceError, psycopg2.OperationalError):
                    raise LeaseLost("Generation dispatch connection was lost") from None
                row = cursor.fetchone()
                if not row:
                    raise LeaseLost("Generation job cannot enter the provider adapter")
                if prepared_job is not None and not self._same_submission(row, prepared_job):
                    raise AuthorizationDenied("authorization_scope_mismatch")
                if row["authorization_id"]:
                    if not row["authorization_consumed"]:
                        raise AuthorizationDenied("authorization_missing")
                    refusal = self._dispatch_authorization_refusal(cursor, row)
                    if refusal:
                        raise AuthorizationDenied(refusal)
                reference_id = row["request"].get("reference_asset_id")
                if row["project_id_uuid"] and reference_id:
                    cursor.execute("SELECT project_id_uuid FROM generation_assets WHERE id=%s", (reference_id,))
                    asset = cursor.fetchone()
                    if not asset or not reference_in_project(asset, row["project_id_uuid"]):
                        raise AuthorizationDenied("authorization_scope_mismatch")

            def verify():
                try:
                    verify_submission()
                except AuthorizationDenied as denial:
                    self._record_dispatch_denial(cursor, job_id, worker_id, reservation, denial.error_code)
                    connection.commit()
                    raise

            def enter_adapter():
                verify()
                # Commit evidence before calling the adapter while the outer connection
                # retains both the reclamation fence and the authorization row lock.
                with self.database() as evidence, evidence.cursor(cursor_factory=RealDictCursor) as writer:
                    writer.execute("""
                        UPDATE generation_provider_attempts SET handed_off_at=clock_timestamp()
                        WHERE id=%s AND job_id=%s AND kind='submit' AND handed_off_at IS NULL AND denial_code IS NULL
                        RETURNING attempt_no
                    """, (dispatch_id, job_id))
                    attempt = writer.fetchone()
                    if attempt is None:
                        raise LeaseLost("Generation job already entered the dispatch window")
                    writer.execute("SELECT id, event_request_id, status FROM generation_jobs WHERE id=%s", (job_id,))
                    self._append_generation_event(
                        evidence, writer.fetchone(), JobPhase.SUBMITTED, attempt_no=attempt["attempt_no"],
                    )
                verify()

            verify()
            yield enter_adapter

    def begin_job_poll(self, job_id: str, worker_id: str, remote_id: str) -> str:
        attempt_id = str(uuid.uuid4())
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT id, event_request_id, status FROM generation_jobs
                WHERE id=%s AND claimed_by=%s AND status='running' AND lease_until > clock_timestamp()
                  AND remote_pollable AND remote_id=%s
                FOR UPDATE
            """, (job_id, worker_id, remote_id))
            row = cursor.fetchone()
            if row is None:
                raise LeaseLost("Generation job cannot poll the provider")
            cursor.execute("""
                INSERT INTO generation_provider_attempts(id, job_id, kind, remote_id, attempt_no)
                SELECT %s,%s,'poll',%s,count(*)+1 FROM generation_provider_attempts WHERE job_id=%s
                RETURNING attempt_no
            """, (attempt_id, job_id, remote_id, job_id))
            self._append_generation_event(
                connection, row, JobPhase.POLL_STARTED, attempt_no=cursor.fetchone()["attempt_no"],
            )
        return attempt_id

    def record_submission_receipt(self, job_id: str, dispatch_id: str, status: str,
                                  remote_id: str | None, usage: dict):
        """Attach immutable receipt evidence to its attempt, independently of the lease."""
        # Keep the original poll target recoverable even when the receipt or audit
        # transaction fails. This only records evidence against the existing dispatch.
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                UPDATE generation_jobs SET remote_id=%s, usage=usage || %s,
                    remote_pollable=(%s='pending' AND %s IS NOT NULL), updated_at=now()
                WHERE id=%s AND dispatch_id=%s AND dispatch_receipt_status IS NULL
                  AND (remote_id IS NULL OR (remote_id=%s AND %s='pending' AND NOT remote_pollable))
            """, (remote_id, Json(usage), status, remote_id, job_id, dispatch_id, remote_id, status))

        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                UPDATE generation_provider_attempts AS attempt
                SET receipt_status=%s, remote_id=%s, usage=%s
                FROM generation_jobs AS job
                WHERE job.id=%s AND job.dispatch_id=%s AND attempt.id=job.dispatch_id
                  AND attempt.job_id=job.id AND attempt.kind='submit' AND attempt.receipt_status IS NULL
                RETURNING job.id, job.event_request_id, job.status, attempt.attempt_no
            """, (status, remote_id, Json(usage), job_id, dispatch_id))
            row = cursor.fetchone()
            if row:
                self._append_generation_event(connection, row, JobPhase.RESPONDED,
                                              attempt_no=row["attempt_no"], usage=usage)

        # Record completion of the job's receipt update separately. Rejection here
        # leaves the original ID, the attempt and its audit evidence available.
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                UPDATE generation_jobs AS job SET dispatch_receipt_status=attempt.receipt_status
                FROM generation_provider_attempts AS attempt
                WHERE job.id=%s AND job.dispatch_id=%s AND attempt.id=job.dispatch_id
                  AND attempt.receipt_status IS NOT NULL AND job.dispatch_receipt_status IS NULL
            """, (job_id, dispatch_id))

    def record_poll_receipt(self, job_id: str, attempt_id: str, status: str, usage: dict):
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                UPDATE generation_provider_attempts AS attempt SET receipt_status=%s, usage=%s
                FROM generation_jobs AS job
                WHERE attempt.id=%s AND attempt.kind='poll' AND attempt.receipt_status IS NULL
                  AND job.id=%s AND job.id=attempt.job_id
                RETURNING job.id, job.event_request_id, job.status, attempt.attempt_no
            """, (status, Json(usage), attempt_id, job_id))
            row = cursor.fetchone()
            if row:
                self._append_generation_event(connection, row, JobPhase.RESPONDED,
                                              attempt_no=row["attempt_no"], usage=usage)

    @staticmethod
    def _generation_event_context(connection, row) -> EventContext:
        request_id = uuid.UUID(str(row["event_request_id"]))
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT project.store_id, project.id, requester.id
                FROM generation_jobs AS job JOIN projects AS project ON project.id=job.project_id_uuid
                JOIN users AS requester ON requester.id=job.requested_by AND requester.store_id=project.store_id
                WHERE job.id=%s
            """, (row["id"],))
            scope = cursor.fetchone()
        return EventContext(request_id, *(uuid.UUID(part) for part in scope)) if scope else EventContext(request_id)

    def _append_quota_audit(self, connection, row, action, authorization_id, count):
        context = self._generation_event_context(connection, row)
        if context.store_id:
            append_audit_event(
                connection, context, action, object_type=ObjectType.BUDGET_AUTHORIZATION,
                object_id=uuid.UUID(authorization_id), usage={"image_count": count},
            )

    def _append_job_operation(self, connection, row, action, request_id, actor_id):
        if request_id is None or actor_id is None:
            return
        context = self._generation_event_context(connection, row)
        if context.store_id:
            append_audit_event(
                connection, EventContext(request_id, context.store_id, context.project_id, actor_id),
                action, object_type=ObjectType.JOB, object_id=uuid.UUID(row["id"]),
            )

    def _append_generation_event(self, connection, row, phase, *, error_code=None, attempt_no=None, usage=None):
        try:
            job_id = uuid.UUID(row["id"])
        except ValueError:
            # Pre-migration imports may have non-UUID IDs. Preserve those records unchanged.
            return
        context = self._generation_event_context(connection, row)
        status = JobStatus(row["status"])
        if context.store_id is None:
            append_legacy_generation_event(connection, context.request_id, job_id, phase, status, error_code=error_code)
            return
        if attempt_no is None and phase in (JobPhase.STATUS_CHANGED, JobPhase.SAVED, JobPhase.RECOVERED):
            with connection.cursor() as cursor:
                cursor.execute("SELECT max(attempt_no) FROM generation_provider_attempts WHERE job_id=%s", (row["id"],))
                attempt_no = cursor.fetchone()[0]
        append_job_event(connection, context, job_id, phase, status, attempt_no=attempt_no,
                         error_code=error_code, usage=usage)

    def record_system_errors(self, context: EventContext, errors: list[tuple[SystemComponent, ErrorCode]]):
        try:
            with self.database(connect_timeout=2) as connection, connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '2s'")
                for component, code in errors:
                    append_system_error(connection, context, component, code)
        except psycopg2.Error:
            # Diagnostics already include the request ID when the event store is unavailable.
            return

    def assets(self, job_id: str) -> list[dict]:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT * FROM generation_assets WHERE job_id=%s ORDER BY created_at", (job_id,))
            return [dict(row) for row in cursor.fetchall()]

    def asset(self, asset_id: str) -> dict | None:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT * FROM generation_assets WHERE id=%s", (asset_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def save_asset(self, asset_id: str, object_key: str, mime: str, content: bytes, *,
                   job_id: str | None = None, metadata: dict | None = None,
                   storage_location: str = "private", worker_id: str | None = None,
                   project_id_uuid: str | None = None) -> dict:
        bucket = self.bucket(storage_location)
        digest = sha256(content).hexdigest()
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            self._lock_job_for_asset(cursor, job_id, worker_id)
            cursor.execute("""
                INSERT INTO generation_asset_intents(id, job_id, project_id_uuid, storage_location, object_key, mime,
                                                     byte_size, content_digest, metadata)
                SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s WHERE NOT EXISTS (SELECT 1 FROM generation_assets WHERE id=%s)
                ON CONFLICT (id) DO NOTHING
            """, (asset_id, job_id, project_id_uuid, storage_location, object_key, mime, len(content), digest,
                  Json(metadata or {}), asset_id))

        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            self._lock_job_for_asset(cursor, job_id, worker_id)
            cursor.execute("SELECT * FROM generation_asset_intents WHERE id=%s FOR UPDATE", (asset_id,))
            intent = cursor.fetchone()
            if intent and (intent["storage_location"], intent["object_key"], intent["job_id"], intent.get("project_id_uuid"),
                           intent["content_digest"], intent["mime"]) != (storage_location, object_key, job_id,
                                                                           project_id_uuid, digest, mime):
                raise ValueError("Asset ID belongs to another storage location, key, job or content")
            cursor.execute("SELECT * FROM generation_assets WHERE id=%s", (asset_id,))
            existing = cursor.fetchone()
            if existing:
                if (existing["storage_location"], existing["object_key"], existing["job_id"],
                        existing["project_id_uuid"]) != (storage_location, object_key, job_id, project_id_uuid):
                    raise ValueError("Asset ID belongs to another storage location, key, job or project")
                cursor.execute("DELETE FROM generation_asset_intents WHERE id=%s", (asset_id,))
                return dict(existing)
            # Insert first to check uniqueness before writing bytes. The earlier intent
            # survives a PUT or database commit whose outcome is unknown.
            asset = self._index_asset(cursor, intent)
            if not self._asset_intent_written(intent):
                try:
                    self.s3().put_object(Bucket=bucket, Key=object_key, Body=content, ContentType=mime, IfNoneMatch="*")
                except ClientError as error:
                    if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412 or not self._asset_intent_written(intent):
                        raise StorageUnavailable("素材写入失败，请检查目标存储后重试") from None
                except (BotoCoreError, KeyError, ValueError):
                    raise StorageUnavailable("素材写入失败，请检查目标存储后重试") from None
            return asset

    def reconcile_asset_intent(self):
        """Index one completed PUT whose asset transaction did not commit."""
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT * FROM generation_asset_intents WHERE check_after <= now()
                ORDER BY check_after, id LIMIT 1 FOR UPDATE SKIP LOCKED
            """)
            intent = cursor.fetchone()
            if not intent:
                return
            try:
                written = self._asset_intent_written(intent)
            except StorageUnavailable:
                written = False
            if written:
                cursor.execute("SELECT id FROM generation_assets WHERE id=%s AND storage_location=%s AND object_key=%s",
                               (intent["id"], intent["storage_location"], intent["object_key"]))
                if cursor.fetchone():
                    cursor.execute("DELETE FROM generation_asset_intents WHERE id=%s", (intent["id"],))
                else:
                    self._index_asset(cursor, intent)
            else:
                cursor.execute("UPDATE generation_asset_intents SET check_after=now()+interval '5 minutes' WHERE id=%s",
                               (intent["id"],))

    def _asset_intent_written(self, intent: dict) -> bool:
        content = self.read_asset(intent, probe=True, max_bytes=intent["byte_size"] + 1, missing_ok=True)
        if content is None:
            return False
        if len(content) != intent["byte_size"] or sha256(content).hexdigest() != intent["content_digest"]:
            raise StorageUnavailable("已存在素材的摘要不一致，请核对原存储对象")
        return True

    @staticmethod
    def _index_asset(cursor, intent) -> dict:
        cursor.execute("""
            INSERT INTO generation_assets(id,job_id,project_id_uuid,object_key,mime,byte_size,metadata,storage_location)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """, (intent["id"], intent["job_id"], intent.get("project_id_uuid"), intent["object_key"], intent["mime"],
              intent["byte_size"], Json(intent["metadata"]), intent["storage_location"]))
        asset = dict(cursor.fetchone())
        cursor.execute("DELETE FROM generation_asset_intents WHERE id=%s", (intent["id"],))
        return asset

    @staticmethod
    def _lock_job_for_asset(cursor, job_id: str | None, worker_id: str | None):
        if worker_id is None:
            return
        cursor.execute("""
            SELECT id FROM generation_jobs
            WHERE id=%s AND status='running' AND claimed_by=%s AND lease_until > clock_timestamp()
            FOR NO KEY UPDATE
        """, (job_id, worker_id))
        if not cursor.fetchone():
            raise LeaseLost("Generation job lease expired")

    def read_asset(self, asset: dict, *, probe: bool = False, max_bytes: int | None = None,
                   missing_ok: bool = False) -> bytes | None:
        try:
            response = self.s3(probe=probe).get_object(Bucket=self.bucket(asset["storage_location"]), Key=asset["object_key"])
            try:
                return response["Body"].read(max_bytes)
            finally:
                response["Body"].close()
        except ClientError as error:
            if missing_ok and error.response.get("Error", {}).get("Code") in ("NoSuchKey", "NotFound", "404"):
                return None
            raise StorageUnavailable("素材读取失败，请检查原存储") from None
        except (BotoCoreError, KeyError, ValueError):
            raise StorageUnavailable("素材读取失败，请检查原存储") from None

    @staticmethod
    def bucket(storage_location: str) -> str:
        public = os.environ.get("MINIO_BUCKET")
        if storage_location == "public" and public:
            return public
        if storage_location == "private":
            private = os.environ.get("MINIO_PRIVATE_BUCKET")
            if private and private != public:
                return private
        raise StorageUnavailable("素材存储未配置或公开桶与内部桶相同")

    def storage_status(self, storage_location: str) -> str:
        try:
            bucket = self.bucket(storage_location)
            self.s3(probe=True).head_bucket(Bucket=bucket)
        except (BotoCoreError, ClientError, KeyError, ValueError, StorageUnavailable):
            return "unavailable"
        return "ok"

    def s3(self, *, probe: bool = False):
        secure = os.environ.get("MINIO_SECURE", "false").lower() == "true"
        endpoint = os.environ["MINIO_ENDPOINT"]
        if not endpoint.startswith(("http://", "https://")):
            endpoint = ("https://" if secure else "http://") + endpoint
        return botocore.session.get_session().create_client(
            "s3", endpoint_url=endpoint, region_name=os.environ.get("MINIO_REGION", "us-east-1"),
            aws_access_key_id=os.environ["MINIO_ACCESS_KEY"], aws_secret_access_key=os.environ["MINIO_SECRET_KEY"],
            config=Config(signature_version="s3v4", proxies={}, s3={"addressing_style": "path"},
                          connect_timeout=2 if probe else 10, read_timeout=2 if probe else 60,
                          retries={"total_max_attempts": 1 if probe else 3}),
        )
