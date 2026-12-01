#!/usr/bin/env python3
"""docker-images 仓库自描述：项目发现、上游解析、Dockerfile 指令抽取。

设计约束：项目清单不写在自动化里，也不写在脚本里。

* 项目 = 仓库里带 Dockerfile 的目录，运行时枚举。
* 上游 = 项目目录下的 upstream.json；没有该文件时，从 Dockerfile 的
  ``git clone`` 行推断 owner/repo/branch，上游 Dockerfile 路径再按上游仓库
  的文件树解析。两者都没有（例如预构建镜像、应用中心取包）就是“无上游
  Dockerfile”，不需要任何中心清单。
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

API = "https://api.github.com"
MANIFEST_NAME = "upstream.json"
CLONE_RE = re.compile(
    r"git\s+clone[^\n]*?https://github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+?)(?:\.git)?(?=[\s\"']|$)",
    re.IGNORECASE,
)
BRANCH_RE = re.compile(r"--branch[=\s]+(?P<branch>[^\s\"'\\]+)")
COMPARE_KINDS = {"FROM", "RUN", "COPY", "ADD", "CMD", "ENTRYPOINT", "EXPOSE"}
COPY_KINDS = {"COPY", "ADD"}


@dataclass
class Project:
    name: str
    path: Path
    dockerfile: Path
    manifest: dict = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    @property
    def upstream_repo(self) -> str | None:
        repo = self.manifest.get("repo")
        return repo or None

    @property
    def upstream_branch(self) -> str | None:
        return self.manifest.get("branch") or None

    @property
    def upstream_paths(self) -> list[str]:
        value = self.manifest.get("dockerfile")
        if value is None:
            return []
        if isinstance(value, str):
            return [] if value.strip().lower() in {"", "none", "null"} else [value]
        return [str(item) for item in value]

    @property
    def upstream_path_declared(self) -> bool:
        """manifest 是否显式声明了上游 Dockerfile 路径（含显式声明“没有”）。"""
        return "dockerfile" in self.manifest


class GitHub:
    def __init__(self, token: str | None = None, timeout: int = 30):
        self.token = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        self.timeout = timeout

    def _request(self, url: str) -> bytes:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "docker-images-sync"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read()

    def json(self, path: str):
        return json.loads(self._request(API + path).decode("utf-8"))

    def text(self, path: str) -> str:
        return self._request(API + path).decode("utf-8", errors="replace")

    def default_branch(self, repo: str) -> str:
        return self.json(f"/repos/{repo}")["default_branch"]

    def dockerfile_paths(self, repo: str, branch: str | None = None) -> list[str]:
        ref = branch or self.default_branch(repo)
        try:
            tree = self.json(f"/repos/{repo}/git/trees/{ref}?recursive=1")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"读取 {repo}@{ref} 文件树失败：HTTP {exc.code}") from exc
        return sorted(
            node["path"]
            for node in tree.get("tree", [])
            if node.get("type") == "blob" and node["path"].rsplit("/", 1)[-1] == "Dockerfile"
        )

    def raw(self, repo: str, branch: str, path: str) -> str:
        return self.text(f"/repos/{repo}/contents/{path}?ref={branch}")


def repo_root(start: Path | None = None) -> Path:
    """返回 docker-images 仓库根目录（脚本位于 <root>/.github/scripts）。"""
    if start is not None:
        return start.resolve()
    return Path(__file__).resolve().parents[2]


def discover(root: Path) -> list[Project]:
    projects = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        dockerfile = entry / "Dockerfile"
        if not dockerfile.is_file():
            continue
        manifest: dict = {}
        manifest_path = entry / MANIFEST_NAME
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                manifest = {}
                projects.append(Project(entry.name, entry, dockerfile, manifest,
                                        [f"{MANIFEST_NAME} 不是合法 JSON：{exc}"]))
                continue
        projects.append(Project(entry.name, entry, dockerfile, manifest))
    return projects


def clone_target(dockerfile: Path) -> tuple[str, str, str | None] | None:
    """从 Dockerfile 的 git clone 行读出 (owner, repo, branch)。"""
    text = dockerfile.read_text(encoding="utf-8", errors="replace")
    # 续行（行尾反斜杠）先拼成一条逻辑行，否则 clone 的 URL 常在第二行。
    statements, buffer = [], []
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if line.endswith("\\"):
            buffer.append(line[:-1].strip())
            continue
        if buffer:
            buffer.append(line.strip())
            statements.append(" ".join(part for part in buffer if part))
            buffer = []
        else:
            statements.append(line)
    if buffer:
        statements.append(" ".join(buffer))
    joined = "\n".join(statements)
    match = CLONE_RE.search(joined)
    if not match:
        return None
    branch = None
    branch_match = BRANCH_RE.search(joined)
    if branch_match:
        branch = branch_match.group("branch")
        if branch.startswith("$"):
            branch = None
    return match.group("owner"), match.group("repo"), branch


def resolve_upstream(project: Project, gh: GitHub) -> tuple[str | None, str | None]:
    """返回 (repo, branch)，两者都为 None 表示无上游 Dockerfile。"""
    if project.manifest.get("repo") is not None:
        repo = project.manifest.get("repo") or None
        if repo is None:
            return None, None
        branch = project.upstream_branch or gh.default_branch(repo)
        return repo, branch
    if "repo" in project.manifest:
        return None, None
    target = clone_target(project.dockerfile)
    if target is None:
        return None, None
    owner, name, branch = target
    repo = f"{owner}/{name}"
    return repo, branch or gh.default_branch(repo)


def pick_dockerfile(project: Project, gh: GitHub, repo: str, branch: str) -> tuple[str | None, list[str]]:
    """确定要对照的上游 Dockerfile 路径；返回 (path, 候选列表)。"""
    if project.upstream_path_declared:
        declared = project.upstream_paths
        return (declared[0], declared) if declared else (None, [])
    candidates = gh.dockerfile_paths(repo, branch)
    if "Dockerfile" in candidates:
        return "Dockerfile", candidates
    if len(candidates) == 1:
        return candidates[0], candidates
    return None, candidates


def split_instructions(text: str) -> list[tuple[str, str]]:
    """把 Dockerfile 切成 (INSTRUCTION, body) 逻辑行，合并反斜杠续行。"""
    result: list[tuple[str, str]] = []
    buffer: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        # 注释行在续行中间被 Dockerfile 解析器整行丢弃，不会截断 RUN。
        if line.lstrip().startswith("#"):
            continue
        if not buffer and not line.strip():
            continue
        if line.endswith("\\"):
            buffer.append(line[:-1].strip())
            continue
        buffer.append(line.strip())
        joined = " ".join(part for part in buffer if part).strip()
        buffer = []
        if not joined:
            continue
        head, _, body = joined.partition(" ")
        result.append((head.upper(), body.strip()))
    if buffer:
        joined = " ".join(buffer).strip()
        head, _, body = joined.partition(" ")
        result.append((head.upper(), body.strip()))
    return result


def final_stage(instructions: list[tuple[str, str]]) -> list[tuple[str, str]]:
    last = -1
    for index, (kind, _) in enumerate(instructions):
        if kind == "FROM":
            last = index
    return instructions[last:] if last >= 0 else instructions


def normalize(text: str) -> str:
    text = re.sub(r"#.*$", "", text)
    text = re.sub(r"\b[0-9a-f]{40,64}\b", "<hash>", text)
    text = re.sub(r"\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*", "<var>", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()


def tokens(text: str) -> set[str]:
    return {tok for tok in re.split(r"[^a-z0-9_.:/-]+", text) if tok}


def script_tokens(text: str) -> set[str]:
    """RUN 里像脚本/路径的记号，用来识别“同一个脚本换了调用方式”。"""
    return {tok for tok in tokens(text) if "/" in tok or tok.endswith((".sh", ".py"))}


def base_image(body: str) -> str:
    body = re.sub(r"--platform=\S+", "", body)
    image = body.split(" AS ")[0].split(" as ")[0].strip()
    return normalize(image)


def copy_parts(body: str) -> tuple[list[str], str | None]:
    """返回 COPY/ADD 的 (源 basename 列表, 目标路径)；解析不了时目标为 None。"""
    body = re.sub(r"--\S+", "", body).strip()
    # 上游常见 JSON 数组形式：COPY ["a", "b", "/dest"]
    if body.startswith("["):
        try:
            items = json.loads(body)
        except json.JSONDecodeError:
            items = []
    else:
        items = body.split()
    parts = [str(item) for item in items]
    if len(parts) < 2:
        return [p.rsplit("/", 1)[-1] for p in parts], None
    dest = normalize(parts[-1].rstrip("/") or "/")
    sources = [part.rsplit("/", 1)[-1] for part in parts[:-1] if not part.endswith("/")]
    return sources, dest


def compare(upstream_text: str, ours_text: str) -> tuple[list[dict], dict]:
    """只报告“上游有、我们没有”的结构性指令。"""
    upstream_all = split_instructions(upstream_text)
    ours_all = split_instructions(ours_text)
    upstream = final_stage(upstream_all)
    # 我方用两阶段构建，上游的一条 runtime 指令可能落在我们的任一阶段；
    # 按阶段配对会天然错位，所以比对时对我方所有阶段取并集。
    ours = ours_all

    ours_by_kind: dict[str, list[str]] = {}
    ours_destinations: set[str] = set()
    ours_sources: set[str] = set()
    for kind, body in ours:
        if kind in COMPARE_KINDS:
            ours_by_kind.setdefault(kind, []).append(normalize(body))
        if kind in COPY_KINDS:
            sources, dest = copy_parts(body)
            ours_sources.update(sources)
            if dest:
                ours_destinations.add(dest)

    findings: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for kind, body in upstream:
        if kind not in COMPARE_KINDS:
            continue
        if kind == "FROM":
            continue
        normalized = normalize(body)
        if not normalized:
            continue
        if kind in COPY_KINDS:
            sources, dest = copy_parts(body)
            if dest is None:
                continue
            # `COPY . /app` 是“构建上下文即源码”的写法，我们统一用 fetcher 阶段
            # 提供源码，属于已知故意差异，不算上游新增。
            if not sources or all(src in {".", "..", ""} for src in sources):
                continue
            # 目标目录一致、且源文件名我们都拷过，才算同一条指令。
            # 只看目标会漏掉“往同一目录新增文件”这一类上游变更。
            if dest in ours_destinations and all(src in ours_sources for src in sources):
                continue
            key = (kind, dest + " <- " + ",".join(sorted(sources)))
            if key in seen:
                continue
            seen.add(key)
            findings.append({"kind": kind, "text": truncate(body), "reason": "upstream-only-copy"})
            continue

        candidates = ours_by_kind.get(kind, [])
        upstream_tokens = tokens(normalized)
        upstream_scripts = script_tokens(normalized)
        matched = False
        for candidate in candidates:
            if candidate == normalized:
                matched = True
                break
            candidate_tokens = tokens(candidate)
            if not upstream_tokens or not candidate_tokens:
                continue
            # 上游的一条 RUN 在我们这里常常被拆开或加了前缀参数
            # （例如 install-plugin-deps.sh 前面多了环境变量）；
            # 只要引用了同一个脚本/路径，就认为已在跟进范围内。
            if upstream_scripts & script_tokens(candidate):
                matched = True
                break
            overlap = len(upstream_tokens & candidate_tokens) / len(upstream_tokens)
            if overlap >= 0.8:
                matched = True
                break
        if matched:
            continue
        key = (kind, normalized)
        if key in seen:
            continue
        seen.add(key)
        findings.append({"kind": kind, "text": truncate(body), "reason": "upstream-only"})

    info: dict = {}
    upstream_from = runtime_image(upstream_all)
    ours_from = runtime_image(ours_all)
    if upstream_from and ours_from and upstream_from != ours_from:
        info["base_image"] = {"upstream": upstream_from, "ours": ours_from}
    return findings, info


def stage_name(body: str) -> str | None:
    match = re.search(r"\bas\s+([\w.-]+)\s*$", body.strip(), re.IGNORECASE)
    return match.group(1).lower() if match else None


def runtime_image(instructions: list[tuple[str, str]]) -> str | None:
    """最终阶段真正引用的基础镜像；`FROM <stage>` 形状的引用会被跳过。"""
    names = {stage_name(body) for kind, body in instructions if kind == "FROM"}
    names.discard(None)
    froms = [body for kind, body in instructions if kind == "FROM"]
    for body in reversed(froms):
        image = base_image(body)
        if image and image not in names:
            return image
    return None


def truncate(text: str, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"
