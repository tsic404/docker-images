#!/usr/bin/env python3
"""GitHub Actions 健康检查：找出“构建一直红着但没人管”的项目。

项目清单来自仓库目录（与 check_upstream.py 同一套发现逻辑），不写死。
对每个项目，在最近的若干次 scheduled「build all images」运行里找它的 job，
报告：失败在哪个 step、失败原因摘要、连续失败了几轮、是否根本没被排进矩阵。

用法：
    python3 .github/scripts/check_ci.py                       # Markdown
    python3 .github/scripts/check_ci.py --json                # 结构化
    python3 .github/scripts/check_ci.py --lookback 3          # 看最近 3 轮
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import re
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from docker_images import GitHub, discover, repo_root  # noqa: E402

WORKFLOW_FILE = "images-build.yaml"
ERROR_RE = re.compile(
    r"(##\[error\]|ERROR:|error:|npm error|ERROR \[|failed to solve|"
    r"did not complete successfully|invalid sign|Cannot find module|"
    r"process completed with exit code|jq: error|\[ERROR\]|Traceback \()",
)
IGNORE_RE = re.compile(
    r"(Node\.js 20 is deprecated|DEP0\d+|punycode|Set up job|Post job cleanup|"
    r"policy-rc\.d denied|Removing builder|Cleaning up)",
)
MAX_LOG_LINES = 6
MAX_LOG_BYTES = 8 * 1024 * 1024
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
STALE_AFTER_DAYS = 10


def github_get(gh: GitHub, path: str):
    return gh.json(path)


def recent_runs(gh: GitHub, repo: str, workflow: str, limit: int, branch: str = "master"):
    payload = github_get(
        gh, f"/repos/{repo}/actions/workflows/{workflow}/runs?branch={branch}&per_page=100"
    )
    runs = [
        run for run in payload.get("workflow_runs", []) if run.get("event") == "schedule"
    ]
    return runs[:limit]


def job_log_excerpt(gh: GitHub, repo: str, job_id: int) -> list[str]:
    """拉取 job 日志（zip），返回若干条错误行。失败时返回占位说明。"""
    url = f"https://api.github.com/repos/{repo}/actions/jobs/{job_id}/logs"
    raw = _download(gh, url)
    if isinstance(raw, str):
        return [raw]

    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        # 有的代理会直接返回文本日志
        text = raw.decode("utf-8", errors="replace")
    else:
        chunks = []
        for name in archive.namelist():
            chunks.append(archive.read(name).decode("utf-8", errors="replace"))
        text = "\n".join(chunks)

    hits: list[str] = []
    for line in text.splitlines():
        line = ANSI_RE.sub("", re.sub(r"^\S+\s+", "", line)).strip()
        if not line or IGNORE_RE.search(line):
            continue
        if ERROR_RE.search(line):
            line = truncate(line, 200)
            if line not in hits:
                hits.append(line)
        if len(hits) >= MAX_LOG_LINES:
            break
    return hits


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _download(gh: GitHub, url: str) -> bytes | str:
    """下载日志，手动跟随重定向。

    日志实际存放在对象存储的签名 URL 上；把 Authorization 一起带过去会被
    拒绝（401），所以重定向后的请求必须去掉它。urllib 默认跟随重定向时不会
    丢掉自定义头，因此这里自己处理。
    """
    opener = urllib.request.build_opener(_NoRedirect)
    target = url
    authorized = True
    for _ in range(5):
        headers = {"User-Agent": "docker-images-sync", "Accept": "application/vnd.github+json"}
        if authorized and gh.token:
            headers["Authorization"] = f"Bearer {gh.token}"
        req = urllib.request.Request(target, headers=headers)
        try:
            with opener.open(req, timeout=60) as resp:
                return resp.read(MAX_LOG_BYTES)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get("Location")
                if not location:
                    return f"（日志下载被重定向但缺少 Location：HTTP {exc.code}）"
                target = location
                authorized = False  # 签名 URL 自带鉴权，再加 Bearer 会 401
                continue
            return f"（日志不可读：HTTP {exc.code}）"
        except Exception as exc:  # noqa: BLE001
            return f"（日志不可读：{exc}）"
    return "（日志重定向次数过多）"


def truncate(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def collect(gh: GitHub, repo: str, projects: list[str], lookback: int, with_logs: bool):
    runs = recent_runs(gh, repo, WORKFLOW_FILE, lookback)
    result = {
        "repo": repo,
        "workflow": WORKFLOW_FILE,
        "runs": [
            {
                "id": run["id"],
                "created_at": run["created_at"],
                "conclusion": run.get("conclusion"),
                "url": run.get("html_url"),
            }
            for run in runs
        ],
        "projects": {},
    }
    if not runs:
        result["error"] = "没有找到 scheduled 运行记录（工作流可能未启用或未按计划触发）"
        return result

    newest_at = dt.datetime.fromisoformat(runs[0]["created_at"].replace("Z", "+00:00"))
    age_days = (dt.datetime.now(dt.timezone.utc) - newest_at).total_seconds() / 86400
    result["stale_days"] = round(age_days, 1)
    result["stale"] = age_days > STALE_AFTER_DAYS

    jobs_by_run: dict[int, dict[str, dict]] = {}
    for run in runs:
        jobs = github_get(gh, f"/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")
        mapping: dict[str, dict] = {}
        for job in jobs.get("jobs", []):
            match = re.match(r"build \((?P<name>.+?)\) / ", job.get("name", ""))
            if match:
                mapping[match.group("name")] = job
        jobs_by_run[run["id"]] = mapping

    for name in projects:
        entry = {"project": name, "history": [], "consecutive_failures": 0, "status": "ok"}
        for run in runs:
            job = jobs_by_run[run["id"]].get(name)
            if job is None:
                continue
            failed_steps = [
                step
                for step in job.get("steps", [])
                if step.get("conclusion") == "failure"
            ]
            record = {
                "run_id": run["id"],
                "created_at": run["created_at"],
                "conclusion": job.get("conclusion"),
                "url": job.get("html_url"),
                "failed_steps": [step.get("name") for step in failed_steps],
            }
            entry["history"].append(record)
        if not entry["history"]:
            entry["status"] = "not-scheduled"
            result["projects"][name] = entry
            continue

        entry["latest"] = entry["history"][0]
        for record in entry["history"]:
            if record["conclusion"] == "failure":
                entry["consecutive_failures"] += 1
            else:
                break
        if entry["latest"]["conclusion"] == "failure":
            entry["status"] = "failing"
            if with_logs:
                job = jobs_by_run[entry["latest"]["run_id"]].get(name) or {}
                if job.get("id"):
                    entry["excerpt"] = job_log_excerpt(gh, repo, job["id"])
        result["projects"][name] = entry
    return result


def render(result: dict, today: str) -> str:
    lines = [f"## GitHub Actions 健康检查 — {today}", ""]
    runs = result.get("runs", [])
    if not runs:
        lines.append(f"**{result.get('error', '无 scheduled 运行记录')}**")
        return "\n".join(lines)

    newest = runs[0]
    lines += [
        f"最近一轮：`{newest['conclusion']}` @ {newest['created_at']}（{newest['url']}）",
        f"检查范围：最近 {len(runs)} 轮 scheduled 运行",
    ]
    # 计划构建停摆（被禁用、cron 失效、仓库 60 天无活动）不会留下失败记录，
    # 只按 conclusion 判断会读成“最近一轮失败”，所以单独提示。
    if result.get("stale"):
        lines += [
            "",
            f"⚠️ 最近一轮 scheduled 构建已是 {result['stale_days']:.0f} 天前，"
            "工作流可能已被禁用或不再按计划触发。",
        ]
    lines += [
        "",
        "### 概览",
        "| 项目 | 状态 | 连续失败 | 失败步骤 |",
        "|------|------|---------|---------|",
    ]
    for name, entry in result["projects"].items():
        status = entry["status"]
        mark = {"ok": "✅", "failing": "❌", "not-scheduled": "⚠️"}[status]
        latest = entry.get("latest") or {}
        steps = "、".join(latest.get("failed_steps") or []) or "-"
        streak = entry.get("consecutive_failures", 0)
        lines.append(f"| {name} | {mark} | {streak if status == 'failing' else '-'} | {steps} |")

    failing = {k: v for k, v in result["projects"].items() if v["status"] == "failing"}
    if failing:
        lines += ["", "### 需处理"]
        for name, entry in failing.items():
            latest = entry["latest"]
            streak = entry.get("consecutive_failures", 0)
            lines.append(f"**{name}** — ❌ 连续 {streak} 轮失败")
            lines.append(f"- 失败步骤：{'、'.join(latest.get('failed_steps') or []) or '（未知）'}")
            if latest.get("url"):
                lines.append(f"- 作业：{latest['url']}")
            for line in entry.get("excerpt") or []:
                lines.append(f"- 日志：`{line}`")

    missing = [k for k, v in result["projects"].items() if v["status"] == "not-scheduled"]
    if missing:
        lines += ["", "### 没有被排进矩阵"]
        lines.append("、".join(missing) + " — 最近几轮的 matrix 里没有这些项目。")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=None)
    parser.add_argument("--repo", default="tsic404/docker-images")
    parser.add_argument("--branch", default="master")
    parser.add_argument("--lookback", type=int, default=3)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-logs", action="store_true")
    parser.add_argument("--only", action="append")
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    root = repo_root(args.root)
    names = [project.name for project in discover(root)]
    if args.only:
        wanted = set(args.only)
        missing = wanted - set(names)
        if missing:
            parser.error("没有这些项目：%s" % ", ".join(sorted(missing)))
        names = [name for name in names if name in wanted]

    gh = GitHub()
    result = collect(
        gh,
        args.repo,
        names,
        max(1, args.lookback),
        with_logs=not args.no_logs,
    )
    today = args.date or dt.date.today().isoformat()
    result["date"] = today

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render(result, today))

    failing = any(entry["status"] != "ok" for entry in result["projects"].values())
    return 1 if failing or "error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
