"""check_ci 的不联网测试：矩阵归属、连续失败计数、停摆识别、日志摘要。"""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check_ci  # noqa: E402


def iso(days_ago: float) -> str:
    moment = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub:
    token = None

    def __init__(self, runs, jobs, commits=None, dispatches=None):
        self.runs = runs
        self.jobs = jobs
        self.commits = commits or {}
        self.dispatches = dispatches or []

    def json(self, path):
        if "/actions/workflows/image-build.yaml/runs" in path:
            return {"workflow_runs": self.dispatches}
        if "workflows" in path:
            return {"workflow_runs": self.runs}
        if "/commits?" in path:
            return self.commits.get(path.split("path=")[1].split("&")[0], [])
        if "/jobs?" in path:
            run_id = int(path.split("/runs/")[1].split("/")[0])
            return {"jobs": self.jobs.get(run_id, [])}
        run_id = int(path.split("/runs/")[1].split("/")[0])
        return {"jobs": self.jobs.get(run_id, [])}


def job(name, conclusion, steps=None, job_id=1):
    return {
        "id": job_id,
        "name": f"build ({name}) / build",
        "conclusion": conclusion,
        "html_url": f"https://example/{job_id}",
        "steps": [{"name": "init", "conclusion": "success"}]
        + [{"name": s, "conclusion": "failure"} for s in (steps or [])],
    }


class CollectTests(unittest.TestCase):
    def collect(self, runs, jobs, projects=None, with_logs=False, commits=None, dispatches=None):
        gh = FakeGitHub(runs, jobs, commits, dispatches)
        return check_ci.collect(gh, "a/b", projects or ["alpha"], 3, with_logs)

    def test_pass_is_ok(self):
        runs = [{"id": 1, "event": "schedule", "created_at": iso(1), "conclusion": "success", "html_url": "u"}]
        result = self.collect(runs, {1: [job("alpha", "success")]})
        self.assertEqual(result["projects"]["alpha"]["status"], "ok")
        self.assertEqual(result["projects"]["alpha"]["consecutive_failures"], 0)

    def test_consecutive_failures_count_back_until_a_pass(self):
        runs = [
            {"id": 3, "event": "schedule", "created_at": iso(1), "conclusion": "failure", "html_url": "u3"},
            {"id": 2, "event": "schedule", "created_at": iso(4), "conclusion": "failure", "html_url": "u2"},
            {"id": 1, "event": "schedule", "created_at": iso(7), "conclusion": "success", "html_url": "u1"},
        ]
        jobs = {
            3: [job("alpha", "failure", ["detect version"], job_id=13)],
            2: [job("alpha", "failure", ["detect version"], job_id=12)],
            1: [job("alpha", "success", job_id=11)],
        }
        entry = self.collect(runs, jobs)["projects"]["alpha"]
        self.assertEqual(entry["status"], "failing")
        self.assertEqual(entry["consecutive_failures"], 2)
        self.assertEqual(entry["latest"]["failed_steps"], ["detect version"])

    def test_recovered_project_is_not_failing(self):
        runs = [
            {"id": 2, "event": "schedule", "created_at": iso(1), "conclusion": "success", "html_url": "u2"},
            {"id": 1, "event": "schedule", "created_at": iso(4), "conclusion": "failure", "html_url": "u1"},
        ]
        jobs = {2: [job("alpha", "success")], 1: [job("alpha", "failure", ["x"])]}
        entry = self.collect(runs, jobs)["projects"]["alpha"]
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["consecutive_failures"], 0)

    def test_project_missing_from_matrix_is_flagged(self):
        runs = [{"id": 1, "event": "schedule", "created_at": iso(1), "conclusion": "success", "html_url": "u"}]
        entry = self.collect(runs, {1: [job("alpha", "success")]}, ["alpha", "beta"])
        self.assertEqual(entry["projects"]["beta"]["status"], "not-scheduled")

    def test_stale_schedule_is_detected(self):
        runs = [{"id": 1, "event": "schedule", "created_at": iso(30), "conclusion": "success", "html_url": "u"}]
        result = self.collect(runs, {1: [job("alpha", "success")]})
        self.assertTrue(result["stale"])
        self.assertEqual(result["stale_days"], 30.0)

    def test_fresh_schedule_is_not_stale(self):
        runs = [{"id": 1, "event": "schedule", "created_at": iso(1), "conclusion": "success", "html_url": "u"}]
        self.assertFalse(self.collect(runs, {1: [job("alpha", "success")]})["stale"])

    def test_no_scheduled_runs_reports_error(self):
        result = self.collect([], {})
        self.assertIn("error", result)
        self.assertEqual(result["projects"], {})

    def test_render_marks_failures_and_steps(self):
        runs = [{"id": 1, "event": "schedule", "created_at": iso(1), "conclusion": "failure", "html_url": "u"}]
        result = self.collect(runs, {1: [job("alpha", "failure", ["detect version"])]})
        text = check_ci.render(result, "2026-12-01")
        self.assertIn("**alpha** — ❌ 连续 1 轮失败", text)
        self.assertIn("detect version", text)

    def test_commit_after_failure_is_flagged(self):
        runs = [{"id": 1, "event": "schedule", "created_at": iso(3), "conclusion": "failure", "html_url": "u"}]
        commits = {
            "alpha/": [
                {
                    "sha": "abcdef1234567890",
                    "commit": {
                        "message": "fix(alpha): 补依赖\n\n正文",
                        "committer": {"date": iso(1)},
                    },
                }
            ]
        }
        result = self.collect(
            runs, {1: [job("alpha", "failure", ["Publish to Registry"])]}, commits=commits
        )
        entry = result["projects"]["alpha"]
        self.assertEqual(entry["fix_commit"]["sha"], "abcdef1")
        text = check_ci.render(result, "2026-12-01")
        self.assertIn("失败后有提交", text)

    def test_manual_rebuild_success_marks_verified(self):
        runs = [{"id": 1, "event": "schedule", "created_at": iso(3), "conclusion": "failure", "html_url": "u"}]
        commits = {
            "alpha/": [
                {
                    "sha": "abcdef1234567890",
                    "commit": {"message": "fix(alpha): 补依赖", "committer": {"date": iso(2)}},
                }
            ]
        }
        dispatches = [
            {
                "id": 9,
                "status": "completed",
                "conclusion": "success",
                "created_at": iso(1),
                "head_sha": "abcdef1234567890",
                "html_url": "https://example/run/9",
                "display_title": "image build alpha",
            }
        ]
        jobs = {1: [job("alpha", "failure", ["Publish to Registry"])], 9: [job("alpha", "success", job_id=9)]}
        entry = self.collect(runs, jobs, commits=commits, dispatches=dispatches)["projects"]["alpha"]
        self.assertEqual(entry["status"], "verified")
        self.assertEqual(entry["verified_by"]["run_id"], 9)
        text = check_ci.render(self.collect(runs, jobs, commits=commits, dispatches=dispatches), "2026-12-01")
        self.assertIn("已修复，待下一轮定时构建复核", text)
        self.assertNotIn("### 需处理", text)

    def test_bot_version_commit_is_not_a_fix(self):
        runs = [{"id": 1, "event": "schedule", "created_at": iso(3), "conclusion": "failure", "html_url": "u"}]
        commits = {
            "alpha/": [
                {
                    "sha": "deadbeef00",
                    "author": {"login": "github-actions[bot]"},
                    "commit": {
                        "message": "Update version for alpha to 1.2.3",
                        "author": {"name": "github-actions[bot]"},
                        "committer": {"date": iso(2)},
                    },
                }
            ]
        }
        entry = self.collect(runs, {1: [job("alpha", "failure", ["x"])]}, commits=commits)["projects"]["alpha"]
        self.assertEqual(entry["status"], "failing")
        self.assertIsNone(entry.get("fix_commit"))

    def test_manual_rebuild_of_another_image_is_not_evidence(self):
        runs = [{"id": 1, "event": "schedule", "created_at": iso(3), "conclusion": "failure", "html_url": "u"}]
        commits = {
            "alpha/": [
                {
                    "sha": "abcdef1234567890",
                    "commit": {"message": "fix", "committer": {"date": iso(2)}},
                }
            ]
        }
        dispatches = [
            {
                "id": 9,
                "status": "completed",
                "conclusion": "success",
                "created_at": iso(1),
                "head_sha": "abcdef1234567890",
                "html_url": "https://example/run/9",
                "display_title": "image build beta",
            }
        ]
        entry = self.collect(
            runs, {1: [job("alpha", "failure", ["x"])]}, commits=commits, dispatches=dispatches
        )["projects"]["alpha"]
        self.assertEqual(entry["status"], "failing")
        self.assertNotIn("verified_by", entry)


