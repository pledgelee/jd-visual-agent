from contextlib import contextmanager
import os
import uuid

import botocore.session
from botocore.config import Config
import psycopg2
from psycopg2.extras import Json, RealDictCursor


class Store:
    @contextmanager
    def database(self):
        connection = psycopg2.connect(connect_timeout=8)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS generation_jobs (
                    id text PRIMARY KEY,
                    project_id text NOT NULL,
                    status text NOT NULL,
                    request jsonb NOT NULL,
                    idempotency_key text UNIQUE NOT NULL,
                    fingerprint text NOT NULL,
                    remote_id text,
                    usage jsonb NOT NULL DEFAULT '{}',
                    error text,
                    claimed_by text,
                    lease_until timestamptz,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS generation_jobs_status_created ON generation_jobs(status, created_at);
                CREATE TABLE IF NOT EXISTS generation_assets (
                    id text PRIMARY KEY,
                    job_id text REFERENCES generation_jobs(id),
                    object_key text UNIQUE NOT NULL,
                    mime text NOT NULL,
                    byte_size bigint NOT NULL,
                    metadata jsonb NOT NULL DEFAULT '{}',
                    created_at timestamptz NOT NULL DEFAULT now()
                );
            """)

    def create_job(self, payload: dict, idempotency_key: str, fingerprint: str) -> tuple[dict, bool]:
        job_id = str(uuid.uuid4())
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                INSERT INTO generation_jobs(id, project_id, status, request, idempotency_key, fingerprint)
                VALUES (%s, %s, 'queued', %s, %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING RETURNING *
            """, (job_id, payload["project_id"], Json(payload), idempotency_key, fingerprint))
            created = cursor.fetchone()
            if created:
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
                WHERE status='running' AND lease_until < now() AND remote_id IS NOT NULL
            """)
            cursor.execute("""
                UPDATE generation_jobs SET status='uncertain', error='执行进程中断，请核对供应商使用记录；已有响应可恢复保存',
                    updated_at=now(), claimed_by=NULL
                WHERE status='running' AND lease_until < now() AND remote_id IS NULL
            """)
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
            return dict(row) if row else None

    def update_job(self, job_id: str, status: str, *, remote_id: str | None = None, usage: dict | None = None, error: str | None = None):
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("""
                UPDATE generation_jobs SET status=%s, remote_id=COALESCE(%s,remote_id),
                    usage=COALESCE(%s,usage), error=%s, updated_at=now(), claimed_by=NULL,
                    lease_until=CASE WHEN %s='waiting' THEN now()+interval '5 seconds' ELSE NULL END
                WHERE id=%s
            """, (status, remote_id, Json(usage) if usage is not None else None, error, status, job_id))

    def renew(self, job_id: str, worker_id: str):
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_jobs SET lease_until=now()+interval '10 minutes' WHERE id=%s AND claimed_by=%s AND status='running'", (job_id, worker_id))

    def cancel_job(self, job_id: str) -> bool:
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_jobs SET status='cancelled', updated_at=now() WHERE id=%s AND status='queued'", (job_id,))
            return cursor.rowcount == 1

    def recover_job(self, job_id: str) -> bool:
        with self.database() as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE generation_jobs SET status='queued', error=NULL, updated_at=now() WHERE id=%s AND status IN ('save_failed','uncertain')", (job_id,))
            return cursor.rowcount == 1

    def assets(self, job_id: str) -> list[dict]:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT * FROM generation_assets WHERE job_id=%s ORDER BY created_at", (job_id,))
            return [dict(row) for row in cursor.fetchall()]

    def asset(self, asset_id: str) -> dict | None:
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT * FROM generation_assets WHERE id=%s", (asset_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def save_asset(self, asset_id: str, object_key: str, mime: str, content: bytes, *, job_id: str | None = None, metadata: dict | None = None) -> dict:
        self.s3().put_object(Bucket=os.environ["MINIO_BUCKET"], Key=object_key, Body=content, ContentType=mime)
        with self.database() as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                INSERT INTO generation_assets(id,job_id,object_key,mime,byte_size,metadata)
                VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO UPDATE SET metadata=EXCLUDED.metadata
                RETURNING *
            """, (asset_id, job_id, object_key, mime, len(content), Json(metadata or {})))
            return dict(cursor.fetchone())

    def read_asset(self, asset: dict) -> bytes:
        response = self.s3().get_object(Bucket=os.environ["MINIO_BUCKET"], Key=asset["object_key"])
        try:
            return response["Body"].read()
        finally:
            response["Body"].close()

    def s3(self):
        secure = os.environ.get("MINIO_SECURE", "false").lower() == "true"
        endpoint = os.environ["MINIO_ENDPOINT"]
        if not endpoint.startswith(("http://", "https://")):
            endpoint = ("https://" if secure else "http://") + endpoint
        return botocore.session.get_session().create_client(
            "s3", endpoint_url=endpoint, region_name=os.environ.get("MINIO_REGION", "us-east-1"),
            aws_access_key_id=os.environ["MINIO_ACCESS_KEY"], aws_secret_access_key=os.environ["MINIO_SECRET_KEY"],
            config=Config(signature_version="s3v4", proxies={}, s3={"addressing_style": "path"},
                          connect_timeout=10, read_timeout=60, retries={"max_attempts": 2}),
        )
