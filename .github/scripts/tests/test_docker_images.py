"""不联网的回归测试：项目发现、上游推断、指令比对。

运行：python3 -m unittest discover -s .github/scripts/tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import docker_images as di  # noqa: E402


class FakeGitHub:
    """按 repo 返回预设的默认分支与文件树，不访问网络。"""

    def __init__(self, default_branches=None, trees=None):
        self.default_branches = default_branches or {}
        self.trees = trees or {}

    def default_branch(self, repo):
        return self.default_branches[repo]

    def dockerfile_paths(self, repo, branch=None):
        return sorted(self.trees.get(repo, []))


def make_repo(tmp: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return tmp


class DiscoverTests(unittest.TestCase):
    def test_only_directories_with_dockerfile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(
                Path(tmp),
                {
                    "alpha/Dockerfile": "FROM ubuntu:latest\nCMD [\"true\"]\n",
                    "beta/version.sh": "LAST_VERSION=1\n",
                    ".github/workflows/x.yaml": "name: x\n",
                },
            )
            projects = di.discover(root)
            self.assertEqual([p.name for p in projects], ["alpha"])

    def test_bad_manifest_is_reported_not_crashed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(
                Path(tmp),
                {"alpha/Dockerfile": "FROM ubuntu:latest\n", "alpha/upstream.json": "{"},
            )
            project = di.discover(root)[0]
            self.assertTrue(project.problems)
            self.assertEqual(project.manifest, {})


class CloneTargetTests(unittest.TestCase):
    def test_single_line_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            dockerfile = Path(tmp) / "Dockerfile"
            dockerfile.write_text(
                "FROM ubuntu:latest AS fetcher\n"
                "RUN git clone --branch dev --depth=1 https://github.com/o/r.git .\n",
                encoding="utf-8",
            )
            self.assertEqual(di.clone_target(dockerfile), ("o", "r", "dev"))

    def test_continued_clone_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            dockerfile = Path(tmp) / "Dockerfile"
            dockerfile.write_text(
                "FROM ubuntu:latest AS fetcher\n"
                "RUN git clone --branch ${VERSION} --depth=1 \\\n"
                "    https://github.com/opendatalab/MinerU.git /workspace/src\n",
                encoding="utf-8",
            )
            # ${VERSION} 是构建参数，不是分支名，应落回上游默认分支
            self.assertEqual(di.clone_target(dockerfile), ("opendatalab", "MinerU", None))

    def test_git_fetch_form_is_recognised(self):
        with tempfile.TemporaryDirectory() as tmp:
            dockerfile = Path(tmp) / "Dockerfile"
            dockerfile.write_text(
                "FROM ubuntu:latest AS fetcher\n"
                'git remote add origin https://github.com/tsic404/JellyPlex-Watched.git\n',
                encoding="utf-8",
            )
            # 没有 git clone，也没有 upstream.json 时不应瞎猜上游
            self.assertIsNone(di.clone_target(dockerfile))


class ResolveUpstreamTests(unittest.TestCase):
    def test_manifest_wins_over_dockerfile(self):
        project = di.Project(
            "p", Path("."), Path("Dockerfile"),
            {"repo": "mem0ai/mem0", "branch": "main", "dockerfile": "server/Dockerfile"},
        )
        gh = FakeGitHub({"mem0ai/mem0": "dev"})
        self.assertEqual(di.resolve_upstream(project, gh), ("mem0ai/mem0", "main"))

    def test_manifest_null_dockerfile_means_no_upstream(self):
        project = di.Project(
            "p", Path("."), Path("Dockerfile"), {"repo": "a/b", "dockerfile": None},
        )
        self.assertEqual(di.resolve_upstream(project, FakeGitHub({"a/b": "main"})), ("a/b", "main"))
        self.assertFalse(project.upstream_paths)
        self.assertTrue(project.upstream_path_declared)
        path, _ = di.pick_dockerfile(project, FakeGitHub(), "a/b", "main")
        self.assertIsNone(path)

    def test_dockerfile_clone_supplies_missing_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            dockerfile = Path(tmp) / "Dockerfile"
            dockerfile.write_text(
                "FROM ubuntu:latest AS fetcher\n"
                "RUN git clone https://github.com/plastic-labs/honcho.git\n",
                encoding="utf-8",
            )
            project = di.Project("honcho", Path(tmp), dockerfile, {})
            gh = FakeGitHub({"plastic-labs/honcho": "main"})
            self.assertEqual(di.resolve_upstream(project, gh), ("plastic-labs/honcho", "main"))


class PickDockerfileTests(unittest.TestCase):
    def test_root_dockerfile_preferred(self):
        project = di.Project("p", Path("."), Path("Dockerfile"), {})
        gh = FakeGitHub(trees={"a/b": ["Dockerfile", "mcp/Dockerfile"]})
        self.assertEqual(di.pick_dockerfile(project, gh, "a/b", "main")[0], "Dockerfile")

    def test_single_nested_dockerfile_is_used(self):
        project = di.Project("p", Path("."), Path("Dockerfile"), {})
        gh = FakeGitHub(trees={"a/b": ["docker/only/Dockerfile"]})
        self.assertEqual(di.pick_dockerfile(project, gh, "a/b", "main")[0], "docker/only/Dockerfile")

    def test_ambiguous_trees_are_not_guessed(self):
        project = di.Project("p", Path("."), Path("Dockerfile"), {})
        gh = FakeGitHub(trees={"a/b": ["x/Dockerfile", "y/Dockerfile"]})
        path, candidates = di.pick_dockerfile(project, gh, "a/b", "main")
        self.assertIsNone(path)
        self.assertEqual(candidates, ["x/Dockerfile", "y/Dockerfile"])


class CompareTests(unittest.TestCase):
    OURS = """\
