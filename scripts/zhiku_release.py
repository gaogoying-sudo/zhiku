#!/usr/bin/env python3
"""Deterministic one-command release orchestration for the Zhiku dashboard."""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from deploy_cloud import create_deploy_archive


ROOT = SCRIPT_DIR.parent
DEFAULT_SN = "0105222506020185"
VERSION = "1.0.0"


class ReleaseBusy(RuntimeError):
    """Raised when another local release owns the production lock."""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def default_state_dir() -> Path:
    override = os.environ.get("ZHIKU_RELEASE_STATE_DIR")
    if override:
        return Path(override).expanduser()
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "zhiku-release"


def safe_git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=10,
    )
    return proc.stdout.rstrip("\n") if proc.returncode == 0 else ""


def doctor_report(root: Path) -> dict:
    required_files = [
        "scripts/check_project.sh",
        "scripts/deploy_cloud.py",
        "scripts/smoke_cloud.py",
        "scripts/cloud_status.py",
        "handover/01-SECRETS-AND-ACCOUNTS.md",
    ]
    missing_files = [path for path in required_files if not (root / path).is_file()]
    required_commands = ["git", "make", "node", "scp", "ssh"]
    missing_commands = [name for name in required_commands if shutil.which(name) is None]
    missing_modules = [name for name in ("pexpect",) if importlib.util.find_spec(name) is None]
    protected_paths = ["deploy/.env", "handover/01-SECRETS-AND-ACCOUNTS.md"]
    tracked_protected = [path for path in protected_paths if safe_git(root, "ls-files", path)]
    status = safe_git(root, "status", "--short").splitlines()
    frontend_synced = (
        (root / "deploy/frontend/index.html").is_file()
        and (root / "deploy/frontend/app.html").is_file()
        and (root / "deploy/frontend/index.html").read_bytes()
        == (root / "deploy/frontend/app.html").read_bytes()
    )
    blockers = missing_files + missing_commands + missing_modules + tracked_protected
    return {
        "ready": not blockers,
        "root": str(root),
        "branch": safe_git(root, "branch", "--show-current") or "(detached)",
        "head": safe_git(root, "rev-parse", "--short", "HEAD"),
        "dirty_count": len(status),
        "frontend_synced": frontend_synced,
        "missing_files": missing_files,
        "missing_commands": missing_commands,
        "missing_modules": missing_modules,
        "tracked_protected": tracked_protected,
        "installed_command": shutil.which("zhiku-release") or "",
    }


def print_doctor(report: dict) -> None:
    print("Zhiku release doctor")
    print(f"  ready: {'yes' if report['ready'] else 'no'}")
    print(f"  project: {report['root']}")
    print(f"  branch/head: {report['branch']} / {report['head']}")
    print(f"  dirty files: {report['dirty_count']} (warning only)")
    print(f"  frontend synced: {'yes' if report['frontend_synced'] else 'no; check will sync it'}")
    print(f"  command: {report['installed_command'] or 'not installed globally'}")
    for field in ("missing_files", "missing_commands", "missing_modules", "tracked_protected"):
        if report[field]:
            print(f"  {field}: {', '.join(report[field])}")


def command_plan(
    root: Path,
    keywords: list[str],
    sn: str,
    release_id: str = "",
) -> list[tuple[str, list[str], int]]:
    deploy = [
        sys.executable,
        str(root / "scripts/deploy_cloud.py"),
        "--skip-check",
        "--orchestrated",
    ]
    smoke = [sys.executable, str(root / "scripts/smoke_cloud.py")]
    if release_id:
        deploy.extend(["--release-id", release_id])
        smoke.extend(["--release-id", release_id])
    for keyword in keywords:
        smoke.extend(["--keyword", keyword])
    if sn:
        smoke.extend(["--sn", sn])
    return [
        ("check", [str(root / "scripts/check_project.sh")], 180),
        ("deploy", deploy, 900),
        ("smoke", smoke, 120),
        ("status", [sys.executable, str(root / "scripts/cloud_status.py")], 180),
    ]


def default_runner(command: list[str], root: Path, timeout: int) -> int:
    try:
        proc = subprocess.run(command, cwd=root, check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"ERROR: step timed out after {timeout}s", file=sys.stderr)
        return 124
    return proc.returncode


Runner = Callable[[list[str], Path, int], int]
Sleeper = Callable[[float], None]


def execute_step(
    name: str,
    command: list[str],
    timeout: int,
    root: Path,
    runner: Runner,
    sleeper: Sleeper,
    attempts: int = 1,
    retry_delay: float = 0,
) -> dict:
    started = time.monotonic()
    codes: list[int] = []
    for attempt in range(1, attempts + 1):
        print(f"\n==> {name} ({attempt}/{attempts})", flush=True)
        print(f"$ {shlex.join(command)}", flush=True)
        code = runner(command, root, timeout)
        codes.append(code)
        if code == 0:
            break
        if attempt < attempts:
            print(f"{name} failed with exit {code}; retrying in {retry_delay:g}s", flush=True)
            sleeper(retry_delay)
    return {
        "name": name,
        "status": "passed" if codes[-1] == 0 else "failed",
        "exit_code": codes[-1],
        "attempts": len(codes),
        "duration_seconds": round(time.monotonic() - started, 3),
    }


def atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if temporary.exists():
            temporary.unlink()


def save_record(state_dir: Path, record: dict) -> Path:
    run_file = state_dir / "runs" / f"{record['operation_id']}.json"
    atomic_json(run_file, record)
    atomic_json(state_dir / "latest.json", record)
    return run_file


@contextmanager
def release_lock(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state_dir, 0o700)
    lock_path = state_dir / "production.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ReleaseBusy("another local Zhiku production release is running") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()} started_at={now_iso()}\n")
        handle.flush()
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def execute_release(
    root: Path,
    state_dir: Path,
    keywords: list[str],
    sn: str,
    smoke_attempts: int,
    retry_delay: float,
    runner: Runner = default_runner,
    sleeper: Sleeper = time.sleep,
) -> dict:
    operation_id = f"{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S-%f')}-{uuid.uuid4().hex[:12]}"
    dirty_lines = safe_git(root, "status", "--short").splitlines()
    record = {
        "schema_version": 1,
        "operation_id": operation_id,
        "target": "zhiku-production",
        "started_at": now_iso(),
        "finished_at": None,
        "branch": safe_git(root, "branch", "--show-current") or "(detached)",
        "head": safe_git(root, "rev-parse", "HEAD"),
        "dirty_count": len(dirty_lines),
        "dirty_paths": dirty_lines,
        "deploy_sha256": None,
        "release_id": operation_id,
        "keywords": keywords,
        "sn": sn,
        "steps": [],
        "outcome": "running",
        "failed_step": None,
    }
    plans = {
        name: (command, timeout)
        for name, command, timeout in command_plan(root, keywords, sn, release_id=operation_id)
    }

    with release_lock(state_dir):
        run_file = save_record(state_dir, record)
        artifact_path: Path | None = None
        try:
            check = execute_step("check", *plans["check"], root, runner, sleeper)
            record["steps"].append(check)
            if check["exit_code"] != 0:
                record["outcome"] = "local_check_failed"
                record["failed_step"] = "check"
            else:
                artifact_dir = state_dir / "artifacts"
                artifact_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(artifact_dir, 0o700)
                artifact_path = artifact_dir / f"{operation_id}.tar.gz"
                record["deploy_sha256"] = create_deploy_archive(root / "deploy", artifact_path)
                deploy_command, deploy_timeout = plans["deploy"]
                plans["deploy"] = (
                    [
                        *deploy_command,
                        "--archive",
                        str(artifact_path),
                        "--archive-sha256",
                        record["deploy_sha256"],
                    ],
                    deploy_timeout,
                )
                save_record(state_dir, record)
                deploy = execute_step("deploy", *plans["deploy"], root, runner, sleeper)
                record["steps"].append(deploy)
                if deploy["exit_code"] != 0:
                    record["outcome"] = "deploy_failed"
                    record["failed_step"] = "deploy"
                    record["steps"].append(execute_step("status", *plans["status"], root, runner, sleeper))
                else:
                    smoke = execute_step(
                        "smoke",
                        *plans["smoke"],
                        root,
                        runner,
                        sleeper,
                        attempts=smoke_attempts,
                        retry_delay=retry_delay,
                    )
                    record["steps"].append(smoke)
                    status_result = execute_step("status", *plans["status"], root, runner, sleeper)
                    record["steps"].append(status_result)
                    if smoke["exit_code"] != 0:
                        record["outcome"] = "deployed_unverified"
                        record["failed_step"] = "smoke"
                    elif status_result["exit_code"] != 0:
                        record["outcome"] = "status_unknown"
                        record["failed_step"] = "status"
                    else:
                        record["outcome"] = "success"
        except KeyboardInterrupt:
            record["outcome"] = "interrupted"
            record["failed_step"] = record["steps"][-1]["name"] if record["steps"] else "startup"
            raise
        except Exception:
            record["outcome"] = "internal_error"
            record["failed_step"] = record["steps"][-1]["name"] if record["steps"] else "startup"
            raise
        finally:
            if artifact_path and artifact_path.exists():
                artifact_path.unlink()
            record["finished_at"] = now_iso()
            save_record(state_dir, record)
            print(f"\nrelease record: {run_file}")
    return record


def print_plan(root: Path, keywords: list[str], sn: str) -> None:
    report = doctor_report(root)
    print("Zhiku production release plan (no commands executed, no secrets read)")
    print(f"project: {root}")
    print(f"worktree: {report['dirty_count']} changed path(s)")
    if report["dirty_count"]:
        print("gate: release will refuse unless the reviewed workspace is explicitly allowed with --allow-dirty")
    print(f"keyword(s): {', '.join(keywords)}")
    print(f"device SN: {sn or '(disabled)'}")
    print("artifact: frozen and SHA-256 hashed at execution, then verified remotely")
    print("release id: generated at execution and verified online")
    for index, (name, command, _) in enumerate(command_plan(root, keywords, sn), start=1):
        print(f"{index}. {name}: {shlex.join(command)}")


