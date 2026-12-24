import hashlib
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import DEFAULT, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker
from common import JobError
from connectors import deliver
import repository
import test_github_issue_delivery as issue_tests
import test_merge_delivery as merge_tests

KEY = "PROJ-123"
TASK = {"provider": "jira", "key": KEY}


class JiraDraftDelivery(unittest.TestCase):
    def setUp(self):
        self.revision, self.base = "b" * 40, "a" * 40
        self.request = {
            "projectId": "fixture", "runId": "jira-run",
            "node": {"id": "delivery", "type": "deliver", "config": {"mode": "draft-pr"}},
            "source": {"kind": "git", "location": "https://github.com/Acme/Demo.git", "ref": "main"},
            "connections": [{"provider": "github", "name": "publisher", "secret": "fixture-publisher-token"}],
            "trackerTask": dict(TASK),
        }
        with (
            patch.dict(os.environ, {"STUDIO_RUNNER_TOKEN": "F" * 32, "STUDIO_JOB_IMAGE": "fixture"}, clear=True),
            patch("broker.docker", return_value=subprocess.CompletedProcess([], 0, b"sha256:" + b"0" * 64, b"")),
        ):
            self.broker = Broker()
        self.enterContext(patch.object(self.broker, "ensure_source", return_value=None))
        self.job = self.enterContext(patch.object(
            self.broker, "job", side_effect=issue_tests.GitHubIssueDelivery.dispatch_job))
        self.enterContext(patch.multiple(repository, ensure_source=DEFAULT, diff=DEFAULT, has_review=DEFAULT,
                                        has_passing_tests=DEFAULT, snapshot=DEFAULT, published_branch=DEFAULT,
                                        verify_remote_base=DEFAULT))
        repository.diff.return_value = "fixture patch"
        repository.has_review.return_value = repository.has_passing_tests.return_value = True
        repository.snapshot.side_effect = lambda ref=repository.HEAD: self.base if ref == repository.BASE else self.revision
        self.api = self.enterContext(patch("connectors.json_request"))
        self.api.side_effect = [{"default_branch": "main"}, [], {"number": 17}]

    def created(self):
        return self.api.call_args.args[3]

    def test_title_and_body_carry_only_the_validated_key_and_branch_is_unchanged(self):
        self.broker.execute(self.request)
        self.assertEqual(self.job.call_args.args[0]["trackerTask"], TASK)
        pull = self.created()
        self.assertEqual(pull["title"], f"{KEY}: Studio workflow changes")
        self.assertEqual(pull["body"], f"Jira: {KEY}\n\nReviewed Studio snapshot `{self.revision}`.")
        self.api.side_effect = [{"default_branch": "main"}, [], {"number": 17}]
        plain = {k: v for k, v in self.request.items() if k != "trackerTask"}
        self.broker.execute(plain)
        self.assertNotIn("trackerTask", self.job.call_args.args[0])
        self.assertEqual(self.created()["title"], "Studio workflow changes")
        self.assertEqual(self.created()["body"], f"Reviewed Studio snapshot `{self.revision}`.")
        self.assertEqual(self.created()["head"], pull["head"])

    def test_configured_title_is_prefixed_unless_it_has_the_key_and_is_capped(self):
        config = self.request["node"]["config"]
        for title, expected in (("Fix login", f"{KEY}: Fix login"), (f"Fix {KEY} login", f"Fix {KEY} login"),
                                (f"Fix {KEY}1 login", f"{KEY}: Fix {KEY}1 login"), ("x" * 200, None)):
            self.api.side_effect = [{"default_branch": "main"}, [], {"number": 17}]
            config["title"] = title
            self.broker.execute(self.request)
            if expected is None:
                self.assertEqual(len(self.created()["title"]), 200)
                self.assertTrue(self.created()["title"].startswith(f"{KEY}: x"))
            else:
                self.assertEqual(self.created()["title"], expected)

    def test_existing_pull_request_is_reused_without_creating_another(self):
        self.api.side_effect = [{"default_branch": "main"}, [{"number": 17}]]
        result = self.broker.execute(self.request)["output"]
        self.assertEqual(result["pullRequestUrl"], "https://github.com/Acme/Demo/pull/17")
        self.assertEqual(self.api.call_count, 2)

    def test_invalid_tracker_task_fails_before_provider_access(self):
        invalid = [None, "PROJ-1", [], {"provider": "jira"}, {"provider": "github", "key": KEY},
                   {"provider": "jira", "key": KEY, "summary": "Issue text"}, {"provider": "jira", "key": 5}]
        invalid.extend({"provider": "jira", "key": key} for key in
                       ("proj-1", "PROJ-0", "PROJ-01", "PROJ-1\n", "1PROJ-1", "PROJ-1 fix", "PROJ", "PROJ-1\nX-2",
                        "A" * 63 + "-1", "A" * 250 + "-1"))
        for task in invalid:
            with self.subTest(task=task), self.assertRaises(JobError):
                self.broker.execute(self.request | {"trackerTask": task})
        with self.assertRaisesRegex(JobError, "both"):
            self.broker.execute(self.request | {"githubIssue": {"repository": "acme/demo", "issueNumber": 4}})
        self.api.assert_not_called()
        repository.published_branch.assert_not_called()

    def test_job_level_checks_reject_bad_or_doubled_references(self):
        config = {"mode": "draft-pr"}
        for extra in ({"trackerTask": {"provider": "jira", "key": "A" * 250 + "-1"}},
                      {"trackerTask": {"provider": "jira", "key": "bad"}},
                      {"trackerTask": dict(TASK), "githubIssue": {}}):
            with self.subTest(extra=extra), self.assertRaises(JobError):
                deliver({"runId": "r", "node": {"id": "d", "type": "deliver", "config": config}, **extra})
        self.api.assert_not_called()


