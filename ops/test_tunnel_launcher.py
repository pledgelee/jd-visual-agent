"""Offline Windows tests. No real service or saved credentials are used."""
import os
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(os.name == "nt", "Windows launcher")
class TunnelLauncherTests(unittest.TestCase):
    def test_connection_target_uses_only_validated_local_settings(self):
        helper = Path(__file__).with_name("jd_visual_access.py")
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "JDVisualV1"
            profile.mkdir()
            settings = {"host": "host.invalid", "ssh_user": "demo", "pg_user": "sample",
                        "minio_access_key": "test-key"}
            for name in ("host.invalid", "wrong address", "-invalid", "host&other"):
                with self.subTest(host=name):
                    settings["host"] = name
                    (profile / "middleware.json").write_text(json.dumps(settings), encoding="utf-8")
                    result = subprocess.run(
                        [sys.executable, "-B", helper, "tunnel-target"],
                        env={**os.environ, "LOCALAPPDATA": tmp}, capture_output=True, timeout=10,
                    )
                    if name == "host.invalid":
                        self.assertEqual(result.returncode, 0)
                        self.assertEqual(result.stdout.strip(), b"demo@host.invalid")
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(result.stdout)

    def launch(self, codes, preflight=0):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "测试 ops"
            root.mkdir()
            shutil.copyfile(Path(__file__).with_name("连接中间件.cmd"), root / "connect.cmd")
            # Exercise the production batch logic with disposable helpers instead
            # of running the actual SSH client or opening the user's profile.
            (root / "jd_askpass.cmd").write_text("", encoding="ascii")
            (root / "jd_visual_access.py").write_text(
                "import sys\n"
                "if sys.argv[1:] == ['check-ports']: sys.exit(0)\n"
                "if sys.argv[1:] == ['tunnel-target']: print('demo@host.invalid'); sys.exit(0)\n"
                f"sys.exit({preflight} if sys.argv[1:] == ['verify-host'] else 2)\n"
            )
            fake_ssh = root / "fake_ssh.cmd"
            fake_ssh.write_text(
                "@echo off\n"
                "echo %* >> attempts\n" +
                "".join(f'if not exist attempt{i} (type nul >attempt{i} & exit /b {code})\n'
                        for i, code in enumerate(codes)) +
                "exit /b 98\n", encoding="ascii")
            launcher = root / "connect.cmd"
            source = launcher.read_text(encoding="ascii")
            ssh = r'"%SystemRoot%\System32\OpenSSH\ssh.exe"'
            self.assertIn(ssh, source, "Do not let a test launch a real SSH client")
            launcher.write_text(source.replace(ssh, "call fake_ssh.cmd"), encoding="ascii")
            result = subprocess.run(
                [os.environ["COMSPEC"], "/d", "/c", "connect.cmd"],
                cwd=root, env={**os.environ, "LOCALAPPDATA": tmp},
                input=b"\r\n", capture_output=True, timeout=30,
            )
            attempts = root / "attempts"
            lines = attempts.read_text().splitlines() if attempts.exists() else []
            for line in lines:
                self.assertIn("-N", line)
                self.assertIn("StrictHostKeyChecking=yes", line)
                self.assertIn("ExitOnForwardFailure=yes", line)
                self.assertIn("demo@host.invalid", line)
                for port in [25432, 29000, 29001]:
                    self.assertIn(f"-L 127.0.0.1:{port}:127.0.0.1:{port}", line)
            return len(lines), result.returncode

    def test_recovers_after_unexpected_process_exit_then_stays_closed(self):
        self.assertEqual(self.launch([255, 0]), (2, 0))

    def test_windows_process_termination_recovers(self):
        self.assertEqual(self.launch([-1, 0]), (2, 0))

    def test_permanent_failure_stops_after_three_retries(self):
        self.assertEqual(self.launch([255] * 4), (4, 255))

    def test_preflight_failure_does_not_start_ssh(self):
        self.assertEqual(self.launch([0], preflight=2), (0, 2))

    def test_normal_stop_does_not_reconnect(self):
        self.assertEqual(self.launch([0]), (1, 0))

    def test_host_file_with_an_extra_key_is_rejected(self):
        helper = Path(__file__).with_name("jd_visual_access.py")
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "JDVisualV1"
            profile.mkdir()
            (profile / "known_hosts").write_text("bad entry\nanother entry\n")
            (profile / "tunnel.dpapi").touch()
            result = subprocess.run(
                [sys.executable, "-B", helper, "verify-host"],
                env={**os.environ, "LOCALAPPDATA": tmp},
                capture_output=True, timeout=10,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Unexpected project known_hosts", result.stderr)

    def test_password_helper_will_not_write_to_a_file(self):
        helper = Path(__file__).with_name("jd_visual_access.py")
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as output:
            env = dict(os.environ, LOCALAPPDATA=tmp, SSH_ASKPASS=r".\jd_askpass.cmd",
                       SSH_ASKPASS_REQUIRE="force")
            result = subprocess.run([sys.executable, "-B", helper, "ssh-askpass"],
                                    env=env, stdout=output, stderr=subprocess.PIPE, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(output.tell(), 0)

    def test_duplicate_launch_explains_a_busy_console_port(self):
        helper = Path(__file__).with_name("jd_visual_access.py")
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
            try:
                listener.bind(("127.0.0.1", 29001))
                listener.listen()
            except OSError as exc:
                if exc.winerror not in (10013, 10048):
                    raise
                # An already open user tunnel owns the port. Leave it alone.
            result = subprocess.run(
                [sys.executable, "-B", helper, "check-ports"],
                env={**os.environ, "LOCALAPPDATA": tmp},
                capture_output=True, timeout=10,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"29001", result.stderr)
            self.assertIn(b"in use", result.stderr)


if __name__ == "__main__":
    unittest.main()
