#!/usr/bin/env python3
"""上游 Dockerfile 漂移检查。

项目与上游都来自仓库本身（目录 + upstream.json + Dockerfile 的 git clone 行），
脚本里没有任何项目清单。只报告“上游有、我们没有”的结构性指令。

用法：
    python3 .github/scripts/check_upstream.py            # Markdown 报告
    python3 .github/scripts/check_upstream.py --json     # 结构化结果
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from docker_images import (  # noqa: E402
    GitHub,
    compare,
    discover,
    pick_dockerfile,
    repo_root,
    resolve_upstream,
)


def inspect(project, gh):
    entry = {"project": project.name, "status": "ok", "findings": [], "info": {}, "notes": []}
    if project.problems:
        entry["status"] = "error"
        entry["notes"].extend(project.problems)
        return entry

    repo, branch = resolve_upstream(project, gh)
    entry["repo"], entry["branch"] = repo, branch
    if repo is None:
        entry["status"] = "skipped"
        entry["notes"].append(project.manifest.get("note") or "无上游 Dockerfile")
        return entry
    if project.upstream_path_declared and not project.upstream_paths:
        entry["status"] = "skipped"
        entry["notes"].append(
            project.manifest.get("note") or f"{repo} 没有可对照的上游 Dockerfile"
        )
        return entry

    try:
        path, candidates = pick_dockerfile(project, gh, repo, branch)
    except RuntimeError as exc:
        entry["status"] = "error"
        entry["notes"].append(str(exc))
        return entry
    entry["path"] = path
    if path is None:
        entry["status"] = "error"
        entry["notes"].append(
            "上游有多个 Dockerfile，请在 %s 里指明 dockerfile 字段：%s"
            % (project.name + "/upstream.json", ", ".join(candidates) or "（未找到）")
        )
        return entry

    try:
        upstream_text = gh.raw(repo, branch, path)
    except Exception as exc:  # noqa: BLE001 - 网络/HTTP 失败都要变成报告内容
        entry["status"] = "error"
        entry["notes"].append(f"拉取上游 {repo}@{branch}/{path} 失败：{exc}")
        return entry

    ours_text = project.dockerfile.read_text(encoding="utf-8", errors="replace")
    findings, info = compare(upstream_text, ours_text)
    entry["findings"] = findings
    entry["info"] = info
    if findings:
        entry["status"] = "drift"
    return entry


def render(results, today):
    lines = [f"## 上游 Dockerfile 同步检查 — {today}", "", "### 概览", "| 项目 | 状态 | 需跟进变更 |", "|------|------|-----------|"]
    for item in results:
        count = len(item["findings"])
        if item["status"] == "drift":
            mark = "⚠️"
        elif item["status"] == "error":
            mark = "❌"
        elif item["status"] == "skipped":
            mark = "➖"
        else:
            mark = "✅"
        lines.append(f"| {item['project']} | {mark} | {count} |")

    drift = [item for item in results if item["findings"]]
    if drift:
        lines += ["", "### 需跟进详情"]
        for item in drift:
            lines.append(f"**{item['project']}** — ⚠️ {len(item['findings'])} 处")
            base = item["info"].get("base_image")
            if base:
                lines.append(f"- 基础镜像：上游 `{base['upstream']}` / 我方 `{base['ours']}`")
            for finding in item["findings"]:
                lines.append(f"- `{finding['kind']}` {finding['text']}")
            lines.append(
                f"- 上游来源：`{item['repo']}@{item['branch']}/{item.get('path')}`"
            )

    clean = [item["project"] for item in results if item["status"] == "ok"]
    if clean:
        lines += ["", "### 无需跟进"]
        lines.append("、".join(clean) + " — 上游无结构性变更。")

    problems = [item for item in results if item["status"] == "error"]
    if problems:
        lines += ["", "### 检查失败"]
        for item in problems:
            lines.append(f"**{item['project']}** — {'；'.join(item['notes'])}")

    skipped = [item for item in results if item["status"] == "skipped"]
    if skipped:
        lines += ["", "### 不参与上游对比"]
        for item in skipped:
            lines.append(f"- {item['project']}：{'；'.join(item['notes'])}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=None, help="仓库根目录")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--only", action="append", help="只检查指定项目（可重复）")
    parser.add_argument("--date", default=None, help="报告日期 YYYY-MM-DD")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="检查失败（拉取不到上游、清单矛盾）时以非 0 退出；上游有漂移不算失败",
    )
    args = parser.parse_args()

    root = repo_root(args.root)
    gh = GitHub()
    projects = discover(root)
    if args.only:
        wanted = set(args.only)
        missing = wanted - {p.name for p in projects}
        if missing:
            parser.error("没有这些项目：%s" % ", ".join(sorted(missing)))
        projects = [p for p in projects if p.name in wanted]

    results = [inspect(project, gh) for project in projects]
    today = args.date or dt.date.today().isoformat()

    if args.json:
        print(json.dumps({"date": today, "projects": results}, ensure_ascii=False, indent=2))
    else:
        print(render(results, today))

    if args.strict and any(item["status"] == "error" for item in results):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
