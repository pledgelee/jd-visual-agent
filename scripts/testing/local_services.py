"""Run a command with a fresh loopback-only integration environment on Windows."""

import argparse
from contextlib import closing, contextmanager, nullcontext
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time


LOOPBACK = "127.0.0.1"
DATABASE = "jd_visual_qa"
MIGRATION_ROLE = "jd_visual_migration"
RUNTIME_ROLE = "jd_visual_runtime"
RECOVERY_ROLE = "jd_visual_recovery"
HERE = Path(__file__).resolve().parent
LEGACY_KEY = "qa/legacy.txt"
LEGACY_BODY = b"synthetic legacy asset\n"


def local_port():
    with socket.socket() as listener:
        listener.bind((LOOPBACK, 0))
        return listener.getsockname()[1]


def isolated_environment(root):
    # Allow only OS settings needed by local subprocesses. In particular, do not
    # inherit application, PostgreSQL, AWS, proxy, or provider configuration.
    os_settings = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC")
    env = {key: os.environ[key] for key in os_settings if key in os.environ}
    for name in ("profile", "local", "roaming", "tmp"):
        (root / name).mkdir()
    providers = root / "providers.toml"
    providers.write_text(
        '[[providers]]\n'
        'id = "isolated-qa"\n'
        'name = "Isolated QA"\n'
        'base_url = "https://127.0.0.1:1"\n'
        'adapter = "openai_images"\n'
        'api_key_env = "JD_ISOLATED_QA_KEY"\n'
        'discover = false\n',
        encoding="utf-8",
    )
    aws_config = root / "aws-config"
    aws_config.write_text("[default]\nregion = us-east-1\n", encoding="ascii")
    env.update(
        USERPROFILE=str(root / "profile"),
        LOCALAPPDATA=str(root / "local"),
        APPDATA=str(root / "roaming"),
        TEMP=str(root / "tmp"),
        TMP=str(root / "tmp"),
        PYTHONUTF8="1",
        PYTHONPATH=str(HERE.parents[1]),
        PYTHONDONTWRITEBYTECODE="1",
        JD_QA_ROOT=str(root),
        JD_GENERATION_DATA=str(root / "generation"),
        JD_PROVIDER_CONFIG=str(providers),
        JD_ISOLATED_QA_KEY="local-test-placeholder",
        AWS_CONFIG_FILE=str(aws_config),
        AWS_SHARED_CREDENTIALS_FILE=str(root / "aws-credentials"),
        AWS_EC2_METADATA_DISABLED="true",
        PGHOST=LOOPBACK,
        PGPORT=str(local_port()),
        PGUSER=DATABASE,
        PGPASSWORD=secrets.token_hex(24),
        PGDATABASE=DATABASE,
        PGSSLMODE="disable",
        PGCONNECT_TIMEOUT="2",
    )
    return env