def add_smoke_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--keyword", action="append", dest="keywords", help="required frontend marker; repeatable")
    parser.add_argument("--sn", default=None, help="known device SN; pass an empty value to disable")


def valid_cli_text(value: str, max_length: int) -> bool:
    return 0 < len(value) <= max_length and not any(ord(character) < 32 for character in value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zhiku-release", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    doctor = subparsers.add_parser("doctor", help="check local prerequisites without reading secret values")
    doctor.add_argument("--json", action="store_true")
    plan = subparsers.add_parser("plan", help="show the production release plan without executing it")
    add_smoke_arguments(plan)
    release = subparsers.add_parser("release", help="check, deploy, retry smoke, and verify status")
    add_smoke_arguments(release)
    release.add_argument("--confirm-production", action="store_true", help="required production mutation guard")
    release.add_argument("--allow-dirty", action="store_true", help="explicitly allow deploying uncommitted changes")
    release.add_argument("--smoke-attempts", type=int, default=5)
    release.add_argument("--retry-delay", type=float, default=5)
    smoke = subparsers.add_parser("smoke", help="run the existing read-only cloud smoke check")
    add_smoke_arguments(smoke)
    smoke.add_argument("--attempts", type=int, default=1)
    smoke.add_argument("--retry-delay", type=float, default=5)
    subparsers.add_parser("status", help="verify remote containers and show recent API logs")
    latest = subparsers.add_parser("latest", help="show the latest local release record")
    latest.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    state_dir = default_state_dir()
    if args.command == "doctor":
        report = doctor_report(ROOT)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print_doctor(report)
        return 0 if report["ready"] else 1
    if args.command == "latest":
        path = state_dir / "latest.json"
        if not path.is_file():
            print("No local release record found.", file=sys.stderr)
            return 1
        record = json.loads(path.read_text(encoding="utf-8"))
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2))
        else:
            print(
                f"{record['operation_id']} outcome={record['outcome']} "
                f"branch={record['branch']} head={record['head'][:12]} failed_step={record['failed_step'] or '-'}"
            )
        return 0 if record["outcome"] == "success" else 1
    if args.command == "status":
        _, command, timeout = command_plan(ROOT, ["appVersion"], "")[-1]
        return default_runner(command, ROOT, timeout)

    env_keyword = os.environ.get("SMOKE_KEYWORD", "").strip()
    keywords = [value.strip() for value in (args.keywords or ([env_keyword] if env_keyword else ["appVersion"]))]
    sn = (args.sn if args.sn is not None else os.environ.get("SMOKE_SN", DEFAULT_SN)).strip()
    if any(not valid_cli_text(keyword, 200) for keyword in keywords):
        print("ERROR: every smoke keyword must contain 1-200 printable characters", file=sys.stderr)
        return 2
    if sn and not valid_cli_text(sn, 128):
        print("ERROR: device SN must contain at most 128 printable characters", file=sys.stderr)
        return 2
    if args.command == "plan":
        print_plan(ROOT, keywords, sn)
        return 0
    if args.command == "smoke":
        _, command, timeout = command_plan(ROOT, keywords, sn)[2]
        result = execute_step(
            "smoke", command, timeout, ROOT, default_runner, time.sleep, args.attempts, args.retry_delay
        )
        return result["exit_code"]
    if args.smoke_attempts < 1 or args.retry_delay < 0:
        print("ERROR: smoke attempts must be >= 1 and retry delay must be >= 0", file=sys.stderr)
        return 2
    if not args.confirm_production and os.environ.get("ZHIKU_RELEASE_CONFIRM") != "1":
        print("REFUSED: production release requires --confirm-production", file=sys.stderr)
        return 2
    report = doctor_report(ROOT)
    if not report["ready"]:
        print_doctor(report)
        return 2
    allow_dirty = args.allow_dirty or os.environ.get("ZHIKU_RELEASE_ALLOW_DIRTY") == "1"
    if report["dirty_count"] and not allow_dirty:
        print(
            f"REFUSED: worktree has {report['dirty_count']} changed path(s); "
            "review them and pass --allow-dirty only when this exact workspace is intended",
            file=sys.stderr,
        )
        return 2
    if report["dirty_count"]:
        print(f"WARNING: explicitly deploying a dirty worktree with {report['dirty_count']} changed path(s)")
    try:
        record = execute_release(
            ROOT,
            state_dir,
            keywords,
            sn,
            args.smoke_attempts,
            args.retry_delay,
        )
    except ReleaseBusy as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("ERROR: release interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"ERROR: release tool failed: {exc}", file=sys.stderr)
        return 1
    print(f"\nOUTCOME: {record['outcome']}")
    return 0 if record["outcome"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
