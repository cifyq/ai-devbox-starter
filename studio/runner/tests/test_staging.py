from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import JobError
import staging


REVISION = "a" * 40


class StagingFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        status, revision, body = {
            "/version": (200, REVISION, b"ready"),
            "/health": (200, REVISION, b'{"healthy":true}'),
            "/wrong-app": (200, "b" * 40, b"ready"),
            "/missing-sha": (200, None, b'{"healthy":true}'),
            "/redirect": (302, REVISION, b""),
            "/feature": (200, REVISION, b'<button id="ok" onclick="location.href=\'/okay\'">Continue</button>'
                                         b'<button id="unknown" onclick="location.href=\'/no-sha\'">Continue</button>'
                                         b'<button id="changed" onclick="location.href=\'/other-sha\'">Continue</button>'),
            "/okay": (200, REVISION, b'<p id="done">Completed</p>'),
            "/no-sha": (200, None, b'<p id="done">Completed</p>'),
            "/other-sha": (200, "b" * 40, b'<p id="done">Completed</p>'),
        }[self.path]
        self.send_response(status)
        if revision is not None:
            self.send_header("X-Commit-Sha", revision)
        if status == 302:
            self.send_header("Location", "https://example.invalid/")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StagingFixture)
        self.server.paths = []
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.config = {"url": self.origin + "/version", "revision": REVISION}
        self.payload = {"node": {"config": self.config}, "httpOrigins": [self.origin]}

    def test_exact_revision_and_route_json(self):
        self.config["checks"] = [{"id": "health", "path": "/health", "status": 200, "json": {"healthy": True}}]
        result = staging.verify_staging(self.payload)
        self.assertEqual("succeeded", result["status"])
        self.assertEqual(REVISION, result["output"]["revision"])
        self.assertTrue(result["output"]["checks"][1]["matchesExpectedJson"])
        self.assertEqual(["/version", "/health"], self.server.paths)

    def test_different_revision_skips_browser_and_check_routes(self):
        self.config.update(url=self.origin + "/wrong-app", checks=[{"id": "health", "path": "/health"}],
                           browserChecks=[{"id": "feature", "path": "/health", "steps": []}])
        with patch.object(staging, "verify_browser") as browser:
            result = staging.verify_staging(self.payload)
        self.assertEqual("failed", result["status"])
        self.assertEqual("revision", result["output"]["checks"][0]["failureKind"])
        self.assertEqual(["/wrong-app"], self.server.paths)
        browser.assert_not_called()

    def test_failed_json_assertion_keeps_deployed_sha_and_observed_status(self):
        self.config["checks"] = [{"id": "health", "path": "/health", "json": {"healthy": 1}}]
        result = staging.verify_staging(self.payload)
        self.assertEqual("failed", result["status"])
        self.assertEqual(REVISION, result["output"]["revision"])
        check = result["output"]["checks"][1]
        self.assertEqual("assertion", check["failureKind"])
        self.assertEqual(200, check["status"])
        self.assertFalse(check["matchesExpectedJson"])

    def test_every_http_check_must_attest_to_the_requested_revision(self):
        self.config["checks"] = [{"id": "untagged", "path": "/missing-sha", "json": {"healthy": True}},
                                 {"id": "unexpected", "path": "/wrong-app", "bodyContains": "ready"}]
        result = staging.verify_staging(self.payload)
        self.assertEqual("failed", result["status"])
        self.assertEqual(REVISION, result["output"]["revision"])
        untagged, unexpected = result["output"]["checks"][1:]
        self.assertIsNone(untagged["observedRevision"])
        self.assertEqual("b" * 40, unexpected["observedRevision"])
        for check in (untagged, unexpected):
            self.assertIs(False, check["passed"])
            self.assertEqual(REVISION, check["expectedRevision"])
            self.assertEqual("revision", check["failureKind"])
            self.assertNotIn("matchesExpectedJson", check)
            self.assertNotIn("containsExpectedText", check)

    def test_oversized_optional_screenshot_preserves_success_and_failure(self):
        self.config["browser"] = True
        for passed in (True, False):
            with self.subTest(passed=passed):
                browser = {"checks": [{"id": "page", "passed": passed, "observedRevision": REVISION}],
                           "screenshot": "A" * (staging.SCREENSHOT_LIMIT + 1)}
                reply = subprocess.CompletedProcess([], 0, json.dumps(browser).encode())
                with patch.object(staging.subprocess, "run", return_value=reply):
                    result = staging.verify_staging(self.payload)
                self.assertEqual("succeeded" if passed else "failed", result["status"])
                self.assertEqual(browser["checks"][0], result["output"]["checks"][1])
                self.assertTrue(result["output"]["screenshotOmitted"])
                self.assertEqual([], result["output"]["artifacts"])

    @unittest.skipUnless(shutil.which("node") and Path("/usr/local/lib/node_modules/playwright").is_dir(),
                         "Playwright runner package is unavailable.")
    def test_browser_navigations_verify_the_initial_and_follow_up_documents(self):
        installed = subprocess.check_output(
            ["node", "-p", "require('/usr/local/lib/node_modules/playwright').chromium.executablePath()"], text=True).strip()
        if not Path(installed).is_file():
            self.skipTest("Playwright Chromium is unavailable.")
        script = Path(__file__).resolve().parents[1] / "staging-browser.cjs"
        checks = [{"id": button, "url": self.origin + "/feature", "steps": [
            {"kind": "click", "selector": "#" + button},
            {"kind": "expectText", "selector": "#done", "text": "Completed"},
        ]} for button in ("ok", "unknown", "changed")]
        checks.append({"id": "initial", "url": self.origin + "/no-sha", "steps": []})
        response = subprocess.run(["node", str(script)], check=True, timeout=40, capture_output=True, text=True,
                                  input=json.dumps({"origin": self.origin, "revision": REVISION, "checks": checks}))
        evidence = json.loads(response.stdout)["checks"]
        self.assertIs(True, evidence[0]["passed"])
        self.assertEqual(REVISION, evidence[0]["observedRevision"])
        self.assertEqual([True, True], [step["passed"] for step in evidence[0]["steps"]])
        for check, revision in zip(evidence[1:], (None, "b" * 40, None)):
            self.assertIs(False, check["passed"])
            self.assertEqual("revision", check["failureKind"])
            self.assertEqual(revision, check["observedRevision"])
            self.assertEqual(REVISION, check["expectedRevision"])
        self.assertEqual([], evidence[3]["steps"])

    def test_unapproved_origin_and_cross_origin_path_never_fetch(self):
        with self.assertRaisesRegex(JobError, "outside"):
            staging.verify_staging(dict(self.payload, httpOrigins=[]))
        self.assertEqual([], self.server.paths)
        self.config["checks"] = [{"id": "escape", "path": "//example.invalid/"}]
        with self.assertRaisesRegex(JobError, "origin-relative"):
            staging.verify_staging(self.payload)
        self.assertEqual(["/version"], self.server.paths)

    def test_location_redirect_not_followed(self):
        self.config["checks"] = [{"id": "redirect", "path": "/redirect", "status": 302}]
        result = staging.verify_staging(self.payload)
        self.assertEqual("succeeded", result["status"])
        self.assertEqual(["/version", "/redirect"], self.server.paths)


if __name__ == "__main__":
    unittest.main()
