"""飞牛版本探测的离线测试，不连接应用中心。"""

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
APPS = {"trimmedia": {"appName": "trim.media"}, "trimmusic": {"appId": 333}}
PRIVATE_MARKER = "private-response-marker"
FAKE_CURL = r'''#!/usr/bin/env python3
import hashlib
import os
import re
import sys
from pathlib import Path

args = sys.argv[1:]
path = "/api/v1/app/list"
assert "https://aps.fnnas.com" + path in args
body = args[args.index("--data-binary") + 1]
assert body == '{"language":"zh-CN"}'
headers = dict(args[index + 1].split(": ", 1) for index, arg in enumerate(args) if arg == "-H")
platform = headers["trim-platform"]
with Path(os.environ["FNOS_CALLS"]).open("a") as calls:
    calls.write(platform + "\n")
authx = re.fullmatch(r"nonce=([0-9]{6})&timestamp=([0-9]{13})&sign=([0-9a-f]{32})", headers["authx"])
assert authx
nonce, timestamp, signature = authx.groups()
content = hashlib.md5(body.encode()).hexdigest()
material = "_".join((os.environ["FNOS_SECRET"], path, nonce, timestamp, content, os.environ["FNOS_APIKEY"]))
assert signature == hashlib.md5(material.encode()).hexdigest()
response = os.environ["FNOS_TEST_" + platform.upper()]
if response == "HTTP_401":
    assert "-fsS" in args
    sys.exit("curl: (22) The requested URL returned error: 401")
print(response)
'''


def app_list(app, version):
    return json.dumps({"code": 0, "data": {"list": [{**app, "lastVersion": version}]}})


class FnosVersionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        curl = self.directory / "curl"
        curl.write_text(FAKE_CURL)
        curl.chmod(0o755)
        self.calls = self.directory / "calls"

    def run_probe(self, image, x86, arm=None, missing=None):
        self.calls.unlink(missing_ok=True)
        env = {
            **os.environ,
            "PATH": f"{self.directory}:{os.environ['PATH']}",
            "FNOS_APIKEY": "fixture-api-key",
            "FNOS_SECRET": "fixture-secret",
            "FNOS_CALLS": str(self.calls),
            "FNOS_TEST_X86": x86,
            "FNOS_TEST_ARM": x86 if arm is None else arm,
        }
        if missing:
            env.pop(missing)
        result = subprocess.run(
            ["bash", str(ROOT / image / "version.sh")], cwd=ROOT, env=env,
            capture_output=True, text=True, timeout=10,
        )
        for marker in (PRIVATE_MARKER, "fixture-api-key", "fixture-secret", "&sign="):
            self.assertNotIn(marker, result.stdout + result.stderr)
        return result

    def assert_failed(self, result, diagnostic, calls):
        self.assertEqual(result.returncode, 1)
        self.assertIn(diagnostic, result.stderr)
        self.assertNotIn("jq:", result.stderr)
        self.assertIn("should_build=false\nbuild_reason=query_failed\n", result.stdout)
        self.assertEqual(self.calls.read_text() if self.calls.exists() else "", calls)

    def test_new_unchanged_and_mismatched_versions(self):
        for image, app in APPS.items():
            script = (ROOT / image / "version.sh").read_text()
            last_version = re.search(r"^LAST_VERSION=(\S+)$", script, re.M).group(1)
            for x86, arm, current, reason in (
                ("999.1.1-2", "999.1.1-2", "999.1.1-2", "new_version"),
                (last_version, last_version, last_version, "unchanged"),
                ("999.1.1-2", "999.1.1-3", last_version, "arch_version_mismatch"),
            ):
                with self.subTest(image=image, reason=reason):
                    result = self.run_probe(image, app_list(app, x86), app_list(app, arm))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"current_version={current}\n", result.stdout)
                    self.assertIn(f"should_build={str(reason == 'new_version').lower()}\n", result.stdout)
                    self.assertIn(f"build_reason={reason}\n", result.stdout)
                    self.assertEqual(self.calls.read_text(), "x86\narm\n")

    def test_each_missing_credential_stops_before_http(self):
        for image, app in APPS.items():
            for credential in ("FNOS_APIKEY", "FNOS_SECRET"):
                with self.subTest(image=image, credential=credential):
                    result = self.run_probe(image, app_list(app, "999.1.1"), missing=credential)
                    self.assert_failed(result, "缺少 FNOS_APIKEY / FNOS_SECRET", "")

    def test_api_http_and_schema_failures(self):
        cases = (
            (json.dumps({"code": 5000, "msg": "invalid sign", "data": None, "debug": PRIVATE_MARKER}), "code=5000"),
            (json.dumps({"code": 17, "msg": PRIVATE_MARKER, "data": {"list": []}}), "返回错误"),
            ('{"code":0,"data":{"list":null}}', "data.list"),
            ('{"code":0,"data":{"list":[]}}', "找不到"),
            (PRIVATE_MARKER, "JSON 对象"),
            ("HTTP_401", "401"),
        )
        for image in APPS:
            for response, diagnostic in cases:
                with self.subTest(image=image, diagnostic=diagnostic):
                    self.assert_failed(self.run_probe(image, response), diagnostic, "x86\n")

    def test_invalid_arm_version_is_a_failure_not_a_mismatch(self):
        for image, app in APPS.items():
            for version in (None, "999.1.1\n" + PRIVATE_MARKER):
                with self.subTest(image=image, version=version):
                    result = self.run_probe(image, app_list(app, "999.1.1"), app_list(app, version))
                    self.assert_failed(result, "非预期的版本号", "x86\narm\n")
