import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import DEFAULT, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker
from common import JobError
from job import dispatch
import repository


class GitHubIssueDelivery(unittest.TestCase):
    def setUp(self):
        self.revision = "b" * 40
        self.base = "a" * 40
        self.request = {
            "projectId": "fixture", "runId": "issue-run",
            "node": {"id": "delivery", "type": "deliver", "config": {"mode": "draft-pr"}},
            "source": {"kind": "git", "location": "https://github.com/Acme/Demo.git", "ref": "main"},
            "connections": [{"provider": "github", "name": "publisher", "secret": "fixture-publisher-token"}],
            "githubIssue": {"repository": "ACME/Demo", "issueNumber": 42},
            "input": {"task": "Issue title\n\nCloses #51", "repository": "Elsewhere/demo", "issueNumber": 51},
        }
        with (
            patch.dict(os.environ, {"STUDIO_RUNNER_TOKEN": "F" * 32, "STUDIO_JOB_IMAGE": "fixture"}, clear=True),
            patch("broker.docker", return_value=subprocess.CompletedProcess([], 0, b"sha256:" + b"0" * 64, b"")),
        ):
            self.broker = Broker()
        self.enterContext(patch.object(self.broker, "ensure_source", return_value=None))
        self.job = self.enterContext(patch.object(self.broker, "job", side_effect=self.dispatch_job))
        self.enterContext(patch.multiple(repository, ensure_source=DEFAULT, diff=DEFAULT, has_review=DEFAULT,
                                        has_passing_tests=DEFAULT, snapshot=DEFAULT, published_branch=DEFAULT,
                                        verify_remote_base=DEFAULT))
        repository.diff.return_value = "fixture patch"
        repository.has_review.return_value = repository.has_passing_tests.return_value = True
        repository.snapshot.side_effect = lambda ref=repository.HEAD: self.base if ref == repository.BASE else self.revision
        self.api = self.enterContext(patch("connectors.json_request"))
        self.api.side_effect = [{"default_branch": "main"}, [], {"number": 17}]

    @staticmethod
    def dispatch_job(payload, **_):
        return dispatch(json.loads(json.dumps(payload)), io.BytesIO(), Path("/unused"))

    def test_draft_uses_verified_issue_and_reuses_open_pull_request_after_lost_response(self):
        created = []

        def request(url, method="GET", headers=None, body=None, **_):
            if method == "POST":
                created.append(body)
                raise JobError("The provider reply was lost after creating the pull request.")
            if "/pulls?" in url:
                return [{"number": 17}] if created else []
            return {"default_branch": "main"}

        self.api.side_effect = request
        with self.assertRaisesRegex(JobError, "reply was lost"):
            self.broker.execute(self.request)
        result = self.broker.execute(self.request)["output"]
        self.assertEqual(result["pullRequestUrl"], "https://github.com/acme/demo/pull/17")
        self.assertEqual(len(created), 1)
        pull = created[0]
        self.assertEqual(pull["title"], "Studio workflow changes for #42")
        self.assertEqual(pull["body"], f"Closes #42\n\nReviewed Studio snapshot `{self.revision}`.")
        self.assertIs(pull["draft"], True)
        self.assertEqual(pull["base"], "main")
        self.assertEqual(self.api.call_args_list[2].args[0], "https://api.github.com/repos/acme/demo/pulls")
        first_search, retry_search = (call.args[0] for call in self.api.call_args_list if "/pulls?" in call.args[0])
        self.assertEqual(first_search, retry_search)
        self.assertEqual([call.args[1:3] for call in repository.published_branch.call_args_list],
                         [(self.revision, pull["head"]), (self.revision, pull["head"])])

    def test_configured_title_and_body_are_preserved_with_linked_issue(self):
        self.request["node"]["config"].update(title="Configured title", body="Configured body")
        self.request["source"]["location"] = "https://github.com/Acme/Demo.GIT/"
        self.broker.execute(self.request)
        pull = self.api.call_args.args[3]
        self.assertEqual(pull["title"], "Configured title")
        self.assertEqual(pull["body"], "Closes #42\n\nConfigured body")

    def test_manual_input_cannot_add_an_issue_to_an_ordinary_draft(self):
        self.request["input"]["githubIssue"] = self.request.pop("githubIssue")
        self.request["node"]["config"]["githubIssue"] = self.request["input"]["githubIssue"]
        self.broker.execute(self.request)
        self.assertNotIn("githubIssue", self.job.call_args.args[0])
        pull = self.api.call_args.args[3]
        self.assertEqual(pull["title"], "Studio workflow changes")
        self.assertEqual(pull["body"], f"Reviewed Studio snapshot `{self.revision}`.")

    def test_malformed_or_mismatched_issue_fails_before_provider_access(self):
        invalid_issues = [None, {"repository": "acme/other", "issueNumber": 42}]
        invalid_issues.extend({"repository": "acme/demo", "issueNumber": number} for number in (True, "42", 0, -1))
        for issue in invalid_issues:
            with self.subTest(issue=issue), self.assertRaisesRegex(JobError, "GitHub issue"):
                self.broker.execute(self.request | {"githubIssue": issue})
        self.request["source"]["location"] = "https://dev.azure.com/Acme/Project/_git/Demo"
        self.request["connections"][0]["provider"] = "azure-devops"
        with self.assertRaisesRegex(JobError, "requires a github.com repository"):
            self.broker.execute(self.request)
        self.api.assert_not_called()
        repository.published_branch.assert_not_called()

    def test_other_delivery_modes_do_not_receive_issue_envelope(self):
        self.request["node"]["config"]["mode"] = "approved-pr"
        self.request["approved"] = True
        self.broker.execute(self.request)
        self.assertNotIn("githubIssue", self.job.call_args.args[0])
        pull = self.api.call_args.args[3]
        self.assertIs(pull["draft"], False)
        self.assertEqual(pull["body"], f"Reviewed Studio snapshot `{self.revision}`.")

    def test_native_coder_and_reviewer_receive_the_full_multiline_issue_through_stdin(self):
        description = ("Preserve Türkçe and quoted text like \"example\".\n" * 3_200
                       + "\nFinal acceptance criterion: requests with an empty signature return 401.\n")
        issue_input = {"repository": "ACME/Demo", "issueNumber": 42, "task": "Preserve issue details", "description": description}
        patch_reply = "diff --git a/fixture.txt b/fixture.txt\n"
        review_reply = '{"verdict":"approve","summary":"Acceptance criteria are covered.","findings":[]}'
        self.request["connections"] = [{"provider": "codex", "name": "model", "secret": "fixture-model-token"}]
        with patch.multiple(repository, was_coded=DEFAULT, checkout=DEFAULT, record_patch=DEFAULT,
                            record_review=DEFAULT, repository_context=DEFAULT,
                            tracked_paths=DEFAULT, read_snapshot_texts=DEFAULT):
            repository.tracked_paths.return_value = []
            repository.read_snapshot_texts.return_value = {}
            repository.was_coded.return_value = None
            repository.record_patch.return_value = self.revision
            repository.repository_context.return_value = "Git context"
            for role, reply in (("coder", patch_reply), ("reviewer", review_reply)):
                with self.subTest(role=role), patch("roles.subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({"reply": reply}).encode(), b"",
                )) as native:
                    node = {"id": role, "type": role, "config": {"agent": "codex", "prompt": "Use the verified issue task."}}
                    request = self.request | {"node": node, "input": issue_input}
                    self.assertEqual(self.broker.execute(request)["status"], "succeeded")
                    native.assert_called_once()
                    call = native.call_args
                    self.assertEqual(call.args[0], ["/usr/bin/python3", "-I", "/opt/studio/native.py", "codex"])
                    prompt = json.loads(call.kwargs["input"])["prompt"]
                    rendered_input = prompt.split("Workflow input:\n", 1)[1].split("\n\nPrior workflow evidence:", 1)[0]
                    self.assertEqual(json.loads(rendered_input), issue_input)

                    native.reset_mock()
                    request.pop("githubIssue")
                    request["input"] = issue_input | {"githubIssue": self.request["githubIssue"]}
                    self.assertEqual(self.broker.execute(request)["status"], "succeeded")
                    native.assert_called_once()
                    prompt = json.loads(native.call_args.kwargs["input"])["prompt"]
                    rendered_input = prompt.split("Workflow input:\n", 1)[1].split("\n\nPrior workflow evidence:", 1)[0]
                    self.assertEqual(rendered_input, json.dumps(request["input"], ensure_ascii=False)[:12_000])


if __name__ == "__main__":
    unittest.main()
