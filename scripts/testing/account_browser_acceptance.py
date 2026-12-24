"""Run the built account UI against an isolated PostgreSQL database over local HTTPS."""

import argparse
import os
from pathlib import Path
import re
import secrets
import shutil
import ssl
import subprocess
import sys
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from backend.migrations import migrate
from backend.store import Store
from scripts.testing.local_services import DATABASE, LOOPBACK, await_ready, local_port, loopback_certificate, service


REPO = Path(__file__).resolve().parents[2]


def require_fixture():
    root = Path(os.environ.get("JD_QA_ROOT", ""))
    if (not __debug__ or not root.is_absolute() or not os.environ.get("JD_QA_PG_CTL")
            or os.environ.get("PGHOST") != LOOPBACK or os.environ.get("PGDATABASE") != DATABASE
            or os.environ.get("JD_GENERATION_DATA") != str(root / "generation")):
        raise RuntimeError("Run under local_services.py with assertions enabled")
    return root


def check_assets(origin):
    from backend.app import create_app

    with TestClient(create_app(), base_url=origin, headers={"Origin": origin}) as client:
        root = client.get("/", follow_redirects=False)
        assert root.status_code == 307 and root.headers["location"] == "/app"
        page = client.get("/app")
        assert page.status_code == 200
        assets = re.findall(r'(?:src|href)="(/app/assets/[^"]+)"', page.text)
        assert assets
        for address in assets:
            assert client.get(address).status_code == 200
        legacy = client.get("/api/session", auth=("legacy-admin", "legacy-password"))
        assert legacy.status_code == 401
    with patch.dict(os.environ, {"JD_RUNTIME_MODE": "local"}):
        local = TestClient(create_app(), base_url="http://127.0.0.1")
        try:
            assert local.get("/").content == next((REPO / "docs").glob("*V1产品原型.html")).read_bytes()
            assert local.get("/generation").status_code == 200
        finally:
            local.close()


def seed_member(member_id):
    with Store().database() as connection, connection.cursor() as cursor:
        cursor.execute("""INSERT INTO account_assignments(store_id,user_id,kind,target_id,completed_at)
            SELECT store_id,id,'todo',gen_random_uuid(),completed_at FROM users
            CROSS JOIN (VALUES (NULL::timestamptz), (now())) AS fixture(completed_at)
            WHERE id=%s RETURNING id,completed_at""", (member_id,))
        rows = cursor.fetchall()
        assert len(rows) == 2
        cursor.execute("""UPDATE sessions SET verified_at=now()-interval '16 minutes'
            WHERE user_id=(SELECT id FROM users WHERE role='owner') AND revoked_at IS NULL""")
    print(next(row[0] for row in rows if row[1] is None))


def check_assignments():
    with Store().database() as connection, connection.cursor() as cursor:
        cursor.execute("""SELECT u.username, a.completed_at IS NOT NULL FROM account_assignments a
            JOIN users u ON a.user_id=u.id ORDER BY a.completed_at NULLS FIRST""")
        assert cursor.fetchall() == [("operator", False), ("operator", True)]


def age_session(session_id, phase):
    with Store().database() as connection, connection.cursor() as cursor:
        if phase == "before":
            cursor.execute("""UPDATE sessions SET last_seen_at=clock_timestamp()-interval '11 hours 59 minutes 30 seconds'
                WHERE id=%s""", (session_id,))
        elif phase == "cross":
            cursor.execute("UPDATE sessions SET last_seen_at=last_seen_at-interval '30 seconds' WHERE id=%s", (session_id,))
        else:
            raise ValueError("Unknown idle test phase")
        assert cursor.rowcount == 1


def run_acceptance(root, browser, projects=False, evidence=None):
    origin = f"https://{LOOPBACK}:{local_port()}"
    env = dict(os.environ, JD_RUNTIME_MODE="server", JD_PUBLIC_ORIGIN=origin,
               JD_SETUP_CODE=secrets.token_hex(24), JD_HEALTH_TOKEN=secrets.token_hex(24),
               JD_WORKBENCH_USERNAME="legacy-admin", JD_WORKBENCH_PASSWORD="legacy-password",
               JD_SESSION_TOKEN="legacy-session")
    with Store().database() as connection, connection.cursor() as cursor:
        migrate(cursor)
    with patch.dict(os.environ, env):
        check_assets(origin)

    node = shutil.which("node")
    if not node:
        raise RuntimeError("Browser acceptance requires node on PATH")
    cert, key = loopback_certificate(root, env)
    web = [sys.executable, "-B", "-m", "uvicorn", "backend.app:app", "--host", LOOPBACK,
           "--port", origin.rsplit(":", 1)[1], "--ssl-keyfile", key, "--ssl-certfile", cert, "--no-access-log"]
    with httpx.Client(base_url=origin, verify=ssl.create_default_context(cafile=str(cert)), timeout=1) as client:
        def ready():
            try:
                return client.get("/api/health").status_code == 200
            except httpx.TransportError:
                return False

        with service(web, env, root / "account-web.log", cwd=REPO) as process:
            await_ready(process, "Account Web", ready)
            script = "projects_browser_acceptance.cjs" if projects else "account_browser_acceptance.cjs"
            subprocess.run([node, REPO / "scripts/testing" / script, origin, browser, sys.executable,
                            evidence or ""], env=env, cwd=REPO, timeout=150, check=True)
    if projects:
        return
    check_assignments()
    print("Built assets, server and local roots, browser account lifecycle, and assignment history passed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--browser", type=Path, help="path to an installed Chrome or Edge executable")
    mode.add_argument("--seed-member", help=argparse.SUPPRESS)
    mode.add_argument("--age-session", nargs=2, help=argparse.SUPPRESS)
    parser.add_argument("--projects", action="store_true")
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    root = require_fixture()
    if args.seed_member:
        seed_member(args.seed_member)
    elif args.age_session:
        age_session(*args.age_session)
    else:
        if args.evidence:
            args.evidence = args.evidence.resolve()
            if args.evidence.is_relative_to(REPO):
                parser.error("Please keep screenshots outside the repository")
            args.evidence.mkdir(parents=True, exist_ok=True)
        run_acceptance(root, args.browser.resolve(strict=True), args.projects, args.evidence)


if __name__ == "__main__":
    main()
