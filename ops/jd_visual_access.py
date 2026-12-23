"""Windows access helper for the JD Visual V1 middleware. No application code."""
import base64
import contextlib
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import select
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time

HOME = Path(os.environ["LOCALAPPDATA"]) / "JDVisualV1"
sys.path.insert(0, str(HOME / "lib"))
import paramiko
import win32crypt

LOCAL = "127.0.0.1"
PORTS = (25432, 29000, 29001)
FINGERPRINT = "hsTscOyKp/qsvG+6cZo1SKRL5yGXt0KzhZMJYQU8ny0"
BUCKET = "jd-visual-v1"


def connection_profile():
    """Keep deployment-specific identifiers in the current user's profile."""
    try:
        settings = json.loads((HOME / "middleware.json").read_text(encoding="utf-8-sig"))
        for field in ("host", "ssh_user", "pg_user", "minio_access_key"):
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", settings[field]):
                raise ValueError(field)
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("Check JDVisualV1/middleware.json against config/middleware.example.json.") from None
    return settings


def setup():
    """Import the three application credentials from a trusted administrator."""
    if not sys.stdin.isatty():
        raise SystemExit("Run setup in an interactive console.")
    HOME.mkdir(parents=True, exist_ok=True)
    settings = connection_profile()
    with socket.create_connection((settings["host"], 22), timeout=10) as sock:
        with paramiko.Transport(sock) as transport:
            transport.start_client(timeout=12)
            key = transport.get_remote_server_key()
            digest = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")
            if key.get_name() != "ssh-ed25519" or digest != FINGERPRINT:
                raise SystemExit("Unexpected SSH host key. Check with the administrator.")
    encoded = {}
    for name, label in [("tunnel", "SSH " + settings["ssh_user"]),
                        ("pg_app", "PostgreSQL " + settings["pg_user"]),
                        ("minio_app", "MinIO " + settings["minio_access_key"])]:
        pw = getpass.getpass(label + " (empty to abort): ")
        if not pw:
            raise SystemExit("No changes made.")
        encoded[name] = win32crypt.CryptProtectData(pw.encode("utf-8"), "JDVisualV1 "+name,
                                                    None, None, None, 1)
    if any(HOME.glob("*.dpapi")) and input("Replace existing local credentials? [y/N] ") != "y":
        raise SystemExit("Local credentials unchanged.")
    for name, blob in encoded.items():
        (HOME / (name + ".dpapi")).write_bytes(blob)
    (HOME / "known_hosts").write_text(f"{settings['host']} ssh-ed25519 {key.get_base64()}\n", encoding="ascii")
    print("Local profile saved. Use check to verify access.")


def secret(name):
    blob = (HOME / (name + ".dpapi")).read_bytes()
    return win32crypt.CryptUnprotectData(blob, None, None, None, 0)[1].decode("utf-8")


def verify_host():
    # OpenSSH accepts any matching entry. Require exactly the single pinned key.
    lines = (HOME / "known_hosts").read_text(encoding="ascii").splitlines()
    fields = lines[0].split() if len(lines) == 1 else []
    if len(fields) != 3 or fields[:2] != [connection_profile()["host"], "ssh-ed25519"]:
        raise RuntimeError("Unexpected project known_hosts. Check with the server owner.")
    key = base64.b64decode(fields[2], validate=True)
    fp = base64.b64encode(hashlib.sha256(key).digest()).decode().rstrip("=")
    if fp != FINGERPRINT:
        raise RuntimeError("Host key changed. Verify it with the server owner first.")


