from __future__ import annotations

import json
import argparse
import os
import secrets
import shutil
import sys
import tempfile
import subprocess
import tarfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import zhiku_release  # noqa: E402
import cloud_status  # noqa: E402
import deploy_cloud  # noqa: E402
import local_agent_delegate  # noqa: E402
import smoke_cloud  # noqa: E402


class FakeRunner:
    def __init__(self, codes: list[int]):
        self.codes = iter(codes)
        self.calls: list[str] = []
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str], root: Path, timeout: int) -> int:
        self.commands.append(list(command))
        self.calls.append(Path(command[1] if Path(command[0]).name.startswith("python") else command[0]).name)
        return next(self.codes)


class ZhikuReleaseTests(unittest.TestCase):
    def test_plan_is_read_only_and_contains_release_order(self) -> None:
        plan = zhiku_release.command_plan(Path("/tmp/project"), ["unique marker"], "SN1")
        self.assertEqual([step[0] for step in plan], ["check", "deploy", "smoke", "status"])
        self.assertIn("--skip-check", plan[1][1])
        self.assertIn("unique marker", plan[2][1])
        self.assertIn("SN1", plan[2][1])

    def test_empty_explicit_smoke_keyword_is_rejected(self) -> None:
        self.assertEqual(zhiku_release.main(["plan", "--keyword", ""]), 2)

    def test_make_recipes_do_not_interpolate_smoke_values_into_shell(self) -> None:
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertNotIn('"$(SMOKE_KEYWORD)"', makefile)
        self.assertNotIn('"$(SMOKE_SN)"', makefile)
        self.assertIn("deploy:\n\tpython3 scripts/zhiku_release.py release --confirm-production", makefile)

    def test_local_model_cannot_control_production_release(self) -> None:
        self.assertEqual(set(local_agent_delegate.SAFE_COMMANDS), {"check", "smoke", "status"})

    def test_installer_is_idempotent_in_an_isolated_bin_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            command = [
                sys.executable,
                str(ROOT / "scripts/install_zhiku_release_tool.py"),
                "--bin-dir",
                temp,
            ]
            subprocess.run(command, cwd=ROOT, check=True, stdout=subprocess.PIPE, text=True)
            subprocess.run(command, cwd=ROOT, check=True, stdout=subprocess.PIPE, text=True)
            target = Path(temp) / "zhiku-release"
            self.assertTrue(target.is_symlink())
            self.assertEqual(target.resolve(), (ROOT / "scripts/zhiku_release.py").resolve())

    def test_release_id_is_wired_to_deploy_and_smoke(self) -> None:
        plan = zhiku_release.command_plan(Path("/tmp/project"), ["marker"], "SN1", "release-123")
        self.assertIn("--orchestrated", plan[1][1])
        self.assertIn("release-123", plan[1][1])
        self.assertIn("release-123", plan[2][1])

    def test_low_level_deploy_refuses_accidental_direct_use(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/deploy_cloud.py"), "--skip-check"],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Refusing low-level deployment", proc.stdout)

    def test_release_retries_smoke_and_writes_sanitized_record(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "state"
            runner = FakeRunner([0, 0, 1, 0, 0])
            sleeps: list[float] = []
            record = zhiku_release.execute_release(
                ROOT, state, ["marker"], "SN1", 3, 0.25, runner=runner, sleeper=sleeps.append
            )
            self.assertEqual(record["outcome"], "success")
            self.assertEqual([step["name"] for step in record["steps"]], ["check", "deploy", "smoke", "status"])
            self.assertEqual(record["steps"][2]["attempts"], 2)
            self.assertEqual(sleeps, [0.25])
            latest = json.loads((state / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(latest["outcome"], "success")
            self.assertEqual(latest["release_id"], latest["operation_id"])
            self.assertEqual(len(latest["deploy_sha256"]), 64)
            deploy_command = runner.commands[1]
            self.assertIn("--archive", deploy_command)
            artifact = Path(deploy_command[deploy_command.index("--archive") + 1])
            self.assertFalse(artifact.exists())
            self.assertNotIn("command", json.dumps(latest))
            self.assertEqual((state / "latest.json").stat().st_mode & 0o777, 0o600)

    def test_deploy_failure_is_not_reported_as_success_and_collects_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            runner = FakeRunner([0, 17, 0])
            record = zhiku_release.execute_release(
                ROOT, Path(temp) / "state", ["marker"], "", 1, 0, runner=runner, sleeper=lambda _: None
            )
            self.assertEqual(record["outcome"], "deploy_failed")
            self.assertEqual(record["failed_step"], "deploy")
            self.assertEqual([step["name"] for step in record["steps"]], ["check", "deploy", "status"])

    def test_release_lock_rejects_concurrent_local_release(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "state"
            with zhiku_release.release_lock(state):
                with self.assertRaises(zhiku_release.ReleaseBusy):
                    with zhiku_release.release_lock(state):
                        self.fail("second lock must not be acquired")

    def test_production_confirmation_is_mandatory(self) -> None:
        self.assertEqual(zhiku_release.main(["release"]), 2)

    def test_dirty_worktree_requires_explicit_override(self) -> None:
        report = {
            "ready": True,
            "dirty_count": 1,
            "root": str(ROOT),
            "branch": "test",
            "head": "abc",
            "frontend_synced": True,
            "installed_command": "",
            "missing_files": [],
            "missing_commands": [],
            "missing_modules": [],
            "tracked_protected": [],
        }
        with mock.patch.object(zhiku_release, "doctor_report", return_value=report), mock.patch.object(
            zhiku_release, "execute_release"
        ) as execute:
            self.assertEqual(zhiku_release.main(["release", "--confirm-production"]), 2)
            execute.assert_not_called()

    def test_remote_runner_propagates_nonzero_exit(self) -> None:
        with self.assertRaises(SystemExit):
            deploy_cloud.run_pexpect("false", "not-a-real-secret", cwd=ROOT)
        with self.assertRaises(SystemExit):
            cloud_status.run_pexpect("false", "not-a-real-secret")

    def test_container_status_ignores_prefixed_api_log_lines(self) -> None:
        output = """__ZHIKU_PS_BEGIN__
NAME          IMAGE          STATUS
zhiku-web     nginx          Up 10 seconds
zhiku-api     api            Up 10 seconds
zhiku-mysql   mysql          Up 10 seconds
__ZHIKU_PS_END__
zhiku-api | ERROR is allowed in diagnostic logs
"""
        self.assertEqual(cloud_status.validate_container_status(output), (True, ""))

    def test_container_status_rejects_stopped_container(self) -> None:
        output = """__ZHIKU_PS_BEGIN__
zhiku-web nginx Up 10 seconds
zhiku-api api Exited (1)
zhiku-mysql mysql Up 10 seconds
__ZHIKU_PS_END__
"""
        healthy, reason = cloud_status.validate_container_status(output)
        self.assertFalse(healthy)
        self.assertIn("healthy and Up", reason)

    def test_container_status_rejects_unhealthy_container(self) -> None:
        output = """__ZHIKU_PS_BEGIN__
zhiku-web nginx Up 10 seconds
zhiku-api api Up 10 seconds (unhealthy)
zhiku-mysql mysql Up 10 seconds
__ZHIKU_PS_END__
"""
        healthy, reason = cloud_status.validate_container_status(output)
        self.assertFalse(healthy)
        self.assertIn("healthy", reason)

    def test_remote_activation_locks_builds_then_switches_release(self) -> None:
        command = deploy_cloud.build_remote_activate_command(
            "/opt/zhiku-dashboard", "release-123", "a" * 64
        )
        self.assertIn("flock -n", command)
        self.assertIn("sha256sum", command)
        self.assertIn("docker compose -p zhiku-dashboard build", command)
        self.assertLess(command.index("docker compose -p zhiku-dashboard build"), command.index("started=1"))
        self.assertLess(
            command.index("docker compose -p zhiku-dashboard build"),
            command.rindex("docker compose -p zhiku-dashboard up -d"),
        )
        self.assertNotIn('rm -rf "$root/frontend"', command)
        self.assertIn(".zhiku-release-id", command)
        self.assertIn("$root/current", command)
        self.assertIn("ROLLBACK", command)
        subprocess.run(["/bin/sh", "-n", "-c", command], check=True)

    def test_remote_activation_transaction_with_fake_docker(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            root = workspace / "remote-root"
            deploy = workspace / "deploy"
            fake_bin = workspace / "bin"
            for path in (root, deploy / "backend", deploy / "frontend", deploy / "scripts", fake_bin):
                path.mkdir(parents=True, exist_ok=True)
            (root / ".env").write_text("SAFE=test\n", encoding="utf-8")
            (deploy / "backend/main.py").write_text("print('ok')\n", encoding="utf-8")
            (deploy / "frontend/index.html").write_text("marker\n", encoding="utf-8")
            (deploy / "scripts/tool.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (deploy / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

            release_id = f"test-{secrets.token_hex(4)}"
            artifact = workspace / "artifact.tar.gz"
            digest = deploy_cloud.create_deploy_archive(deploy, artifact)
            remote_archive = Path(f"/tmp/zhiku-dashboard-{release_id}.tar.gz")
            shutil.copy2(artifact, remote_archive)

            wrappers = {
                "flock": "#!/bin/sh\n[ \"$1\" = -n ] && shift\nshift\nexec \"$@\"\n",
                "sudo": "#!/bin/sh\n[ \"$1\" = -S ] && shift\necho \"$*\" >> \"$FAKE_SUDO_LOG\"\ncase \"$*\" in 'docker inspect'*) echo true;; esac\nexit 0\n",
                "tar": "#!/bin/sh\nexec /usr/bin/tar -xzf \"$4\" -C \"$6\"\n",
                "mv": "#!/bin/sh\nif [ \"$1\" = -Tf ]; then shift; rm -f \"$2\"; fi\nexec /bin/mv \"$@\"\n",
            }
            for name, content in wrappers.items():
                path = fake_bin / name
                path.write_text(content, encoding="utf-8")
                path.chmod(0o755)

            log = workspace / "sudo.log"
            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin"
            env["FAKE_SUDO_LOG"] = str(log)
            command = deploy_cloud.build_remote_activate_command(str(root), release_id, digest)
            try:
                subprocess.run(["/bin/sh", "-c", command], check=True, env=env)
            finally:
                remote_archive.unlink(missing_ok=True)

            current = root / "current"
            self.assertTrue(current.is_symlink())
            self.assertEqual(current.resolve(), (root / "releases" / release_id).resolve())
            self.assertEqual((current / "frontend/.zhiku-release-id").read_text().strip(), release_id)
            sudo_calls = log.read_text(encoding="utf-8")
            self.assertLess(sudo_calls.index("docker compose -p zhiku-dashboard build"), sudo_calls.index(" up -d"))

    def test_immutable_archive_excludes_secrets_and_runtime_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            deploy = Path(temp) / "deploy"
            (deploy / "backend").mkdir(parents=True)
            (deploy / "api_cache").mkdir()
            (deploy / "backend/main.py").write_text("print('ok')\n", encoding="utf-8")
            (deploy / ".env").write_text("SECRET=value\n", encoding="utf-8")
            (deploy / "api_cache/runtime.json").write_text("{}", encoding="utf-8")
            artifact = Path(temp) / "artifact.tar.gz"
            digest = deploy_cloud.create_deploy_archive(deploy, artifact)
            self.assertEqual(len(digest), 64)
            with tarfile.open(artifact, "r:gz") as archive:
                names = archive.getnames()
            self.assertIn("backend/main.py", names)
            self.assertNotIn(".env", names)
            self.assertFalse(any(name.startswith("api_cache") for name in names))

    def test_immutable_archive_rejects_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            deploy = Path(temp) / "deploy"
            deploy.mkdir()
            (deploy / "outside.txt").write_text("outside", encoding="utf-8")
            (deploy / "link.txt").symlink_to(deploy / "outside.txt")
            with self.assertRaises(ValueError):
                deploy_cloud.create_deploy_archive(deploy, Path(temp) / "artifact.tar.gz")

    def test_device_smoke_requires_exact_sn(self) -> None:
        args = argparse.Namespace(
            keyword=["marker"],
            sn="SN-EXPECTED",
            full_device=False,
            timeout=1,
            release_id="",
        )
        replies = [
            (200, b"marker"),
            (200, json.dumps({"token": "secret-token"}).encode()),
            (200, json.dumps({"total": 1, "devices": [{"sn": "SN-OTHER"}]}).encode()),
        ]
        with mock.patch.object(smoke_cloud, "http_request", side_effect=replies):
            self.assertEqual(smoke_cloud.run_checks("http://127.0.0.1:1", "password", args), 1)

    def test_smoke_verifies_release_id_and_exact_sn(self) -> None:
        args = argparse.Namespace(
            keyword=["marker"],
            sn="SN-EXPECTED",
            full_device=False,
            timeout=1,
            release_id="release-123",
        )
        replies = [
            (200, b"marker"),
            (200, b"release-123\n"),
            (200, json.dumps({"token": "secret-token"}).encode()),
            (200, json.dumps({"total": 1, "devices": [{"sn": "SN-EXPECTED"}]}).encode()),
        ]
        with mock.patch.object(smoke_cloud, "http_request", side_effect=replies):
            self.assertEqual(smoke_cloud.run_checks("http://127.0.0.1:1", "password", args), 0)


if __name__ == "__main__":
    unittest.main()
