#!/usr/bin/env python3
"""Upload deploy/ to the cloud host and rebuild docker compose.

Secrets are read locally from handover/01-SECRETS-AND-ACCOUNTS.md and never
printed. This script is intentionally boring so AI agents and humans can run the
same deployment path without retyping SSH commands.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shlex
import tarfile
import tempfile
import subprocess
import uuid
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SECRETS_FILE = ROOT / "handover" / "01-SECRETS-AND-ACCOUNTS.md"
EXCLUDED_PARTS = {"api_cache", "db_data", "__pycache__"}


def read_secret(label: str) -> str:
    text = SECRETS_FILE.read_text(encoding="utf-8")
    pattern = rf"{re.escape(label)}\s*\|\s*`([^`]+)`"
    match = re.search(pattern, text)
    if not match:
        raise SystemExit(f"Missing secret label: {label}")
    return match.group(1)


def redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def archive_path_allowed(relative: Path) -> bool:
    if any(part in EXCLUDED_PARTS for part in relative.parts):
        return False
    return relative.name != ".env" and relative.name != ".DS_Store" and not relative.name.startswith("._")


def create_deploy_archive(deploy_root: Path, archive_path: Path) -> str:
    """Create the immutable, secret-free artifact used for both hashing and upload."""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "w:gz", dereference=False) as archive:
        for path in sorted(deploy_root.rglob("*"), key=lambda item: item.as_posix()):
            relative = path.relative_to(deploy_root)
            if not archive_path_allowed(relative):
                continue
            if path.is_symlink():
                raise ValueError(f"Refusing symlink in deploy artifact: {relative}")
            archive.add(path, arcname=relative.as_posix(), recursive=False)
    archive_path.chmod(0o600)
    return sha256_file(archive_path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_remote_activate_command(target: str, release_id: str, archive_sha256: str) -> str:
    remote_archive = f"/tmp/zhiku-dashboard-{release_id}.tar.gz"
    script = [
        "set -eu",
        f"root={shlex.quote(target)}",
        f"release_id={shlex.quote(release_id)}",
        f"expected_sha={shlex.quote(archive_sha256)}",
        f"archive={shlex.quote(remote_archive)}",
        'release="$root/releases/$release_id"',
        'current="$root/current"',
        'if [ ! -f "$root/.env" ]; then echo "ERROR: remote .env is missing" >&2; exit 42; fi',
        'previous=$(readlink -f "$current" 2>/dev/null || true)',
        'if [ -z "$previous" ] && [ -f "$root/docker-compose.yml" ]; then previous="$root"; fi',
        "started=0",
        'finalize() { code=$?; trap - EXIT HUP INT TERM; rm -f "$archive"; if [ "$code" -ne 0 ] && [ "$started" = 1 ] && [ -n "$previous" ] && [ -f "$previous/docker-compose.yml" ]; then echo "ROLLBACK: restoring previous release" >&2; (cd "$previous" && sudo -S docker compose -p zhiku-dashboard up -d --force-recreate --build) || true; fi; exit "$code"; }',
        "trap finalize EXIT",
        "trap 'exit 130' HUP INT TERM",
        'actual_sha=$(sha256sum "$archive" | awk \'{print $1}\')',
        'if [ "$actual_sha" != "$expected_sha" ]; then echo "ERROR: artifact sha256 mismatch" >&2; exit 43; fi',
        'mkdir -p "$root/releases" "$root/api_cache" "$root/db_data"',
        'rm -rf "$release"',
        'mkdir -p "$release"',
        'tar --no-same-owner --warning=no-unknown-keyword -xzf "$archive" -C "$release"',
        'for name in backend frontend scripts; do test -d "$release/$name" && test ! -L "$release/$name"; done',
        'test -f "$release/docker-compose.yml"',
        'ln -s "$root/.env" "$release/.env"',
        'ln -s "$root/api_cache" "$release/api_cache"',
        'ln -s "$root/db_data" "$release/db_data"',
        'printf \'%s\\n\' "$release_id" > "$release/frontend/.zhiku-release-id"',
        'cd "$release"',
        'sudo -S docker compose -p zhiku-dashboard build',
        "started=1",
        'sudo -S docker compose -p zhiku-dashboard up -d --force-recreate',
        'for name in zhiku-web zhiku-api zhiku-mysql; do test "$(sudo -S docker inspect -f \'{{.State.Running}}\' "$name")" = true; done',
        'next="$root/.current-$release_id"',
        'rm -f "$next"',
        'ln -s "$release" "$next"',
        'mv -Tf "$next" "$current"',
        "started=0",
    ]
    inner = "; ".join(script)
    locked = f"flock -n /tmp/zhiku-dashboard.deploy.lock sh -c {shlex.quote(inner)}"
    return (
        f"{locked}; code=$?; "
        f"if [ \"$code\" -ne 0 ]; then rm -f {shlex.quote(remote_archive)}; fi; exit \"$code\""
    )


def run_pexpect(cmd: str, password: str, cwd: Path | None = None, timeout: int = 300) -> str:
    try:
        import pexpect
    except ImportError as exc:
        raise SystemExit("pexpect is required. Install with: python3 -m pip install pexpect") from exc

    child = pexpect.spawn("/bin/zsh", ["-lc", cmd], cwd=str(cwd or ROOT), encoding="utf-8", timeout=timeout)
    chunks: list[str] = []
    prompt_count = 0
    while True:
        idx = child.expect(
            [
                r"(?i)[A-Za-z0-9_.-]+@[A-Za-z0-9_.:-]+(?:'s)? password:",
                r"\[sudo\] password for [^:]+:",
                r"Permission denied",
                pexpect.EOF,
                pexpect.TIMEOUT,
            ]
        )
        chunks.append(child.before or "")
        if idx in (0, 1):
            prompt_count += 1
            if prompt_count > 4:
                child.close(force=True)
                raise SystemExit("Too many SSH/sudo password prompts")
            child.sendline(password)
        elif idx == 2:
            child.close(force=True)
            raise SystemExit("Permission denied while connecting to cloud host")
        elif idx == 3:
            break
        else:
            child.close(force=True)
            raise SystemExit(f"Command timed out: {cmd}")
    child.close()
    output = redact("".join(chunks), [password])
    if child.signalstatus is not None:
        raise SystemExit(f"Cloud command terminated by signal {child.signalstatus}.\n{output[-3000:]}")
    if child.exitstatus not in (0, None):
        raise SystemExit(f"Cloud command failed with exit {child.exitstatus}.\n{output[-3000:]}")
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy Zhiku dashboard to cloud")
    parser.add_argument("--skip-check", action="store_true", help="skip scripts/check_project.sh")
    parser.add_argument("--skip-build", action="store_true", help="upload immutable artifact only; do not activate it")
    parser.add_argument("--release-id", default="", help="safe marker verified by the release orchestrator")
    parser.add_argument("--archive", type=Path, help="prebuilt immutable deploy archive")
    parser.add_argument("--archive-sha256", default="", help="expected SHA-256 for --archive")
    parser.add_argument("--orchestrated", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--standalone-confirm",
        action="store_true",
        help="explicit recovery-only bypass; normal production releases must use zhiku-release",
    )
    args = parser.parse_args()
    if not args.orchestrated and not args.standalone_confirm:
        raise SystemExit("Refusing low-level deployment; use zhiku-release (or --standalone-confirm for reviewed recovery)")
    if not args.release_id:
        args.release_id = f"{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:12]}"
    if args.release_id and not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", args.release_id):
        raise SystemExit("Invalid release id")
    if args.archive_sha256 and not re.fullmatch(r"[a-f0-9]{64}", args.archive_sha256):
        raise SystemExit("Invalid archive SHA-256")

    host = read_secret("IP")
    user = read_secret("SSH 用户")
    password = read_secret("SSH 密码")
    target = "/opt/zhiku-dashboard"
    remote = shlex.quote(f"{user}@{host}")

    if not args.skip_check:
        subprocess.run([str(ROOT / "scripts" / "check_project.sh")], cwd=ROOT, check=True)

    with tempfile.TemporaryDirectory(prefix="zhiku-deploy-") as temporary:
        archive_path = args.archive.expanduser().resolve() if args.archive else Path(temporary) / "deploy.tar.gz"
        if args.archive:
            if not archive_path.is_file():
                raise SystemExit(f"Deploy archive not found: {archive_path}")
            archive_sha256 = sha256_file(archive_path)
        else:
            try:
                archive_sha256 = create_deploy_archive(ROOT / "deploy", archive_path)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
        if args.archive_sha256 and archive_sha256 != args.archive_sha256:
            raise SystemExit("Local deploy archive SHA-256 does not match --archive-sha256")

        remote_archive = f"/tmp/zhiku-dashboard-{args.release_id}.tar.gz"
        upload_cmd = (
            f"scp -o StrictHostKeyChecking=accept-new {shlex.quote(str(archive_path))} "
            f"{shlex.quote(f'{user}@{host}:{remote_archive}')}"
        )
        print(f"==> Upload immutable artifact {archive_sha256[:12]}")
        print(run_pexpect(upload_cmd, password, cwd=ROOT, timeout=240)[-3000:])

        if args.skip_build:
            print(f"OK: artifact uploaded to {remote_archive}; activation skipped")
            return 0

        activate_command = build_remote_activate_command(target, args.release_id, archive_sha256)
        activate_cmd = (
            f"ssh -tt -o StrictHostKeyChecking=accept-new {remote} "
            f"{shlex.quote(activate_command)}"
        )
        print(f"==> Build and atomically activate release {args.release_id}")
        print(run_pexpect(activate_cmd, password, cwd=ROOT, timeout=900)[-8000:])
        print(f"OK: cloud deploy complete release_id={args.release_id} sha256={archive_sha256}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