class LogExcerptTests(unittest.TestCase):
    def test_error_lines_are_extracted_and_ansi_stripped(self):
        payload = (
            "job\tUNKNOWN STEP\t\u001b[0;31m[ERROR] 查询云端 x86 版本失败\u001b[0m\n"
            "job\tUNKNOWN STEP\tjq: error (at <stdin>:1): Cannot iterate over null\n"
            "job\tUNKNOWN STEP\tNode.js 20 is deprecated\n"
            "job\tUNKNOWN STEP\t##[error]Process completed with exit code 1.\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "log.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("job.txt", payload)
            raw = archive_path.read_bytes()

        original = check_ci._download
        check_ci._download = lambda gh, url: raw  # type: ignore[assignment]
        try:
            hits = check_ci.job_log_excerpt(FakeGitHub([], {}), "a/b", 1)
        finally:
            check_ci._download = original  # type: ignore[assignment]

        self.assertTrue(any("查询云端 x86 版本失败" in line for line in hits))
        self.assertTrue(any("jq: error" in line for line in hits))
        self.assertFalse(any("deprecated" in line for line in hits))
        self.assertFalse(any("\x1b" in line for line in hits))

    def test_download_failure_becomes_a_note(self):
        original = check_ci._download
        # _download 把网络/HTTP 失败收敛成一句可读说明，报告因此不会因日志
        # 拉不到而中断。
        check_ci._download = lambda gh, url: "（日志不可读：HTTP 403）"  # type: ignore[assignment]
        try:
            hits = check_ci.job_log_excerpt(FakeGitHub([], {}), "a/b", 1)
        finally:
            check_ci._download = original  # type: ignore[assignment]
        self.assertEqual(hits, ["（日志不可读：HTTP 403）"])


if __name__ == "__main__":
    unittest.main()
