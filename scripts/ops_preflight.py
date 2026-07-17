#!/usr/bin/env python3
"""Print a safe operations preflight summary for Zhiku releases and PRs."""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROTECTED_PATHS = [
    "deploy/.env",
    "handover/01-SECRETS-AND-ACCOUNTS.md",
    "config/db_config.env",
    "output/zhiku_user_accounts_20260429.csv",
    "deploy/api_cache",
    "deploy/db_data",
]


def run(cmd: list[str], check: bool = False) -> str:
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if check and proc.returncode != 0:
        raise SystemExit((proc.stderr or proc.stdout).strip() or f"Command failed: {' '.join(cmd)}")
    return proc.stdout.rstrip("\n")


def try_run(cmd: list[str]) -> str:
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def tracked_protected_paths() -> list[str]:
    tracked: list[str] = []
    for path in PROTECTED_PATHS:
        proc = subprocess.run(
            ["git", "ls-files", "--error-unmatch", path],
            cwd=ROOT,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if proc.returncode == 0:
            tracked.append(path)
    return tracked


def frontend_synced() -> bool:
    proc = subprocess.run(
        ["cmp", "-s", "deploy/frontend/index.html", "deploy/frontend/app.html"],
        cwd=ROOT,
        check=False,
    )
    return proc.returncode == 0


def status_groups(lines: list[str]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {
        "modified": [],
        "added_or_untracked": [],
        "deleted": [],
        "renamed": [],
        "other": [],
    }
    for line in lines:
        if not line:
            continue
        code = line[:2]
        path = line[3:] if len(line) > 3 else line
        if code == "??" or "A" in code:
            groups["added_or_untracked"].append(path)
        elif "D" in code:
            groups["deleted"].append(path)
        elif "R" in code:
            groups["renamed"].append(path)
        elif "M" in code:
            groups["modified"].append(path)
        else:
            groups["other"].append(line)
    return groups


def build_summary() -> dict:
    status_text = run(["git", "status", "--short"])
    status_lines = status_text.splitlines() if status_text else []
    protected = tracked_protected_paths()
    branch = try_run(["git", "branch", "--show-current"]) or "(detached)"
    upstream = try_run(["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
    origin = try_run(["git", "remote", "get-url", "origin"])
    head = try_run(["git", "rev-parse", "--short", "HEAD"])
    summary = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "branch": branch,
        "head": head,
        "upstream": upstream,
        "origin": origin,
        "dirty_count": len(status_lines),
        "status_lines": status_lines,
        "status_groups": status_groups(status_lines),
        "frontend_synced": frontend_synced(),
        "protected_tracked": protected,
        "release_gate": "stop" if protected else "review" if status_lines else "clean",
    }
    return summary


def print_markdown(summary: dict) -> None:
    print("# Zhiku Ops Preflight")
    print()
    print(f"- Time: {summary['generated_at']}")
    print(f"- Branch: `{summary['branch']}`")
    print(f"- HEAD: `{summary['head']}`")
    if summary["upstream"]:
        print(f"- Upstream: `{summary['upstream']}`")
    if summary["origin"]:
        print(f"- Origin: `{summary['origin']}`")
    print(f"- Frontend entries synced: {'yes' if summary['frontend_synced'] else 'no'}")
    print(f"- Dirty files: {summary['dirty_count']}")
    print(f"- Protected files tracked: {', '.join(summary['protected_tracked']) if summary['protected_tracked'] else 'none'}")
    print(f"- Release gate: `{summary['release_gate']}`")
    print()
    if summary["status_lines"]:
        print("## Git Status")
        for line in summary["status_lines"]:
            print(f"- `{line}`")
        print()
    print("## Next Commands")
    print("- Local validation: `make check`")
    print("- Cheap delegated check: `make delegate-check`")
    print("- Cloud smoke after deploy: `make smoke SMOKE_KEYWORD=<keyword> SMOKE_SN=<sn>`")
    print("- Cloud status after deploy: `make status`")
    if summary["protected_tracked"]:
        print()
        print("STOP: protected files are tracked. Do not push or package until this is resolved.")
    elif summary["status_lines"]:
        print()
        print("Review dirty files before PR, deploy, or merge. Sub-dialogs should hand off scope instead of deploying.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    args = parser.parse_args()

    summary = build_summary()
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print_markdown(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