def checked_run(command, env, *, timeout=30):
    result = subprocess.run(
        command, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise RuntimeError(f"{Path(command[0]).name} exited {result.returncode}\n{result.stdout}{result.stderr}")


def loopback_certificate(root, env):
    openssl = shutil.which("openssl", path=env.get("PATH"))
    if not openssl:
        raise RuntimeError("Loopback HTTPS requires openssl on PATH")
    cert, key, config = root / "loopback.crt", root / "loopback.key", root / "openssl.cnf"
    config.write_text("[req]\ndistinguished_name = fixture_subject\n[fixture_subject]\n", encoding="ascii")
    checked_run([openssl, "req", "-config", config, "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", f"/CN={LOOPBACK}", "-addext", f"subjectAltName=IP:{LOOPBACK}",
                 "-keyout", key, "-out", cert], env)
    return cert, key


@contextmanager
def service(command, env, log, stop=None, *, cwd=None):
    with log.open("wb") as output:
        process = subprocess.Popen(
            command, cwd=cwd or log.parent, env=env, stdin=subprocess.DEVNULL,
            stdout=output, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            yield process
        finally:
            if process.poll() is None:
                try:
                    if stop is None:
                        process.terminate()
                        process.wait(timeout=15)
                    else:
                        checked_run(stop, env, timeout=15)
                        # Give PostgreSQL time to finish its shutdown checkpoint.
                        exit_code = process.wait(timeout=60)
                        if exit_code:
                            raise RuntimeError(f"{Path(command[0]).name} exited {exit_code} during shutdown")
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)


def await_ready(process, name, probe):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{name} exited during startup ({process.returncode})")
        if probe():
            return
        time.sleep(0.2)
    raise RuntimeError(f"{name} did not become ready within 30 seconds")


def deployment_role_environment(env):
    """Provision logins using the disposable cluster's bootstrap role."""
    import psycopg2
    from psycopg2 import sql

    passwords = {role: secrets.token_hex(24) for role in (MIGRATION_ROLE, RUNTIME_ROLE, RECOVERY_ROLE)}
    with closing(psycopg2.connect(
        host=env["PGHOST"], port=env["PGPORT"], dbname=DATABASE,
        user=env["PGUSER"], password=env["PGPASSWORD"], sslmode=env["PGSSLMODE"],
    )) as connection, connection, connection.cursor() as cursor:
        for role, password in passwords.items():
            cursor.execute(sql.SQL("""
                CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %s
            """).format(sql.Identifier(role)), (password,))
            cursor.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} SET search_path TO public, pg_temp")
                           .format(sql.Identifier(role), sql.Identifier(DATABASE)))
        cursor.execute(f"REVOKE ALL ON DATABASE {DATABASE} FROM PUBLIC")
        cursor.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        cursor.execute(f"GRANT CONNECT ON DATABASE {DATABASE} TO {MIGRATION_ROLE}, {RUNTIME_ROLE}, {RECOVERY_ROLE}")
        cursor.execute(f"GRANT USAGE, CREATE ON SCHEMA public TO {MIGRATION_ROLE}")
        cursor.execute(f"GRANT USAGE ON SCHEMA public TO {RUNTIME_ROLE}, {RECOVERY_ROLE}")
    return dict(
        env, PGUSER=RUNTIME_ROLE, PGPASSWORD=passwords[RUNTIME_ROLE],
        JD_QA_MIGRATION_PASSWORD=passwords[MIGRATION_ROLE],
        JD_QA_RECOVERY_PASSWORD=passwords[RECOVERY_ROLE],
    )


