"""Verify the Web unit's command and Nginx template on loopback."""

import argparse
from configparser import ConfigParser
from contextlib import closing
from http.client import HTTPConnection, HTTPSConnection
import os
from pathlib import Path
import shlex
import ssl
import sys

from scripts.testing.local_services import LOOPBACK, await_ready, checked_run, local_port, service


ROOT = Path(__file__).resolve().parents[2]
SITE = "localhost"


def credentials(root, openssl, env):
    config = root / "openssl.cnf"
    config.write_text("[req]\ndistinguished_name = fixture_dn\n[fixture_dn]\n", encoding="ascii")
    cert, key = root / "cert.pem", root / "key.pem"
    checked_run([
        openssl, "req", "-config", config, "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", f"/CN={SITE}", "-addext", f"subjectAltName=DNS:{SITE}", "-out", cert, "-keyout", key,
    ], env)
    return cert, key


def response(connection, route):
    with closing(connection):
        connection.request("GET", route)
        reply = connection.getresponse()
        reply.read()
        return reply.status, reply.headers


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nginx", required=True, type=Path)
    parser.add_argument("--openssl", required=True, type=Path)
    args = parser.parse_args()
    if not __debug__ or not os.environ.get("JD_QA_ROOT") or os.environ.get("PGHOST") != LOOPBACK:
        parser.error("run through local_services.py with assertions enabled")

    root = Path(os.environ["JD_QA_ROOT"]) / "nginx"
    (root / "logs").mkdir(parents=True)
    (root / "temp").mkdir()
    tls_port, http_port, web_port = local_port(), local_port(), local_port()
    origin = f"https://{SITE}:{tls_port}"
    env = dict(os.environ, JD_RUNTIME_MODE="server", JD_PUBLIC_ORIGIN=origin, JD_HEALTH_TOKEN="proxy-fixture-token")
    cert, key = credentials(root, args.openssl.resolve(), env)
    tls_context = ssl.create_default_context(cafile=str(cert))

    unit = ConfigParser(interpolation=None)
    unit.read(ROOT / "deploy/jd-visual-web.service", encoding="utf-8")
    web = unit["Service"]
    _, flag, deployed_index = shlex.split(web["ExecStartPre"])
    build_index = ROOT / Path(deployed_index).relative_to(web["WorkingDirectory"])
    assert flag == "-s" and build_index.stat().st_size
    _, *web_command = shlex.split(web["ExecStart"])
    assert web_command[web_command.index("--host") + 1] == LOOPBACK
    web_command[web_command.index("--port") + 1] = str(web_port)

    template = (ROOT / "deploy/nginx.conf.example").read_text(encoding="utf-8")
    template = (template.replace("listen 80;", f"listen {LOOPBACK}:{http_port};")
                .replace("listen 443 ssl;", f"listen {LOOPBACK}:{tls_port} ssl;")
                .replace("visual.example.invalid", SITE)
                .replace("127.0.0.1:8765", f"{LOOPBACK}:{web_port}")
                .replace("/etc/ssl/jd-visual/fullchain.pem", f'"{cert.as_posix()}"')
                .replace("/etc/ssl/jd-visual/privkey.pem", f'"{key.as_posix()}"'))
    config = root / "nginx.conf"
    config.write_text(f"events {{}}\nhttp {{\n{template}}}\n", encoding="utf-8")
    nginx = [args.nginx.resolve(), "-p", root, "-c", config]
    checked_run([*nginx, "-t"], env)

    def http():
        return HTTPConnection(LOOPBACK, http_port, timeout=2)

    def https():
        return HTTPSConnection(SITE, tls_port, context=tls_context, timeout=3)

    def listening():
        try:
            return response(http(), "/app?fixture=1")[0] == 308
        except OSError:
            return False

    with (
        service([sys.executable, *web_command], env, root / "web.log", cwd=ROOT),
        service([*nginx, "-g", "daemon off;"], env, root / "nginx.log", stop=[*nginx, "-s", "stop"]) as proxy,
    ):
        await_ready(proxy, "Nginx", listening)
        status, headers = response(http(), "/app?fixture=1")
        assert status == 308 and headers["Location"] == f"https://{SITE}/app?fixture=1"
        # A redirect can work before the separate Web process is ready.
        await_ready(proxy, "Web through Nginx", lambda: response(https(), "/api/health")[0] == 200)
        status, headers = response(https(), "/api/health/")
        assert status == 307 and headers["Location"] == f"{origin}/api/health"
        assert response(https(), "/api/models?refresh=true")[0] == 401
        checked_run([sys.executable, ROOT / "deploy/verify_frontend.py", origin, "--ca-file", cert], env)
    print("Web unit command, Nginx TLS and redirect, model route, account HTML and Vite assets passed.")


if __name__ == "__main__":
    main()
