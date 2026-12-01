#!/usr/bin/env python3
"""把上游漂移与 Actions 健康检查合成一份报告。

这个脚本是「周检」的唯一事实来源：项目清单来自仓库目录，不用在
autopilot 提示词或 issue 模板里维护任何表格。

用法：
    python3 .github/scripts/report.py                # Markdown
    python3 .github/scripts/report.py --json         # 结构化
    python3 .github/scripts/report.py --skip-ci      # 只跑上游对比（离线可用）
    python3 .github/scripts/report.py --skip-upstream

退出码：0 = 全部正常；1 = 有需要跟进的上游漂移或失败的构建；2 = 检查本身失败。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_ci  # noqa: E402
import check_upstream  # noqa: E402
from docker_images import GitHub, discover, repo_root  # noqa: E402


def build_report(args):
    root = repo_root(args.root)
    gh = GitHub()
    projects = discover(root)
    if args.only:
        projects = [project for project in projects if project.name in set(args.only)]
    names = [project.name for project in projects]

    if args.skip_upstream:
        upstream = {"projects": []}
    else:
        upstream = {"projects": [check_upstream.inspect(project, gh) for project in projects]}
    ci = None
    if not args.skip_ci:
        ci = check_ci.collect(
            gh, args.repo, names, max(1, args.lookback), with_logs=not args.no_logs
        )
        try:
            ci["workflows"] = check_ci.collect_workflows(
                gh, args.repo, "master", with_logs=not args.no_logs, projects=names
            )["workflows"]
        except Exception as exc:  # noqa: BLE001
            ci["workflows"] = []
            ci["workflow_error"] = str(exc)
    return upstream, ci


def summarize(upstream, ci):
    drift = [item for item in upstream["projects"] if item["findings"]]
    upstream_errors = [item for item in upstream["projects"] if item["status"] == "error"]
    failing = []
    missing = []
    workflows_bad = []
    if ci:
        failing = [
            (name, entry)
            for name, entry in ci.get("projects", {}).items()
            if entry["status"] == "failing"
        ]
        verified = [
            (name, entry)
            for name, entry in ci.get("projects", {}).items()
            if entry["status"] == "verified"
        ]
        missing = [
            name
            for name, entry in ci.get("projects", {}).items()
            if entry["status"] == "not-scheduled"
        ]
        workflows_bad = [
            entry
            for entry in ci.get("workflows", [])
            if entry["status"] not in {"ok", "running"} and not entry.get("attributed")
        ]
    else:
        verified = []
    return drift, upstream_errors, failing, missing, workflows_bad, verified


def render(args, upstream, ci, today):
    drift, upstream_errors, failing, missing, workflows_bad, verified = summarize(upstream, ci)
    lines = [f"## docker-images 周检 — {today}", ""]

    counts = {
        "上游漂移": len(drift),
        "构建失败": len(failing),
        "已修复待复核": len(verified),
        "工作流异常": len(workflows_bad),
        "上游检查失败": len(upstream_errors),
        "未排进矩阵": len(missing),
    }
    lines.append(
        "；".join(f"{key} {value} 项" for key, value in counts.items()) or "无异常"
    )
    if ci and ci.get("stale"):
        lines.append("")
        lines.append(
            f"⚠️ 最近一轮 scheduled 构建是 {ci['stale_days']:.0f} 天前，"
            "定时构建可能已停摆（工作流被禁用 / cron 失效 / 仓库长期无活动）。"
        )
    if ci and ci.get("error"):
        lines.append("")
        lines.append(f"⚠️ {ci['error']}")
    if ci and ci.get("workflow_error"):
        lines.append("")
        lines.append(f"⚠️ 工作流级检查失败（不影响镜像级结论）：{ci['workflow_error']}")
    lines.append("")
    lines.append("### 概览")
    lines.append("| 项目 | 上游 | 构建 | 连续失败 |")
    lines.append("|------|------|------|---------|")
    ci_projects = (ci or {}).get("projects", {})
    upstream_by_name = {item["project"]: item for item in upstream["projects"]}
    # 只跑其中一侧时，另一侧按“未检查”呈现，表格仍然是完整的项目清单。
    names = list(upstream_by_name) or sorted(ci_projects)
    for name in names:
        item = upstream_by_name.get(name)
        if item is None:
            up_mark = "—"
        elif item["status"] == "error":
            up_mark = "❌"
        elif item["findings"]:
            up_mark = f"⚠️ {len(item['findings'])}"
        elif item["status"] == "skipped":
            up_mark = "➖"
        else:
            up_mark = "✅"
        if name not in ci_projects:
            ci_mark, streak = "—", "-"
        else:
            entry = ci_projects[name]
            ci_mark = {
                "ok": "✅",
                "failing": "❌",
                "verified": "🧪",
                "not-scheduled": "⚠️",
            }[entry["status"]]
            streak = (
                entry.get("consecutive_failures", 0)
                if entry["status"] in {"failing", "verified"}
                else "-"
            )
        lines.append(f"| {name} | {up_mark} | {ci_mark} | {streak} |")

    if drift or upstream_errors:
        lines += ["", "### 上游需跟进"]
        for item in drift:
            lines.append(f"**{item['project']}** — ⚠️ {len(item['findings'])} 处")
            base = item["info"].get("base_image")
            if base:
                lines.append(f"- 基础镜像：上游 `{base['upstream']}` / 我方 `{base['ours']}`")
            for finding in item["findings"]:
                lines.append(f"- `{finding['kind']}` {finding['text']}")
            lines.append(
                f"- 来源：`{item['repo']}@{item['branch']}/{item.get('path')}`"
            )
        for item in upstream_errors:
            lines.append(f"**{item['project']}** — ❌ {'；'.join(item['notes'])}")

    if failing:
        lines += ["", "### 构建需处理"]
        for name, entry in failing:
            latest = entry["latest"]
            lines.append(
                f"**{name}** — ❌ 连续 {entry.get('consecutive_failures', 0)} 轮失败"
                f"（{latest.get('failed_steps') and '、'.join(latest['failed_steps']) or '未知步骤'}）"
            )
            if latest.get("url"):
                lines.append(f"- 作业：{latest['url']}")
            for line in entry.get("excerpt") or []:
                lines.append(f"- 日志：`{line}`")
            fix = entry.get("fix_commit")
            if fix:
                lines.append(
                    f"- 该目录在失败后有提交 `{fix['sha']}`（{fix['message']}），"
                    "改动要到下一轮定时构建才会被验证；如已手动强制重建成功，可直接关闭本项。"
                )

    if verified:
        lines += ["", "### 已修复，待下一轮定时构建复核"]
        for name, entry in verified:
            fixed = entry.get("fixed_by") or {}
            run = entry.get("verified_by") or {}
            lines.append(
                f"**{name}** — 🧪 定时构建最后一次失败后已修复并手动重建通过"
                f"（`{fixed.get('sha')}` {fixed.get('message')}；验证运行 {run.get('url')}）"
            )

    if missing:
        lines += ["", "### 未排进构建矩阵"]
        lines.append("、".join(missing) + " — 最近几轮的 matrix 里没有这些目录。")

    if ci:
        lines += check_ci.workflow_section({"workflows": ci.get("workflows") or []})

    skipped = [item for item in upstream["projects"] if item["status"] == "skipped"]
    if skipped:
        lines += ["", "### 不参与上游对比"]
        for item in skipped:
            lines.append(f"- {item['project']}：{'；'.join(item['notes'])}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=None)
    parser.add_argument("--repo", default="tsic404/docker-images")
    parser.add_argument("--lookback", type=int, default=3)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--skip-ci", action="store_true")
    parser.add_argument("--skip-upstream", action="store_true")
    parser.add_argument("--no-logs", action="store_true")
    parser.add_argument("--only", action="append")
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    root = repo_root(args.root)
    known = {project.name for project in discover(root)}
    if args.only:
        unknown = set(args.only) - known
        if unknown:
            parser.error("没有这些项目：%s" % ", ".join(sorted(unknown)))

    today = args.date or dt.date.today().isoformat()
    upstream, ci = build_report(args)

    if args.json:
        print(json.dumps(
            {"date": today, "upstream": upstream, "ci": ci},
            ensure_ascii=False, indent=2,
        ))
    else:
        print(render(args, upstream, ci, today))

    drift, upstream_errors, failing, missing, workflows_bad, verified = summarize(upstream, ci)
    if upstream_errors:
        return 2
    if (
        drift
        or failing
        or missing
        or workflows_bad
        or (ci and (ci.get("stale") or ci.get("error") or ci.get("workflow_error")))
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
