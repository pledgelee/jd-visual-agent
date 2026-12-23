"""Run the local generation workbench with the existing middleware tunnel."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser


ROOT = Path(__file__).resolve().parent.parent
PROFILE = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "JDVisualV1"


def open_workbench_when_ready(base_url: str, stop: threading.Event, timeout: float = 60):
    deadline = time.monotonic() + timeout
    while not stop.is_set() and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(base_url + "/api/health", timeout=1) as response:
                health = json.load(response)
            if health.get("service") == "jd-visual-generation" and health.get("status") == "ok":
                webbrowser.open(base_url + "/generation", new=2)
                return
        except (OSError, ValueError):
            pass
        stop.wait(0.5)
    if not stop.is_set():
        print("生图服务尚未就绪，请查看本窗口的启动信息。", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open-browser", action="store_true", help="Open the workbench after the health check succeeds")
    arguments = parser.parse_args()
    python = ROOT / ".venv/Scripts/python.exe"
    if not python.is_file():
        raise SystemExit("Missing .venv. Install requirements.txt in the project virtual environment first.")
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(ROOT)
    environment["PYTHONUTF8"] = "1"
    if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        command = [str(python), "-B", str(Path(__file__).resolve()), "--port", str(arguments.port)]
        if arguments.open_browser:
            command.append("--open-browser")
        raise SystemExit(subprocess.run(command, cwd=ROOT, env=environment).returncode)
    sys.path.insert(0, str(ROOT))
    # 应用依赖从独立虚拟环境加载，隧道依赖继续使用现有运维目录。
    import botocore.session
    import httpx
    import psycopg2
    import paramiko
    import uvicorn
    from fastapi import FastAPI
    from PIL import Image
    from ops.migrate_generation import main as migrate_generation
    previous_path = list(sys.path)
    import jd_visual_access
    sys.path[:] = previous_path
    with jd_visual_access.forward(False) as (_, ports):
        os.environ.update(jd_visual_access.environment(ports))
        os.environ["JD_RUNTIME_MODE"] = "local"
        if migrate_generation():
            raise SystemExit(1)
        stop = threading.Event()
        if arguments.open_browser:
            threading.Thread(target=open_workbench_when_ready, args=(f"http://127.0.0.1:{arguments.port}", stop), daemon=True).start()
        try:
            uvicorn.run("backend.app:app", host="127.0.0.1", port=arguments.port)
        finally:
            stop.set()


if __name__ == "__main__":
    main()
