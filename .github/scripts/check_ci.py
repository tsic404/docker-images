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
# Dependabot 的依赖图工作流由 GitHub 托管，失败与镜像无关，不计入健康检查。
LIBRARY_WORKFLOWS = {"dynamic/dependabot/update-graph"}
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
BUILD_JOB_RE = re.compile(r"build \((?P<name>.+?)\) / ")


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
    raw = _download(gh, f"https://api.github.com/repos/{repo}/actions/jobs/{job_id}/logs")
    if isinstance(raw, str):
        return [raw]
    text = _decode_logs(raw)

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


def _decode_logs(raw: bytes) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        # 有的代理会直接返回文本日志
        return raw.decode("utf-8", errors="replace")
    return "\n".join(
        archive.read(name).decode("utf-8", errors="replace") for name in archive.namelist()
    )


def run_image(gh: GitHub, repo: str, run: dict, cache: dict | None = None) -> str | None:
    """确定一次 image-build 运行构建的是哪个镜像。

    新运行的 run-name 是 `image build <project>`；此前创建的老运行没有这段
    信息，只能从日志里找 `case-string-case-action` 的 `string:` 输入。
    """
    title = run.get("display_title") or ""
    parts = title.split(" ")
    if len(parts) >= 3 and parts[0] == "image" and parts[1] == "build":
        return parts[-1]
    cache = cache if cache is not None else {}
    run_id = run.get("id")
    if run_id in cache:
        return cache[run_id]
    jobs = github_get(gh, f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
    name = None
    for job in jobs.get("jobs", []):
        if job.get("conclusion") != "success" or not job.get("id"):
            continue
        raw = _download(gh, f"https://api.github.com/repos/{repo}/actions/jobs/{job['id']}/logs")
        if isinstance(raw, str):
            continue
        for line in _decode_logs(raw).splitlines():
            # 日志行形如 `build\tRun ...\t2026-…Z   string: trimmusic`，
            # 前面还有 job/step/时间戳，不能按行首匹配。
            match = re.search(r"(?:^|\s)string:\s*(\S+)\s*$", ANSI_RE.sub("", line))
            if match:
                name = match.group(1)
                break
        if name:
            break
    cache[run_id] = name
    return name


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
            match = BUILD_JOB_RE.match(job.get("name", ""))
            if match:
                mapping[match.group("name")] = job
        jobs_by_run[run["id"]] = mapping

    dispatch_cache: dict = {}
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
            fixed = commit_since(gh, repo, f"{name}/", entry["latest"])
            verified = None
            if fixed:
                verified = manual_success(
                    gh, repo, name, entry["latest"]["created_at"], dispatch_cache
                )
            if verified:
                entry["status"] = "verified"
                entry["fixed_by"] = fixed
                entry["verified_by"] = verified
            else:
                entry["fix_commit"] = fixed
        result["projects"][name] = entry
    return result


def is_bot_commit(commit: dict) -> bool:
    """Actions 自己提交的版本记录不是修复，不能算作“已处理”。"""
    author = (commit.get("author") or {}).get("login") or ""
    name = (commit.get("commit", {}).get("author") or {}).get("name") or ""
    return author.endswith("[bot]") or name.endswith("[bot]")


def commit_since(gh: GitHub, repo: str, path: str, after: dict) -> dict | None:
    """失败之后该目录有没有新提交——有就说明修了但还没被定时构建验证。

    周检每周才跑一次，失败运行往往比修复提交更早；不标出来的话，报告会一直
    复述已经修过的问题，读的人也就不会再去关它。
    """
    created = after.get("created_at")
    if not created:
        return None
    payload = github_get(
        gh,
        f"/repos/{repo}/commits?path={path}&since={created}&per_page=10",
    )
    commits = payload if isinstance(payload, list) else []
    commits = [commit for commit in commits if not is_bot_commit(commit)]
    if not commits:
        return None
    commit = commits[0]
    return {
        "sha": (commit.get("sha") or "")[:7],
        "full_sha": commit.get("sha") or "",
        "date": (commit.get("commit", {}).get("committer", {}) or {}).get("date"),
        "message": (commit.get("commit", {}).get("message") or "").splitlines()[0],
    }


def manual_success(
    gh: GitHub, repo: str, project: str, after: str, cache: dict | None = None
) -> dict | None:
    """失败之后有没有该镜像的手动重建成功——有就说明已经修好并验证过。

    scheduled 构建 3 天一轮，手动 `workflow_dispatch` 是修完之后立刻验证的
    主要手段；不认这条证据，报告会一直把已修好的项目报成红的。
    """
    cache = cache if cache is not None else {}
    if "runs" not in cache:
        payload = github_get(
            gh,
            f"/repos/{repo}/actions/workflows/image-build.yaml/runs"
            "?event=workflow_dispatch&branch=master&per_page=30",
        )
        cache["runs"] = [
            run
            for run in payload.get("workflow_runs", [])
            if run.get("status") == "completed"
            and run.get("conclusion") == "success"
        ]

    # run-name 是 `image build <project>`；没有这段信息的老运行从日志里认，
    # 认不出来就不认，绝不能把别的项目的成功算到它头上。
    names: dict = {}
    for run in cache["runs"]:
        if (run.get("created_at") or "") <= after:
            continue
        if run_image(gh, repo, run, names) != project:
            continue
        return {
            "run_id": run["id"],
            "url": run.get("html_url"),
            "created_at": run.get("created_at"),
            "sha": (run.get("head_sha") or "")[:7],
        }
    return None


def collect_workflows(
    gh: GitHub,
    repo: str,
    branch: str = "master",
    with_logs: bool = True,
    projects: list[str] | None = None,
):
    """工作流级健康检查：镜像迭代之外，workflow 自己红了/被禁用也要有人管。

    镜像级检查只看 scheduled「build all images」里的 job，覆盖不到
    「某个 workflow 整体失败」「workflow 被禁用」「新加的 workflow 从没跑过」
    这类问题——它们同样会让自动化悄悄失效。
    """
    payload = github_get(gh, f"/repos/{repo}/actions/workflows?per_page=100")
    entries = []
    for workflow in payload.get("workflows", []):
        path = workflow.get("path", "")
        if path in LIBRARY_WORKFLOWS:
            continue
        entry = {
            "name": workflow.get("name") or path,
            "path": path,
            "state": workflow.get("state"),
            "status": "ok",
        }
        if entry["state"] != "active":
            entry["status"] = "disabled"
            entries.append(entry)
            continue
        runs = github_get(
            gh,
            f"/repos/{repo}/actions/workflows/{path.rsplit('/', 1)[-1]}/runs"
            f"?branch={branch}&per_page=1",
        ).get("workflow_runs", [])
        if not runs:
            entry["status"] = "never-run"
            entries.append(entry)
            continue
        run = runs[0]
        entry["latest"] = {
            "id": run["id"],
            "conclusion": run.get("conclusion"),
            "event": run.get("event"),
            "created_at": run.get("created_at"),
            "url": run.get("html_url"),
        }
        if run.get("status") != "completed":
            entry["status"] = "running"
            entries.append(entry)
            continue
        if run.get("conclusion") == "failure":
            entry["status"] = "failing"
            jobs = github_get(gh, f"/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")
            failed = [
                job
                for job in jobs.get("jobs", [])
                if job.get("conclusion") == "failure"
            ]
            entry["failed_jobs"] = [
                {
                    "name": job.get("name"),
                    "url": job.get("html_url"),
                    "steps": [
                        step.get("name")
                        for step in job.get("steps", [])
                        if step.get("conclusion") == "failure"
                    ],
                }
                for job in failed
            ]
            known = set(projects or [])
            owners = {
                match.group("name")
                for job in failed
                if (match := BUILD_JOB_RE.match(job.get("name") or ""))
            }
            # 项目级 job 红了，镜像表格里已经逐条列出；工作流级只在
            # 「失败点不属于任何一个项目」时才是新增信息（比如 list_all、
            # 上传报告、开 issue 这些步骤挂了）。
            entry["attributed"] = bool(owners) and owners <= known
            if with_logs and failed:
                entry["excerpt"] = job_log_excerpt(gh, repo, failed[0].get("id"))
        entries.append(entry)
    return {"workflows": entries}


WORKFLOW_MARKS = {
    "ok": "✅",
    "failing": "❌",
    "disabled": "🚫",
    "never-run": "⚠️",
    "running": "⏳",
}


def workflow_section(result: dict) -> list[str]:
    """把工作流级检查渲染成 Markdown 片段；无异常时只留一行。"""
    workflows = result.get("workflows") or []
    if not workflows:
        return []
    abnormal = [
        w
        for w in workflows
        if w["status"] not in {"ok", "running"} and not w.get("attributed")
    ]
    if not abnormal:
        if any(w["status"] == "running" for w in workflows):
            return []
        attributed = [w for w in workflows if w.get("attributed")]
        if attributed:
            names = "、".join(f"`{w['path']}`" for w in attributed)
            return ["", f"工作流：{names} 的失败均来自上表已列出的项目，没有独立的工作流故障。"]
        return ["", f"工作流：{len(workflows)} 个全部正常（最近的运行均成功）。"]

    lines = ["", "### 工作流需处理", "| 工作流 | 状态 | 最近一次 |", "|--------|------|---------|"]
    for item in abnormal:
        latest = item.get("latest") or {}
        when = latest.get("created_at") or "-"
        lines.append(f"| `{item['path']}` | {WORKFLOW_MARKS[item['status']]} | {when} |")
    for item in abnormal:
        latest = item.get("latest") or {}
        if item["status"] == "failing":
            lines.append(f"**{item['name']}** — ❌ 最近一次运行失败")
            if latest.get("url"):
                lines.append(f"- 运行：{latest['url']}")
            for job in item.get("failed_jobs") or []:
                steps = "、".join(job.get("steps") or []) or "（未知）"
                lines.append(f"- 作业 `{job.get('name')}` 失败步骤：{steps}")
            for line in item.get("excerpt") or []:
                lines.append(f"- 日志：`{line}`")
        elif item["status"] == "disabled":
            lines.append(f"**{item['name']}** — 🚫 工作流已被禁用，不会再自动运行。")
        elif item["status"] == "never-run":
            lines.append(f"**{item['name']}** — ⚠️ 从没有运行记录。")
    return lines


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
        mark = {
            "ok": "✅",
            "failing": "❌",
            "verified": "🧪",
            "not-scheduled": "⚠️",
        }[status]
        latest = entry.get("latest") or {}
        steps = "、".join(latest.get("failed_steps") or []) or "-"
        streak = entry.get("consecutive_failures", 0)
        lines.append(
            f"| {name} | {mark} | {streak if status in {'failing', 'verified'} else '-'} | "
            f"{steps if status != 'verified' else '已手动重建通过'} |"
        )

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
            fix = entry.get("fix_commit")
            if fix:
                lines.append(
                    f"- 该目录在失败后有提交 `{fix['sha']}`（{fix['message']}），"
                    "改动要到下一轮定时构建才会被验证；如已手动强制重建成功，可直接关闭本项。"
                )

    verified = {k: v for k, v in result["projects"].items() if v["status"] == "verified"}
    if verified:
        lines += ["", "### 已修复，待下一轮定时构建复核"]
        for name, entry in verified.items():
            fixed = entry.get("fixed_by") or {}
            run = entry.get("verified_by") or {}
            lines.append(
                f"**{name}** — 🧪 定时构建最后一次失败后已修复并手动重建通过"
                f"（`{fixed.get('sha')}` {fixed.get('message')}；验证运行 {run.get('url')}）"
            )

    missing = [k for k, v in result["projects"].items() if v["status"] == "not-scheduled"]
    if missing:
        lines += ["", "### 没有被排进矩阵"]
        lines.append("、".join(missing) + " — 最近几轮的 matrix 里没有这些项目。")
    lines += workflow_section(result)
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
    with_logs = not args.no_logs
    result = collect(gh, args.repo, names, max(1, args.lookback), with_logs)
    try:
        workflows = collect_workflows(gh, args.repo, args.branch, with_logs, names)
    except Exception as exc:  # noqa: BLE001
        # 工作流级检查是补充信息，接口异常不应该把镜像级结论也一起吞掉。
        workflows = {"workflows": [], "workflow_error": str(exc)}
    result["workflows"] = workflows["workflows"]
    if workflows.get("workflow_error"):
        result["workflow_error"] = workflows["workflow_error"]
    today = args.date or dt.date.today().isoformat()
    result["date"] = today

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render(result, today))

    # verified = 定时构建的最后一次失败之后已修复、且手动重建跑绿，属于已处理；
    # 只有下一次定时构建仍然失败时才会重新算成 failing。
    unmet = any(
        entry["status"] in {"failing", "not-scheduled"}
        for entry in result["projects"].values()
    )
    workflow_bad = any(
        entry["status"] not in {"ok", "running"} and not entry.get("attributed")
        for entry in result["workflows"]
    )
    return 1 if unmet or workflow_bad or "error" in result or "workflow_error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