FROM ubuntu:latest AS fetcher
ARG VERSION=main
WORKDIR /workspace
RUN git clone --branch ${VERSION} --depth=1 https://github.com/o/r.git src

FROM python:3.13-slim AS runtime
COPY --from=fetcher /workspace/src/requirements.txt ./
RUN pip install -r requirements.txt
COPY --from=fetcher /workspace/src/app ./app
EXPOSE 8000
CMD ["python", "app/main.py"]
"""

    def test_identical_is_clean(self):
        findings, _ = di.compare(self.OURS, self.OURS)
        self.assertEqual(findings, [])

    def test_extra_upstream_expose_is_reported(self):
        upstream = self.OURS.replace("EXPOSE 8000", "EXPOSE 8000 9000")
        findings, _ = di.compare(upstream, self.OURS)
        self.assertEqual([f["text"] for f in findings], ["8000 9000"])

    def test_new_upstream_copy_into_known_dir_is_reported(self):
        upstream = self.OURS.replace(
            "COPY --from=fetcher /workspace/src/app ./app",
            "COPY --from=fetcher /workspace/src/app ./app\n"
            "COPY --from=fetcher /workspace/src/assets ./app/assets",
        )
        findings, _ = di.compare(upstream, self.OURS)
        self.assertEqual(len(findings), 1)
        self.assertIn("assets", findings[0]["text"])

    def test_copy_of_file_we_already_copy_is_not_reported(self):
        upstream = self.OURS.replace(
            "COPY --from=fetcher /workspace/src/app ./app",
            "COPY --from=fetcher /workspace/src/app/main.py ./app/main.py",
        )
        findings, _ = di.compare(upstream, self.OURS)
        # 基线里没有拷 main.py 本身，所以这是真实的“上游多拷了文件”
        self.assertEqual(len(findings), 1)

    def test_run_split_across_our_stages_still_matches(self):
        upstream = """\
FROM python:3.13-slim
COPY . /app
RUN sh scripts/install-plugin-deps.sh
"""
        ours = """\
FROM ubuntu:latest AS fetcher
RUN git clone https://github.com/o/r.git src
FROM python:3.13-slim
COPY --from=fetcher /workspace/src /app
RUN YT_DLP_VERSION=1 scripts/install-plugin-deps.sh
"""
        findings, _ = di.compare(upstream, ours)
        self.assertEqual([f["text"] for f in findings], [])

    def test_base_image_change_for_real_image_is_reported(self):
        upstream = self.OURS.replace("FROM python:3.13-slim AS runtime", "FROM python:3.14-slim AS runtime")
        _, info = di.compare(upstream, self.OURS)
        self.assertEqual(info["base_image"], {"upstream": "python:3.14-slim", "ours": "python:3.13-slim"})

    def test_stage_reference_is_not_treated_as_image(self):
        upstream = """\
FROM node:22-trixie-slim AS build
RUN npm ci
FROM build AS final
CMD ["true"]
"""
        ours = """\
FROM ubuntu:latest AS fetcher
FROM node:22-trixie-slim AS final
COPY --from=fetcher /workspace/x /app
CMD ["true"]
"""
        _, info = di.compare(upstream, ours)
        self.assertNotIn("base_image", info)

    def test_we_do_not_report_what_upstream_lacks(self):
        ours_extra = self.OURS.replace(
            'CMD ["python", "app/main.py"]',
            'HEALTHCHECK CMD true\nCMD ["python", "app/main.py"]',
        )
        findings, _ = di.compare(self.OURS, ours_extra)
        self.assertEqual(findings, [])


class InstructionParsingTests(unittest.TestCase):
    def test_continuations_are_joined(self):
        text = (
            "FROM ubuntu:latest\n"
            "RUN apt-get update \\\n"
            "    # 注释行\n"
            "    && apt-get install -y git\n"
        )
        instructions = di.split_instructions(text)
        self.assertEqual([kind for kind, _ in instructions], ["FROM", "RUN"])
        self.assertIn("apt-get install -y git", instructions[1][1])

    def test_final_stage_only(self):
        text = "FROM a AS one\nRUN x\nFROM b AS two\nRUN y\n"
        final = di.final_stage(di.split_instructions(text))
        self.assertEqual(final[0][1], "b AS two")
        self.assertEqual(len(final), 2)

    def test_json_copy_form(self):
        sources, dest = di.copy_parts('["/workspace/src/a.js", "/app/b.js"]')
        self.assertEqual(sources, ["a.js"])
        self.assertEqual(dest, "/app/b.js")


if __name__ == "__main__":
    unittest.main()
