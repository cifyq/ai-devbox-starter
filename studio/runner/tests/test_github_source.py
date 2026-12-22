import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker
from common import JobError, outcome


def grant(provider, name):
    return {"provider": provider, "name": name, "secret": f"fixture-{name}-token", "authMode": "key", "endpoint": None}


class GithubSourceCheckout(unittest.TestCase):
    def setUp(self):
        self.saved = grant("github", "github-source")
        self.model = grant("codex", "model")
        self.request = {
            "projectId": "fixture",
            "runId": "run",
            "source": {"kind": "git", "location": "https://github.com/org/private.git", "ref": "main"},
            "node": {"id": "coder", "type": "coder", "config": {"agent": "codex", "connection": "model"}},
            "connections": [self.model],
            "githubSource": {"connection": self.saved},
        }
        self.dispatched = []
        self.snapshot_exists = False
        self.source_result = outcome("succeeded", "source captured")
        with patch.dict(os.environ, {"STUDIO_RUNNER_TOKEN": "F" * 32, "STUDIO_JOB_IMAGE": "fixture"}, clear=True):
            with patch("broker.docker", return_value=subprocess.CompletedProcess([], 0, b"sha256:" + b"0" * 64, b"")):
                self.broker = Broker()

    def run_request(self, request):
        def docker(*args, **kwargs):
            if args[:2] == ("volume", "inspect"):
                if self.snapshot_exists:
                    labels = {"devbox.studio.run": "true", "devbox.studio.deployment": self.broker.namespace}
                    return subprocess.CompletedProcess(args, 0, json.dumps(labels).encode(), b"")
                return subprocess.CompletedProcess(args, 1, b"", f"get {args[-1]}: no such volume".encode())
            if args[:2] == ("volume", "create"):
                self.snapshot_exists = True
            return subprocess.CompletedProcess([], 0, b"", b"")

        def job(payload, *, transfer=None, **kwargs):
            if payload is None:
                self.dispatched.append(json.loads(transfer.readline()))
                return self.source_result
            self.dispatched.append(payload)
            return outcome("succeeded", "node ran")

        with patch("broker.docker", side_effect=docker), patch.object(self.broker, "job", side_effect=job):
            return self.broker.execute(request)

    def test_only_checkout_receives_the_saved_github_grant(self):
        self.assertEqual("succeeded", self.run_request(self.request)["status"])
        checkout, step = self.dispatched
        self.assertEqual("source", checkout["operation"])
        self.assertEqual([self.saved], checkout["connections"])
        self.assertEqual([self.model], step["connections"])
        self.assertNotIn(self.saved["secret"], json.dumps(step))

    def test_explicit_graph_alias_takes_precedence(self):
        explicit = grant("github", "explicit-source")
        request = copy.deepcopy(self.request)
        request["node"]["config"]["sourceConnection"] = explicit["name"]
        request["connections"].append(explicit)
        self.assertEqual("succeeded", self.run_request(request)["status"])
        self.assertEqual([explicit], self.dispatched[0]["connections"])
        self.assertEqual([self.model], self.dispatched[1]["connections"])

    def test_blank_graph_alias_uses_the_saved_connection(self):
        for alias in ("", " \t\n"):
            with self.subTest(alias=alias):
                self.snapshot_exists = False
                self.dispatched.clear()
                request = copy.deepcopy(self.request)
                request["node"]["config"]["sourceConnection"] = alias
                self.assertEqual("succeeded", self.run_request(request)["status"])
                self.assertEqual([self.saved], self.dispatched[0]["connections"])
                self.assertEqual([self.model], self.dispatched[1]["connections"])

    def test_missing_or_invalid_grant_fails_before_uninitialized_checkout(self):
        for saved in (None, {"provider": "github", "authMode": "device"}, grant("azure-devops", "wrong-provider")):
            with self.subTest(saved=saved):
                request = copy.deepcopy(self.request)
                request["githubSource"]["connection"] = saved
                result = self.run_request(request)
                self.assertEqual("failed", result["status"])
                self.assertEqual("git_access_denied", result["output"]["errorCode"])
                self.assertEqual("revoked", result["output"]["repoAccess"])
                self.assertEqual(request["source"], result["output"]["source"])
                self.assertEqual([], self.dispatched)
                self.assertFalse(self.snapshot_exists)

    def test_github_grant_is_never_sent_to_another_git_origin(self):
        request = copy.deepcopy(self.request)
        request["source"]["location"] = "https://dev.azure.com/org/team/_git/repo"
        with self.assertRaisesRegex(JobError, "requires a github.com repository"):
            self.run_request(request)
        self.assertEqual([], self.dispatched)

    def test_existing_snapshot_does_not_need_the_read_grant_again(self):
        request = copy.deepcopy(self.request)
        request["githubSource"]["connection"] = None
        self.snapshot_exists = True
        self.assertEqual("succeeded", self.run_request(request)["status"])
        self.assertEqual([self.model], self.dispatched[0]["connections"])
        self.assertEqual(1, len(self.dispatched))

    def test_checkout_failure_scrubs_token_in_output(self):
        self.source_result = outcome("failed", f"Fixture error containing {self.saved['secret']}",
                                     errorCode="git_access_denied", source=self.request["source"])
        result = self.run_request(self.request)
        self.assertEqual("failed", result["status"])
        self.assertEqual("connection", result["output"]["repoAccess"])
        self.assertNotIn(self.saved["secret"], json.dumps(result))

    def test_legacy_run_remains_anonymous_without_a_saved_grant(self):
        request = copy.deepcopy(self.request)
        del request["githubSource"]
        self.source_result = outcome("failed", "Fixture denied anonymous checkout",
                                     errorCode="git_access_denied", source=request["source"])
        result = self.run_request(request)
        self.assertEqual("failed", result["status"])
        self.assertEqual("anonymous", result["output"]["repoAccess"])
        self.assertEqual([], self.dispatched[0]["connections"])


if __name__ == "__main__":
    unittest.main()
