#!/usr/bin/env python3
"""Show remote docker compose status and recent API logs without exposing secrets."""

from __future__ import annotations

import re
import shlex
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SECRETS_FILE = ROOT / "handover" / "01-SECRETS-AND-ACCOUNTS.md"


def read_secret(label: str) -> str:
    text = SECRETS_FILE.read_text(encoding="utf-8")
    match = re.search(rf"{re.escape(label)}\s*\|\s*`([^`]+)`", text)
    if not match:
        raise SystemExit(f"Missing secret label: {label}")
    return match.group(1)


def run_pexpect(cmd: str, password: str, timeout: int = 120) -> str:
    import pexpect

    child = pexpect.spawn("/bin/zsh", ["-lc", cmd], cwd=str(ROOT), encoding="utf-8", timeout=timeout)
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
            raise SystemExit("Permission denied")
        elif idx == 3:
            break
        else:
            child.close(force=True)
            raise SystemExit("cloud status timeout")
    child.close()
    text = "".join(chunks).replace(password, "[REDACTED]")
    text = re.sub(r"token=[A-Za-z0-9._~+/=-]+", "token=[REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r'("password"\s*:\s*)"[^"]+"', r'\1"[REDACTED]"', text, flags=re.IGNORECASE)
    if child.signalstatus is not None:
        raise SystemExit(f"Cloud status terminated by signal {child.signalstatus}.\n{text[-3000:]}")
    if child.exitstatus not in (0, None):
        raise SystemExit(f"Cloud status failed with exit {child.exitstatus}.\n{text[-3000:]}")
    return text


def validate_container_status(output: str) -> tuple[bool, str]:
    match = re.search(r"__ZHIKU_PS_BEGIN__\s*(.*?)\s*__ZHIKU_PS_END__", output, flags=re.DOTALL)
    if not match:
        return False, "docker compose ps markers were not found"
    ps_output = match.group(1)
    expected = ("zhiku-web", "zhiku-api", "zhiku-mysql")
    missing = [name for name in expected if name not in ps_output]
    if missing:
        return False, f"missing expected container(s): {', '.join(missing)}"
    for line in ps_output.splitlines():
        if any(name in line for name in expected):
            lowered = line.lower()
            if not re.search(r"\bUp\b", line) or "unhealthy" in lowered or "health: starting" in lowered:
                return False, "at least one expected container is not healthy and Up"
    return True, ""


def main() -> int:
    host = read_secret("IP")
    user = read_secret("SSH 用户")
    password = read_secret("SSH 密码")
    remote = shlex.quote(f"{user}@{host}")
    cmd = (
        f"ssh -o StrictHostKeyChecking=accept-new {remote} "
        "'root=/opt/zhiku-dashboard; "
        "for tool in flock sha256sum tar; do command -v \"$tool\" >/dev/null || exit 44; done; "
        "if [ -L \"$root/current\" ] && [ -f \"$root/current/docker-compose.yml\" ]; then cd \"$root/current\"; else cd \"$root\"; fi; "
        "echo __ZHIKU_PS_BEGIN__ && "
        "sudo -S docker compose -p zhiku-dashboard ps && echo __ZHIKU_PS_END__ && "
        "sudo -S docker compose -p zhiku-dashboard logs --tail=40 api'"
    )
    output = run_pexpect(cmd, password)
    healthy, reason = validate_container_status(output)
    if not healthy:
        print(output[-6000:])
        print(f"ERROR: {reason}")
        return 1
    print(output[-6000:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
