"""工作流级健康检查的离线测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check_ci  # noqa: E402


def run(conclusion, run_id=1, status="completed"):
    return {
        "id": run_id,
        "event": "schedule",
        "status": status,
        "conclusion": conclusion,
        "created_at": "2026-11-28T09:51:03Z",
        "html_url": f"https://example/{run_id}",
    }


def job(name, conclusion, steps=(), job_id=1):
    return {
        "id": job_id,
        "name": name,
        "conclusion": conclusion,
        "html_url": f"https://example/job/{job_id}",
        "steps": [
            {"name": step, "conclusion": "failure"} for step in steps
        ],
    }


class FakeGitHub:
    token = None

    def __init__(self, workflows, runs, jobs=None):
        self.workflows = workflows
        self.runs = runs
        self.jobs = jobs or {}

    def json(self, path):
        if path.endswith("/actions/workflows?per_page=100"):
            return {"workflows": self.workflows}
        if "/actions/workflows/" in path and path.endswith("/runs?branch=master&per_page=1"):
            return {"workflow_runs": self.runs}
        if "/actions/runs/" in path and path.endswith("/jobs?per_page=100"):
            run_id = int(path.split("/runs/")[1].split("/")[0])
            return {"jobs": self.jobs.get(run_id, [])}
        raise AssertionError(f"unexpected path: {path}")


def workflow(path, state="active"):
    return {"name": path.rsplit("/", 1)[-1], "path": path, "state": state}


class WorkflowHealthTests(unittest.TestCase):
    def collect(self, workflows, runs, jobs=None, projects=None):
        return check_ci.collect_workflows(
            FakeGitHub(workflows, runs, jobs),
            "a/b",
            "master",
            with_logs=False,
            projects=projects or [],
        )["workflows"]

    def test_disabled_workflow_is_flagged(self):
        entries = self.collect([workflow(".github/workflows/x.yaml", "disabled_manually")], [])
        self.assertEqual(entries[0]["status"], "disabled")

    def test_never_run_workflow_is_flagged(self):
        entries = self.collect([workflow(".github/workflows/x.yaml")], [])
        self.assertEqual(entries[0]["status"], "never-run")

    def test_successful_workflow_is_ok(self):
        entries = self.collect([workflow(".github/workflows/x.yaml")], [run("success")])
        self.assertEqual(entries[0]["status"], "ok")

    def test_project_failure_is_attributed_not_duplicated(self):
        workflows = [workflow(".github/workflows/images-build.yaml")]
        runs = [run("failure")]
        jobs = {1: [job("build (alpha) / build", "failure", ["Publish to Registry"])]}
        entries = self.collect(workflows, runs, jobs, projects=["alpha"])
        self.assertEqual(entries[0]["status"], "failing")
        self.assertTrue(entries[0]["attributed"])
        # 镜像表格已经列过，工作流段落不应再开一节重复列出失败条目。
        text = "\n".join(check_ci.workflow_section({"workflows": entries}))
        self.assertNotIn("### 工作流需处理", text)
        self.assertNotIn("❌", text)

    def test_non_project_failure_is_reported(self):
        workflows = [workflow(".github/workflows/images-build.yaml")]
        runs = [run("failure")]
        jobs = {1: [job("list_all", "failure", ["get all repo"])]}
        entries = self.collect(workflows, runs, jobs, projects=["alpha"])
        text = "\n".join(check_ci.workflow_section({"workflows": entries}))
        self.assertIn("images-build.yaml", text)
        self.assertIn("get all repo", text)

    def test_running_workflow_is_not_an_error(self):
        entries = self.collect(
            [workflow(".github/workflows/x.yaml")], [run(None, status="in_progress")]
        )
        self.assertEqual(entries[0]["status"], "running")
        self.assertEqual(check_ci.workflow_section({"workflows": entries}), [])

    def test_dependabot_workflow_is_skipped(self):
        entries = self.collect([workflow("dynamic/dependabot/update-graph")], [])
        self.assertEqual(entries, [])


if __name__ == "__main__":
    unittest.main()