@contextmanager
def postgres(pg_bin, root, env, legacy, deployment_roles):
    data = root / "postgres"
    password_file = root / "initdb-password"
    password_file.write_text(env["PGPASSWORD"] + "\n", encoding="ascii")
    try:
        checked_run([
            pg_bin / "initdb.exe", "-D", data, "--no-locale", "--encoding=UTF8",
            "--auth=scram-sha-256", "--username", env["PGUSER"], "--pwfile", password_file,
        ], env, timeout=60)
    finally:
        password_file.unlink()

    psql = pg_bin / "psql.exe"
    command = [pg_bin / "postgres.exe", "-D", data, "-h", LOOPBACK, "-p", env["PGPORT"]]
    stop = [pg_bin / "pg_ctl.exe", "-D", data, "-m", "fast", "-W", "stop"]

    def accepting_connections():
        result = subprocess.run(
            [pg_bin / "pg_isready.exe", "-q", "-d", "postgres", "-t", "1"], env=env,
            stdin=subprocess.DEVNULL, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return result.returncode == 0

    with service(command, env, root / "postgres.log", stop) as process:
        await_ready(process, "PostgreSQL", accepting_connections)
        checked_run([psql, "-X", "-d", "postgres", "-c", f"CREATE DATABASE {DATABASE}"], env)
        child_env = deployment_role_environment(env) if deployment_roles else env
        if legacy:
            seed_env = env
            if deployment_roles:
                seed_env = dict(child_env, PGUSER=MIGRATION_ROLE, PGPASSWORD=child_env["JD_QA_MIGRATION_PASSWORD"])
            for _ in range(2):
                checked_run([psql, "-X", "-v", "ON_ERROR_STOP=1", "-f", HERE / "legacy_generation.sql"], seed_env)
        child_env["JD_QA_PG_CTL"] = str(pg_bin / "pg_ctl.exe")
        print(f"PostgreSQL ready on {LOOPBACK}:{env['PGPORT']} (PID {process.pid})", flush=True)
        yield child_env


def s3_client(env, *, signed=True):
    from botocore import UNSIGNED
    from botocore.config import Config
    from botocore.session import get_session

    session = get_session()
    session.set_config_variable("config_file", env["AWS_CONFIG_FILE"])
    session.set_config_variable("credentials_file", env["AWS_SHARED_CREDENTIALS_FILE"])
    session.set_config_variable("profile", "default")
    session.set_config_variable("data_path", "")
    return session.create_client(
        "s3", endpoint_url=env["MINIO_ENDPOINT"], region_name=env["MINIO_REGION"],
        aws_access_key_id=env["MINIO_ACCESS_KEY"], aws_secret_access_key=env["MINIO_SECRET_KEY"],
        config=Config(
            signature_version="s3v4" if signed else UNSIGNED, proxies={},
            s3={"addressing_style": "path"}, connect_timeout=1, read_timeout=3, retries={"total_max_attempts": 1},
        ),
    )


@contextmanager
def object_storage(java, jar, root, env, legacy):
    from botocore.exceptions import (
        BotoCoreError, ClientError, ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError,
    )

    port = local_port()
    env.update(
        MINIO_ENDPOINT=f"http://{LOOPBACK}:{port}",
        MINIO_SECURE="false",
        MINIO_REGION="us-east-1",
        MINIO_ACCESS_KEY=secrets.token_hex(12),
        MINIO_SECRET_KEY=secrets.token_hex(24),
        MINIO_BUCKET="qa-public",
        JD_QA_PRIVATE_BUCKET="qa-private",
    )
    data = root / "s3"
    data.mkdir()
    # Java properties accept ASCII with Unicode escapes and forward slashes on Windows.
    directory = json.dumps(data.as_posix())[1:-1]
    properties = root / "s3proxy.properties"
    properties.write_text(
        f's3proxy.endpoint={env["MINIO_ENDPOINT"]}\n'
        's3proxy.authorization=aws-v4\n'
        f's3proxy.identity={env["MINIO_ACCESS_KEY"]}\n'
        f's3proxy.credential={env["MINIO_SECRET_KEY"]}\n'
        'jclouds.provider=filesystem\n'
        f'jclouds.filesystem.basedir={directory}\n',
        encoding="ascii",
    )
    command = [
        java, f"-Duser.home={env['USERPROFILE']}", f"-Djava.io.tmpdir={env['TMP']}",
        "-jar", jar, "--properties", properties,
    ]
    try:
        client = s3_client(env)
    except BotoCoreError as error:
        raise RuntimeError(f"S3 client setup failed: {error}") from error
    with closing(client) as s3, service(command, env, root / "s3proxy.log") as process:
        def accepting_requests():
            try:
                s3.list_buckets()
            except (ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError):
                return False
            return True

        try:
            await_ready(process, "S3Proxy", accepting_requests)
            for bucket in (env["MINIO_BUCKET"], env["JD_QA_PRIVATE_BUCKET"]):
                s3.create_bucket(Bucket=bucket)
            if legacy:
                s3.put_object(Bucket=env["MINIO_BUCKET"], Key=LEGACY_KEY, Body=LEGACY_BODY, ContentType="text/plain")
        except (BotoCoreError, ClientError) as error:
            raise RuntimeError(f"S3Proxy setup failed: {error}") from error
        env["JD_QA_S3_PID"] = str(process.pid)
        print(f"S3Proxy ready on {LOOPBACK}:{port} (PID {process.pid})", flush=True)
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", required=True, type=Path, help="directory containing PostgreSQL executables")
    parser.add_argument("--s3-jar", type=Path, help="S3Proxy jar-with-dependencies. Omit for PostgreSQL only")
    parser.add_argument("--java", type=Path, help="java.exe for S3Proxy (defaults to java on PATH)")
    parser.add_argument("--legacy", action="store_true", help="load the synthetic pre-migration schema twice")
    parser.add_argument("--deployment-roles", action="store_true",
                        help="run child commands as the runtime role and provision separate migration and recovery roles")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="command to run after --")
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("a child command is required")
    if os.name != "nt":
        parser.error("this fixture expects Windows executables")
    pg_bin = args.pg_bin.resolve()
    for name in ("initdb.exe", "postgres.exe", "pg_ctl.exe", "pg_isready.exe", "psql.exe"):
        if not (pg_bin / name).is_file():
            parser.error(f"PostgreSQL executable missing: {pg_bin / name}")
    jar = java = None
    if args.s3_jar:
        jar = args.s3_jar.resolve()
        if not jar.is_file():
            parser.error(f"S3Proxy jar missing: {jar}")
        java = str(args.java.resolve()) if args.java else shutil.which("java")
        if not java or not Path(java).is_file():
            parser.error("java.exe is required with --s3-jar")

    with tempfile.TemporaryDirectory(prefix="jd-visual-qa-") as directory:
        root = Path(directory)
        try:
            env = isolated_environment(root)
            s3 = object_storage(java, jar, root, env, args.legacy) if jar else nullcontext()
            with postgres(pg_bin, root, env, args.legacy, args.deployment_roles) as child_env, s3:
                return subprocess.run(command, env=env | child_env).returncode
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            print(error, file=sys.stderr)
            for log in root.glob("*.log"):
                print(f"--- {log.name} ---\n{log.read_text(encoding='utf-8', errors='replace')[-4000:]}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    sys.exit(main())