def connect():
    verify_host()
    settings = connection_profile()
    client = paramiko.SSHClient()
    client.load_host_keys(str(HOME / "known_hosts"))
    client.connect(settings["host"], port=22, username=settings["ssh_user"], password=secret("tunnel"),
                   timeout=12, auth_timeout=12, banner_timeout=12,
                   look_for_keys=False, allow_agent=False)
    client.get_transport().set_keepalive(25)
    return client


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            transport = self.server.ssh.get_transport()
            if not transport or not transport.is_active():
                return
            channel = transport.open_channel("direct-tcpip", (LOCAL, self.server.target),
                                             self.client_address, timeout=12)
            with channel:
                while True:
                    ready, _, _ = select.select([self.request, channel], [], [], 30)
                    if self.request in ready:
                        data = self.request.recv(65536)
                        if not data:
                            break
                        channel.sendall(data)
                    if channel in ready:
                        data = channel.recv(65536)
                        if not data:
                            break
                        self.request.sendall(data)
        except (OSError, EOFError, paramiko.SSHException):
            return


class Forward(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


@contextlib.contextmanager
def forward(fixed):
    servers = []
    threads = []
    client = None
    try:
        for port in PORTS:
            server = Forward((LOCAL, port if fixed else 0), Handler)
            server.target = port
            servers.append(server)
        client = connect()
        for s in servers:
            s.ssh = client
            th = threading.Thread(target=s.serve_forever, args=(0.1,), daemon=True)
            th.start()
            threads.append(th)
        yield client, [s.server_address[1] for s in servers]
    finally:
        for s, th in zip(servers, threads):
            s.shutdown()
            th.join()
        for s in servers:
            s.server_close()
        if client:
            client.close()


def environment(ports):
    settings = connection_profile()
    return dict(PGHOST=LOCAL, PGPORT=str(ports[0]), PGUSER=settings["pg_user"], PGDATABASE="jd_visual",
                PGPASSWORD=secret("pg_app"), MINIO_ENDPOINT=f"{LOCAL}:{ports[1]}",
                MINIO_SECURE="false", MINIO_REGION="us-east-1", MINIO_BUCKET=BUCKET,
                MINIO_ACCESS_KEY=settings["minio_access_key"], MINIO_SECRET_KEY=secret("minio_app"))


def check(ports, write=False):
    import psycopg2
    import botocore.session
    from botocore.config import Config
    import urllib.request
    import uuid
    env = environment(ports)
    db = psycopg2.connect(host=LOCAL, port=ports[0], user=env["PGUSER"], dbname="jd_visual",
                          password=env["PGPASSWORD"], connect_timeout=8, sslmode="disable")
    try:
        with db.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_user, current_setting('server_version')")
            print("PostgreSQL:", *cursor.fetchone())
            if write:
                cursor.execute("CREATE TEMP TABLE jd_connection_test (n integer)")
                cursor.execute("INSERT INTO jd_connection_test VALUES (42)")
                cursor.execute("SELECT n FROM jd_connection_test")
                if cursor.fetchone() != (42,):
                    raise RuntimeError("PostgreSQL readback failed")
                print("PostgreSQL temporary write/read OK")
    finally:
        db.rollback()
        db.close()
    s3 = botocore.session.get_session().create_client(
        "s3", region_name=env["MINIO_REGION"], endpoint_url="http://" + env["MINIO_ENDPOINT"],
        aws_access_key_id=env["MINIO_ACCESS_KEY"], aws_secret_access_key=env["MINIO_SECRET_KEY"],
        config=Config(signature_version="s3v4", proxies={}, s3={"addressing_style": "path"},
                      connect_timeout=8, read_timeout=12, retries={"max_attempts": 1}))
    s3.list_objects_v2(Bucket=BUCKET, MaxKeys=1)
    print("MinIO:", BUCKET, "list OK")
    if write:
        key = "_check/" + uuid.uuid4().hex
        body = os.urandom(128)
        s3.put_object(Bucket=BUCKET, Key=key, Body=body)
        try:
            if s3.get_object(Bucket=BUCKET, Key=key)["Body"].read() != body:
                raise RuntimeError("S3 readback failed")
        finally:
            s3.delete_object(Bucket=BUCKET, Key=key)
        if s3.list_objects_v2(Bucket=BUCKET, Prefix=key)["KeyCount"] != 0:
            raise RuntimeError("S3 test cleanup failed")
        print("MinIO temporary upload/read/delete OK")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://{LOCAL}:{ports[2]}/", timeout=12) as resp:
        print("MinIO Console:", resp.status)


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "check"
    if command == "tunnel-target":
        settings = connection_profile()
        print(f"{settings['ssh_user']}@{settings['host']}")
        return
    if command == "verify-host":
        try:
            verify_host()
        except FileNotFoundError:
            raise SystemExit("Missing project known_hosts. Check the Windows user and setup.")
        except (ValueError, RuntimeError) as error:
            raise SystemExit(str(error))
        return
    if command == "check-ports":
        for port in reversed(PORTS):
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                try:
                    probe.bind((LOCAL, port))
                except OSError:
                    raise SystemExit(f"Port {port} is in use or unavailable. "
                                     "Check whether a tunnel is already open.")
        if not (HOME / "tunnel.dpapi").is_file():
            raise SystemExit("Missing SSH profile. Check the Windows user and project setup.")
        return
    if command == "ssh-askpass":
        # Only the OpenSSH password prompt uses this pipe, never a terminal or file.
        if (os.environ.get("SSH_ASKPASS") != r".\jd_askpass.cmd"
                or os.environ.get("SSH_ASKPASS_REQUIRE") != "force"
                or not stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)):
            return 2
        sys.stdout.buffer.write(secret("tunnel").encode("utf-8") + b"\n")
        return
    if command == "setup":
        return setup()
    if command == "credentials":
        show_credentials()
        return
    if command not in ("tunnel", "check", "test", "run"):
        raise SystemExit("Use setup, tunnel, credentials, check, test or run <program> [args...]")
    if command == "run" and not sys.argv[2:]:
        raise SystemExit("run requires a trusted program and its arguments")
    with forward(command == "tunnel") as (client, ports):
        if command == "run":
            return subprocess.run(sys.argv[2:], env={**os.environ, **environment(ports)}).returncode
        check(ports, command == "test")
        if command == "tunnel":
            print("PostgreSQL 127.0.0.1:25432 | S3 http://127.0.0.1:29000")
            print("MinIO Console http://127.0.0.1:29001/ | Keep this window open. Ctrl+C to close.", flush=True)
            while client.get_transport().is_active():
                time.sleep(1)
            raise SystemExit("SSH disconnected. Reopen this tunnel to reconnect.")


