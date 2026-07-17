#!/usr/bin/env python3
"""Install the repository release CLI as ~/.local/bin/zhiku-release."""

from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "scripts" / "zhiku_release.py"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=Path.home() / ".local" / "bin")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    source_mode = SOURCE.stat().st_mode
    SOURCE.chmod(source_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    bin_dir = args.bin_dir.expanduser().resolve()
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / "zhiku-release"

    if target.is_symlink() and target.resolve() == SOURCE.resolve():
        print(f"OK: {target} already points to {SOURCE}")
        return 0
    if target.exists() or target.is_symlink():
        if not args.force:
            raise SystemExit(f"Refusing to replace existing {target}; use --force after reviewing it")
        if target.is_dir():
            raise SystemExit(f"Refusing to replace directory {target}")
        target.unlink()
    target.symlink_to(SOURCE)
    print(f"OK: installed {target} -> {SOURCE}")
    if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
        print(f"Add {bin_dir} to PATH before invoking zhiku-release directly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
