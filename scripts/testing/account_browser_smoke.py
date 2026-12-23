"""Exercise the built account page and session flow under a local fixture."""

import os
import secrets
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.migrations import migrate


def main():
    origin = "https://accounts.example.test"
    config = {
        "JD_RUNTIME_MODE": "server",
        "JD_PUBLIC_ORIGIN": origin,
        "JD_GENERATION_DATA": os.environ["JD_GENERATION_DATA"],
        "JD_SETUP_CODE": secrets.token_hex(24),
        "JD_HEALTH_TOKEN": secrets.token_hex(24),
        "JD_WORKBENCH_USERNAME": "legacy-admin",
        "JD_WORKBENCH_PASSWORD": "legacy-password",
        "JD_SESSION_TOKEN": "legacy-session",
    }

    web_root = Path("frontend/dist").resolve()
    page = (web_root / "index.html").read_text(encoding="utf-8")
    assert web_root.is_dir() and "/app/assets/" in page
    assert (web_root.parent / "generation.html").is_file()

    with patch.dict(os.environ, config):
        from backend.store import Store
        with Store().database() as connection, connection.cursor() as cursor:
            migrate(cursor)
    with patch.dict(os.environ, config), TestClient(
        create_app(), base_url=origin, headers={"Origin": origin},
    ) as client:
        response = client.get("/app")
        assert response.status_code == 200
        for resource in re.findall(r'src="([^"]+)"|href="([^"]+)"', page):
            address = next(part for part in resource if part)
            if address.startswith("/app/assets/"):
                loaded = client.get(address)
                assert loaded.status_code == 200
        bootstrap = client.get("/api/setup")
        assert bootstrap.status_code == 200 and not bootstrap.json()["initialized"]
        csrf = bootstrap.json()["csrf_token"]
        legacy_access = client.get("/api/session", auth=("legacy-admin", "legacy-password"))
        assert legacy_access.status_code == 401
        owner = client.post("/api/setup", headers={"X-JD-Session": csrf}, json={
            "setup_code": config["JD_SETUP_CODE"], "store_name": "Test Store", "username": "owner",
            "display_name": "Owner", "password": "test-password-000",
        })
        assert owner.status_code == 200
        login = client.post("/api/auth/login", headers={"X-JD-Session": csrf}, json={
            "username": "owner", "password": "test-password-000",
        })
        assert login.status_code == 200 and login.json()["user"]["role"] == "owner"
        assert client.get("/api/auth/session").status_code == 200
        legacy = client.get("/generation")
        assert legacy.status_code == 200, (legacy.status_code, legacy.text)
        print("Built /app page/assets, legacy workbench, old Basic session denial, owner setup and login passed.")


if __name__ == "__main__":
    import re

    main()