def show_credentials():
    import tkinter as tk
    from tkinter import ttk
    win = tk.Tk()
    win.title("京东新品视觉智能体 · 本机凭据")
    frame = ttk.Frame(win, padding=18)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="仅供本人查看 · 密码默认隐藏 · 窗口 90 秒后关闭").pack(anchor="w")
    settings = connection_profile()
    for name, label in [("pg_app", f"PostgreSQL   {settings['pg_user']}   /   jd_visual"),
                        ("minio_app", f"MinIO   {settings['minio_access_key']}   /   {BUCKET}"),
                        ("tunnel", f"SSH 隧道   {settings['ssh_user']}   /   仅限端口转发")]:
        ttk.Label(frame, text=label).pack(anchor="w", pady=(15, 4))
        row = ttk.Frame(frame)
        row.pack(fill="x")
        field = ttk.Entry(row, show="*", width=55, font=("Consolas", 11))
        field.insert(0, secret(name))
        field.configure(state="readonly")
        field.pack(side="left", fill="x", expand=True)
        def toggle(f=field):
            f.configure(show="" if f.cget("show") else "*")
        ttk.Button(row, text="显示 / 隐藏", command=toggle).pack(side="right", padx=6)
    ttk.Button(frame, text="关闭", command=win.destroy).pack(anchor="e", pady=(18, 0))
    win.after(90000, win.destroy)
    win.mainloop()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Tunnel closed")
