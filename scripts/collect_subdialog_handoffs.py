#!/usr/bin/env python3
"""Collect Zhiku sub-dialog handoff summaries."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HANDOFF_DIR = ROOT / "docs" / "subdialog-handoffs"
TEMPLATE = "SUBDIALOG_HANDOFF_TEMPLATE.md"


def section(text: str, title: str) -> str:
    pattern = rf"^##\s+{re.escape(title)}\s*\n(.*?)(?=^##\s+|\Z)"
    match = re.search(pattern, text, re.M | re.S)
    if not match:
        return ""
    return match.group(1).strip()


def first_nonempty(lines: list[str]) -> str:
    for line in lines:
        clean = line.strip(" -\t")
        if clean:
            return clean
    return ""


def parse_file(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    title = text.splitlines()[0].lstrip("# ").strip() if text.splitlines() else path.stem
    target = first_nonempty(section(text, "本轮目标").splitlines())
    completed = first_nonempty(section(text, "实际完成").splitlines())
    risks = first_nonempty(section(text, "风险与未完成").splitlines())
    advice = first_nonempty(section(text, "给总控的合并建议").splitlines())
    deployed_match = re.search(r"##\s+是否部署\s*\n(.*?)(?=^##\s+|\Z)", text, re.M | re.S)
    deployed = deployed_match.group(1).strip().replace("\n", " ") if deployed_match else ""
    return {
        "file": str(path.relative_to(ROOT)),
        "title": title,
        "target": target,
        "completed": completed,
        "risk": risks,
        "merge_advice": advice,
        "deployed": deployed,
        "mtime": path.stat().st_mtime,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="output JSON")
    args = parser.parse_args()

    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(
        [p for p in HANDOFF_DIR.glob("*.md") if p.name != TEMPLATE],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    items = [parse_file(path) for path in files]

    if args.json:
        print(json.dumps({"count": len(items), "items": items}, ensure_ascii=False, indent=2))
        return 0

    print(f"子对话交付摘要：{len(items)} 份")
    if not items:
        print(f"- 暂无摘要。模板：{HANDOFF_DIR / TEMPLATE}")
        return 0
    for item in items:
        print(f"\n- {item['title']}")
        print(f"  文件：{item['file']}")
        if item["target"]:
            print(f"  目标：{item['target']}")
        if item["completed"]:
            print(f"  完成：{item['completed']}")
        if item["deployed"]:
            print(f"  部署：{item['deployed']}")
        if item["risk"]:
            print(f"  风险：{item['risk']}")
        if item["merge_advice"]:
            print(f"  合并建议：{item['merge_advice']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
