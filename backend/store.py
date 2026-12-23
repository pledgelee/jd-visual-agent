from contextlib import contextmanager
from hashlib import sha256
import os
import uuid

import botocore.session
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
import psycopg2
from psycopg2.extras import Json, RealDictCursor

from backend.events import (
    ErrorCode, EventContext, JobPhase, JobStatus, SystemComponent, append_legacy_generation_event, append_system_error,
)

from backend.migrations import SchemaMismatch, check_schema
from backend.settings import generation_storage


class StorageUnavailable(RuntimeError):
    pass


class LeaseLost(RuntimeError):
    pass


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

    def runtime_status(self) -> dict:
        result = {"database": "unavailable", "schema": "unknown", "worker": "unknown",
                  "last_heartbeat_at": None, "worker_heartbeats": None, "queue": None, "recent_job_error": None}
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
                    worker="ok" if fresh else "stale",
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
                INSERT INTO generation_jobs(id, project_id, status, request, idempotency_key, fingerprint,
                                            output_storage, event_request_id)
                VALUES (%s, %s, 'queued', %s, %s, %s, %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING RETURNING *
            """, (job_id, payload["project_id"], Json(payload), idempotency_key, fingerprint,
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

    def jobs(self, limit: int = 60) -> list[dict]:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT * FROM generation_jobs ORDER BY created_at DESC LIMIT %s", (limit,))
            return [dict(row) for row in cursor.fetchall()]

    def job(self, job_id: str) -> dict | None:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT * FROM generation_jobs WHERE id=%s", (job_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def job_by_request(self, idempotency_key: str) -> dict | None:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT * FROM generation_jobs WHERE idempotency_key=%s", (idempotency_key,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def claim(self, worker_id: str) -> dict | None:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            # 已发出的同步付费调用发生中断时，绝不自动重新提交。
            cursor.execute("""
                WITH expired AS (
                    SELECT id, remote_pollable AND NOT recover_only AS can_poll
                    FROM generation_jobs WHERE status='running' AND (lease_until IS NULL OR lease_until <= now())
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE generation_jobs AS job
                SET status=CASE WHEN expired.can_poll THEN 'waiting' ELSE 'uncertain' END,
                    error=CASE WHEN NOT expired.can_poll THEN '执行进程中断，请核对供应商使用记录；已有响应可恢复保存' END,
                    updated_at=now(), claimed_by=NULL, lease_until=NULL
                FROM expired WHERE job.id=expired.id
                  AND pg_try_advisory_xact_lock(18001832, hashtext(job.id))
                RETURNING job.id, job.event_request_id, job.status
            """)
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
                self._append_generation_event(connection, changed, phase, error_code=error_code)
            return changed is not None

    def renew(self, job_id: str, worker_id: str) -> bool:
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                UPDATE generation_jobs SET lease_until=now()+interval '10 minutes'
                WHERE id=%s AND claimed_by=%s AND status='running' AND lease_until > clock_timestamp()
            """, (job_id, worker_id))
            return cursor.rowcount == 1

    def cancel_job(self, job_id: str) -> bool:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                UPDATE generation_jobs SET status='cancelled', updated_at=now()
                WHERE id=%s AND status='queued' AND NOT recover_only AND dispatch_id IS NULL AND remote_id IS NULL
                RETURNING id, event_request_id, status
            """, (job_id,))
            changed = cursor.fetchone()
            if changed:
                self._append_generation_event(connection, changed, JobPhase.STATUS_CHANGED)
            return changed is not None

    def recover_job(self, job_id: str, *, from_cache: bool = True) -> bool:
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
            cursor.execute("INSERT INTO generation_provider_attempts (id, job_id, kind) VALUES (%s,%s,'submit')",
                           (dispatch_id, job_id))
        return dispatch_id

    @contextmanager
    def dispatch_handoff(self, job_id: str, worker_id: str, dispatch_id: str):
        # Reclamation takes the same lock. Keep it through the adapter call; leases and
        # their heartbeats can still be renewed on a separate connection.
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(18001832, hashtext(%s))", (job_id,))

            def verify():
                try:
                    cursor.execute("""
                        SELECT 1 FROM generation_jobs WHERE id=%s AND claimed_by=%s AND dispatch_id=%s
                          AND status='running' AND lease_until > clock_timestamp()
                    """, (job_id, worker_id, dispatch_id))
                except (psycopg2.InterfaceError, psycopg2.OperationalError):
                    raise LeaseLost("Generation dispatch connection was lost") from None
                if not cursor.fetchone():
                    raise LeaseLost("Generation job cannot enter the provider adapter")

            verify()
            yield verify

    def begin_job_poll(self, job_id: str, worker_id: str, remote_id: str) -> str:
        attempt_id = str(uuid.uuid4())
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO generation_provider_attempts(id, job_id, kind, remote_id)
                SELECT %s,id,'poll',remote_id FROM generation_jobs
                WHERE id=%s AND claimed_by=%s AND status='running' AND lease_until > clock_timestamp()
                  AND remote_pollable AND remote_id=%s
            """, (attempt_id, job_id, worker_id, remote_id))
            if cursor.rowcount != 1:
                raise LeaseLost("Generation job cannot poll the provider")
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
                RETURNING job.id, job.event_request_id, job.status
            """, (status, remote_id, Json(usage), job_id, dispatch_id))
            row = cursor.fetchone()
            if row:
                self._append_generation_event(connection, row, JobPhase.SUBMITTED)
                self._append_generation_event(connection, row, JobPhase.RESPONDED)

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
                RETURNING job.id, job.event_request_id, job.status
            """, (status, Json(usage), attempt_id, job_id))
            row = cursor.fetchone()
            if row:
                self._append_generation_event(connection, row, JobPhase.RESPONDED)

    @staticmethod
    def _append_generation_event(connection, row, phase, *, error_code=None):
        try:
            job_id = uuid.UUID(row["id"])
        except ValueError:
            # Pre-migration imports may have non-UUID IDs. Preserve those records unchanged.
            return
        append_legacy_generation_event(
            connection, uuid.UUID(str(row["event_request_id"])), job_id,
            phase, JobStatus(row["status"]), error_code=error_code,
        )

    def record_system_error(self, context: EventContext, component: SystemComponent, code: ErrorCode):
        try:
            with self.database() as connection:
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
                   storage_location: str = "private", worker_id: str | None = None) -> dict:
        bucket = self.bucket(storage_location)
        digest = sha256(content).hexdigest()
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            self._lock_job_for_asset(cursor, job_id, worker_id)
            cursor.execute("""
                INSERT INTO generation_asset_intents(id, job_id, storage_location, object_key, mime,
                                                     byte_size, content_digest, metadata)
                SELECT %s,%s,%s,%s,%s,%s,%s,%s WHERE NOT EXISTS (SELECT 1 FROM generation_assets WHERE id=%s)
                ON CONFLICT (id) DO NOTHING
            """, (asset_id, job_id, storage_location, object_key, mime, len(content), digest, Json(metadata or {}), asset_id))

        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            self._lock_job_for_asset(cursor, job_id, worker_id)
            cursor.execute("SELECT * FROM generation_asset_intents WHERE id=%s FOR UPDATE", (asset_id,))
            intent = cursor.fetchone()
            if intent and (intent["storage_location"], intent["object_key"], intent["job_id"],
                           intent["content_digest"], intent["mime"]) != (storage_location, object_key, job_id, digest, mime):
                raise ValueError("Asset ID belongs to another storage location, key, job or content")
            cursor.execute("SELECT * FROM generation_assets WHERE id=%s", (asset_id,))
            existing = cursor.fetchone()
            if existing:
                if (existing["storage_location"], existing["object_key"], existing["job_id"]) != (storage_location, object_key, job_id):
                    raise ValueError("Asset ID belongs to another storage location, key or job")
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
            INSERT INTO generation_assets(id,job_id,object_key,mime,byte_size,metadata,storage_location)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """, (intent["id"], intent["job_id"], intent["object_key"], intent["mime"], intent["byte_size"],
              Json(intent["metadata"]), intent["storage_location"]))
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
