"""report.py 的渲染测试：两侧状态的各种组合都要能画出来，不抛异常。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import report  # noqa: E402


def upstream(projects):
    return {"projects": projects}


def project(name, findings=(), status="ok", notes=(), info=None, repo="a/b", branch="main", path="Dockerfile"):
    return {
        "project": name,
        "status": status,
        "findings": list(findings),
        "notes": list(notes),
        "info": info or {},
        "repo": repo,
        "branch": branch,
        "path": path,
    }


def ci(projects, workflows=None):
    return {"projects": projects, "workflows": workflows or []}


def ci_entry(status, streak=3):
    entry = {
        "project": "x",
        "status": status,
        "history": [],
        "consecutive_failures": streak,
        "latest": {
            "run_id": 1,
            "failed_steps": ["Publish to Registry"],
            "url": "https://example/1",
        },
    }
    if status == "verified":
        entry["fixed_by"] = {"sha": "abcdef1", "message": "fix(x): 修一下"}
        entry["verified_by"] = {"url": "https://example/run/9"}
    return entry


class RenderTests(unittest.TestCase):
    def render(self, up, ci_data):
        return report.render(SimpleNamespace(), up, ci_data, "2026-12-01")

    def test_all_good(self):
        text = self.render(
            upstream([project("alpha")]),
            ci({"alpha": {**ci_entry("ok"), "consecutive_failures": 0}}),
        )
        self.assertIn("| alpha | ✅ | ✅ | - |", text)

    def test_drift_is_reported(self):
        finding = {"kind": "RUN", "text": "apt-get install -y curl"}
        text = self.render(
            upstream([project("alpha", findings=[finding])]),
            ci({"alpha": {**ci_entry("ok"), "consecutive_failures": 0}}),
        )
        self.assertIn("⚠️ 1", text)
        self.assertIn("apt-get install -y curl", text)

    def test_verified_build_is_not_counted_as_failing(self):
        text = self.render(
            upstream([project("alpha")]),
            ci({"alpha": ci_entry("verified")}),
        )
        self.assertIn("| alpha | ✅ | 🧪 | 3 |", text)
        self.assertIn("构建失败 0 项；已修复待复核 1 项", text)
        self.assertIn("已修复，待下一轮定时构建复核", text)
        self.assertNotIn("### 构建需处理", text)

    def test_upstream_error_alone_renders(self):
        text = self.render(
            upstream([project("alpha", status="error", notes=["读取上游失败：HTTP 404"])]),
            ci({"alpha": ci_entry("ok")}),
        )
        self.assertIn("读取上游失败", text)

    def test_workflow_failure_is_rendered(self):
        workflows = [
            {
                "name": "weekly check",
                "path": ".github/workflows/weekly-check.yaml",
                "status": "failing",
                "latest": {"url": "https://example/run/1", "created_at": "2026-12-01"},
                "failed_jobs": [{"name": "check", "steps": ["run report"]}],
            }
        ]
        text = self.render(
            upstream([project("alpha")]),
            ci({"alpha": ci_entry("ok")}, workflows),
        )
        self.assertIn("工作流需处理", text)
        self.assertIn("weekly-check.yaml", text)

    def test_skip_ci(self):
        text = self.render(upstream([project("alpha")]), None)
        self.assertIn("| alpha | ✅ | — | - |", text)


class SummaryTests(unittest.TestCase):
    def test_verified_is_separate_from_failing(self):
        drift, errors, failing, missing, workflows_bad, verified = report.summarize(
            upstream([]), ci({"a": ci_entry("verified"), "b": ci_entry("failing")})
        )
        self.assertEqual([name for name, _ in failing], ["b"])
        self.assertEqual([name for name, _ in verified], ["a"])
        self.assertEqual((drift, errors, missing, workflows_bad), ([], [], [], []))


if __name__ == "__main__":
    unittest.main()