class JiraMergeDelivery(unittest.TestCase):
    setUp = merge_tests.ProtectedDelivery.setUp
    target_push = merge_tests.ProtectedDelivery.target_push
    remote_branch = merge_tests.ProtectedDelivery.remote_branch
    publish = merge_tests.ProtectedDelivery.publish
    start = merge_tests.ProtectedDelivery.start
    review_current = merge_tests.ProtectedDelivery.review_current

    def branch(self):
        nonce = hashlib.sha256(f"test-run:deliver:{self.feature}".encode()).hexdigest()
        return "studio/" + nonce[:32]

    def published(self, provider):
        self.job_payload["trackerTask"] = dict(TASK)
        fixture = self.start(provider)
        deliver(self.job_payload)
        pull = fixture.calls[0][1]
        branch = self.branch()
        if provider == "github":
            self.assertEqual(pull["head"], branch)
            return pull["title"], pull["body"]
        self.assertEqual(pull["sourceRefName"], "refs/heads/" + branch)
        return pull["title"], pull["description"]

    def test_github_merge_pr_prefixes_title_and_body_with_the_key(self):
        title, body = self.published("github")
        self.assertEqual(title, f"{KEY}: Studio workflow changes")
        self.assertTrue(body.startswith(f"Jira: {KEY}\n\nReviewed Studio snapshot"), body)

    def test_azure_merge_pr_prefixes_title_and_body_with_the_key(self):
        title, body = self.published("azure-devops")
        self.assertEqual(title, f"{KEY}: Studio workflow changes")
        self.assertTrue(body.startswith(f"Jira: {KEY}\n\nReviewed Studio snapshot"), body)

    def test_configured_title_with_key_is_kept(self):
        self.job_payload["node"]["config"]["title"] = f"{KEY} fix"
        self.assertEqual(self.published("github")[0], f"{KEY} fix")

    def test_job_level_doubled_reference_fails_before_any_provider_call(self):
        self.job_payload.update(trackerTask=dict(TASK), githubIssue={})
        fixture = self.start()
        with self.assertRaisesRegex(JobError, "both"):
            deliver(self.job_payload)
        self.assertEqual(fixture.calls, [])

    def test_invalid_task_fails_before_the_branch_is_published(self):
        self.job_payload["trackerTask"] = {"provider": "jira", "key": "bad"}
        fixture = self.start()
        with self.assertRaisesRegex(JobError, "tracker task"):
            deliver(self.job_payload)
        self.assertEqual(fixture.calls, [])
        self.assertIsNone(self.remote_branch(None, self.branch(), None))


if __name__ == "__main__":
    unittest.main()
