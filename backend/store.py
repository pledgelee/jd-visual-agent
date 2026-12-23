from contextlib import contextmanager
import os
import uuid

import botocore.session
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
import psycopg2
from psycopg2.extras import Json, RealDictCursor

from backend.events import (
    ErrorCode, EventContext, JobPhase, JobStatus, SystemComponent, append_job_event, append_system_error,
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
                  "last_heartbeat_at": None, "queue": None, "recent_job_error": None}
        try:
            with self.database(connect_timeout=2) as connection, connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '2s'")
                result["database"] = "ok"
                check_schema(cursor)
                result["schema"] = "ok"
                cursor.execute("""
                    SELECT max(seen_at), COALESCE(max(seen_at) > now()-interval '90 seconds', false)
                    FROM generation_worker_heartbeats
                """)
                heartbeat, fresh = cursor.fetchone()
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
                UPDATE generation_jobs SET status='waiting', updated_at=now(),
                    claimed_by=NULL, lease_until=NULL
                WHERE status='running' AND lease_until <= now() AND remote_id IS NOT NULL AND NOT recover_only
                RETURNING id, event_request_id, status
            """)
            for expired in cursor.fetchall():
                self._append_generation_event(connection, expired, JobPhase.STATUS_CHANGED)
            cursor.execute("""
                UPDATE generation_jobs SET status='uncertain', error='执行进程中断，请核对供应商使用记录；已有响应可恢复保存',
                    updated_at=now(), claimed_by=NULL, lease_until=NULL
                WHERE status='running' AND lease_until <= now() AND (remote_id IS NULL OR recover_only)
                RETURNING id, event_request_id, status
            """)
            for expired in cursor.fetchall():
                self._append_generation_event(connection, expired, JobPhase.STATUS_CHANGED)
            cursor.execute("""
                WITH candidate AS (
                    SELECT id FROM generation_jobs
                    WHERE status='queued' OR (status='waiting' AND (lease_until IS NULL OR lease_until < now()))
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
                   phase: JobPhase = JobPhase.STATUS_CHANGED, error_code: ErrorCode | None = None,
                   observations: tuple[JobPhase, ...] = ()) -> bool:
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
                for observed in observations:
                    self._append_generation_event(
                        connection, changed, observed, usage=usage if observed == JobPhase.RESPONDED else None,
                    )
                self._append_generation_event(connection, changed, phase, error_code=error_code, usage=usage)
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
                WHERE id=%s AND status='queued' AND NOT recover_only
                RETURNING id, event_request_id, status
            """, (job_id,))
            changed = cursor.fetchone()
            if changed:
                self._append_generation_event(connection, changed, JobPhase.STATUS_CHANGED)
            return changed is not None

    def recover_job(self, job_id: str) -> bool:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                UPDATE generation_jobs SET status='queued', recover_only=true, error=NULL,
                    claimed_by=NULL, lease_until=NULL, updated_at=now()
                WHERE id=%s AND status IN ('save_failed','uncertain')
                RETURNING id, event_request_id, status
            """, (job_id,))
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

    @staticmethod
    def _append_generation_event(connection, row, phase, *, error_code=None, usage=None):
        try:
            job_id = uuid.UUID(row["id"])
        except ValueError:
            # Pre-migration imports may have non-UUID IDs. Preserve those records unchanged.
            return
        context = EventContext(uuid.UUID(str(row["event_request_id"])))
        append_job_event(
            connection, context, job_id, phase, JobStatus(row["status"]),
            attempt_no=1, error_code=error_code, usage=usage,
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
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            if worker_id is not None:
                cursor.execute("""
                    SELECT id FROM generation_jobs
                    WHERE id=%s AND status='running' AND claimed_by=%s AND lease_until > clock_timestamp()
                    FOR UPDATE
                """, (job_id, worker_id))
                if not cursor.fetchone():
                    raise LeaseLost("Generation job lease expired")
            cursor.execute("""
                INSERT INTO generation_assets(id,job_id,object_key,mime,byte_size,metadata,storage_location)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO NOTHING
                RETURNING *
            """, (asset_id, job_id, object_key, mime, len(content), Json(metadata or {}), storage_location))
            asset = cursor.fetchone()
            if asset is None:
                cursor.execute("SELECT * FROM generation_assets WHERE id=%s", (asset_id,))
                existing = cursor.fetchone()
                if (existing["storage_location"], existing["object_key"], existing["job_id"]) != (storage_location, object_key, job_id):
                    raise ValueError("Asset ID belongs to another storage location, key or job")
                return dict(existing)
            try:
                self.s3().put_object(Bucket=bucket, Key=object_key, Body=content, ContentType=mime)
            except (BotoCoreError, ClientError, KeyError, ValueError):
                raise StorageUnavailable("素材写入失败，请检查目标存储后重试") from None
            return dict(asset)

    def read_asset(self, asset: dict) -> bytes:
        try:
            response = self.s3().get_object(Bucket=self.bucket(asset["storage_location"]), Key=asset["object_key"])
            try:
                return response["Body"].read()
            finally:
                response["Body"].close()
        except (BotoCoreError, ClientError, KeyError, ValueError):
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
