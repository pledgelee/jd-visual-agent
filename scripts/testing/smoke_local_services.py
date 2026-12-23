"""Exercise the isolated services from separate client processes."""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

import psycopg2

from local_services import DATABASE, LEGACY_BODY, LEGACY_KEY, LOOPBACK, s3_client


PROBE_KEY = "qa/service-probe.txt"


def require_fixture():
    if not __debug__:
        raise RuntimeError("Run the smoke check with Python assertions enabled")
    if not os.environ.get("JD_QA_ROOT") or os.environ.get("PGHOST") != LOOPBACK or os.environ.get("PGDATABASE") != DATABASE:
        raise RuntimeError("Run the smoke check through local_services.py")
    if "MINIO_ENDPOINT" in os.environ:
        endpoint = urlsplit(os.environ["MINIO_ENDPOINT"])
        if endpoint.scheme != "http" or endpoint.netloc != f"{LOOPBACK}:{endpoint.port}":
            raise RuntimeError("The smoke check requires a local S3 endpoint")


def postgres_check(stage, legacy):
    connection = psycopg2.connect()
    try:
        with connection, connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), host(inet_server_addr())")
            assert cursor.fetchone() == (DATABASE, LOOPBACK)
            if stage == "write":
                cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
                expected = [("generation_assets",), ("generation_jobs",)] if legacy else []
                assert cursor.fetchall() == expected
                cursor.execute("CREATE TABLE qa_probe (id text PRIMARY KEY, result jsonb NOT NULL)")
                cursor.execute("INSERT INTO qa_probe VALUES ('qa-probe', '{\"ok\":true}')")
                return

            cursor.execute("SELECT result FROM qa_probe WHERE id = 'qa-probe'")
            assert cursor.fetchone() == ({"ok": True},)
            if legacy:
                cursor.execute("SELECT id, status, remote_id, usage FROM generation_jobs ORDER BY id")
                assert cursor.fetchall() == [
                    ("qa-legacy-success", "succeeded", "qa-remote-success", {"images": 1}),
                    ("qa-legacy-uncertain", "uncertain", "qa-remote-uncertain", {}),
                ]
                cursor.execute("SELECT id, job_id, object_key, byte_size FROM generation_assets")
                assert cursor.fetchall() == [("qa-legacy-asset", "qa-legacy-success", "qa/legacy.txt", 23)]
    finally:
        connection.close()


def s3_check(stage, legacy):
    from botocore.exceptions import ClientError

    public = os.environ["MINIO_BUCKET"]
    private = os.environ["JD_QA_PRIVATE_BUCKET"]
    objects = {public: b"synthetic public bytes\n", private: b"synthetic private bytes\n"}
    with closing(s3_client(os.environ)) as s3:
        if stage == "write":
            assert {bucket["Name"] for bucket in s3.list_buckets()["Buckets"]} == set(objects)
            for bucket, body in objects.items():
                expected = {LEGACY_KEY} if legacy and bucket == public else set()
                assert {obj["Key"] for obj in s3.list_objects_v2(Bucket=bucket).get("Contents", [])} == expected
                s3.put_object(Bucket=bucket, Key=PROBE_KEY, Body=body, ContentType="text/plain")
            return

        if legacy:
            with closing(s3.get_object(Bucket=public, Key=LEGACY_KEY)["Body"]) as body:
                assert body.read() == LEGACY_BODY
        for bucket, expected in objects.items():
            with closing(s3.get_object(Bucket=bucket, Key=PROBE_KEY)["Body"]) as body:
                actual = body.read()
            assert actual == expected
            print(f"{bucket}/{PROBE_KEY} SHA-256 {hashlib.sha256(actual).hexdigest()}", flush=True)

    with closing(s3_client(os.environ, signed=False)) as anonymous:
        try:
            response = anonymous.get_object(Bucket=private, Key=PROBE_KEY)
        except ClientError as error:
            assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 403
            print("Anonymous object read returned 403", flush=True)
        else:
            response["Body"].close()
            raise AssertionError("anonymous read unexpectedly succeeded")


def main():
    require_fixture()
    args = sys.argv[1:]
    legacy = "--legacy" in args
    s3_enabled = "MINIO_ENDPOINT" in os.environ
    if args and args[0] in ("write", "read"):
        postgres_check(args[0], legacy)
        if s3_enabled:
            s3_check(args[0], legacy)
        print(f"{args[0]} client PID {os.getpid()} passed", flush=True)
        return

    for stage in ("write", "read"):
        command = [sys.executable, Path(__file__).resolve(), stage, *args]
        subprocess.run(command, check=True, timeout=20)
    services = "PostgreSQL and S3" if s3_enabled else "PostgreSQL"
    print(f"{services} independent-client smoke passed ({'legacy loaded twice' if legacy else 'clean database'})")


if __name__ == "__main__":
    main()
