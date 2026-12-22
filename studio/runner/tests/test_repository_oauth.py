import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import JobError, oauth_repository
from connectors import azure_request
import merge_delivery
import repository
import test_github_source as fixture


class RepositoryOAuth(unittest.TestCase):
    run_request = fixture.GithubSourceCheckout.run_request

    def setUp(self):
        fixture.GithubSourceCheckout.setUp(self)
        self.request.pop("githubSource")
        self.secret = "fixture-bound-oauth-token"
        self.azure = "https://dev.azure.com/Org/Project%20Area/_git/Private%20Repo"

    def envelope(self, location, purpose, provider):
        return {"location": location, "connection": {"provider": provider, "name": "repository-" + purpose,
                "secret": self.secret, "id": str(uuid4()), "scope": "project", "authMode": "oauth", "endpoint": None}}

    def test_oauth_checkout_is_separate_from_model_and_requires_exact_repository(self):
        request = copy.deepcopy(self.request)
        request["repositoryCheckout"] = self.envelope("https://github.com/ORG/PRIVATE", "checkout", "github")
        self.assertEqual("succeeded", self.run_request(request)["status"])
        checkout, coder = self.dispatched
        self.assertEqual(self.secret, checkout["connections"][0]["secret"])
        self.assertEqual("checkout", checkout["connections"][0]["repositoryPurpose"])
        self.assertEqual([self.model], coder["connections"])
        self.assertNotIn(self.secret, json.dumps(coder))

        request["source"]["location"] = "https://github.com/org/different.git"
        with self.assertRaisesRegex(JobError, "does not match"):
            self.run_request(request)
        self.assertEqual(2, len(self.dispatched))

    def test_write_grant_is_only_for_approved_pull_request_delivery(self):
        request = copy.deepcopy(self.request)
        request["connections"] = []
        request["node"] = {"type": "deliver", "id": "deliver", "config": {"mode": "approved-pr"}}
        self.snapshot_exists = True
        writer = self.envelope(request["source"]["location"], "pull-request", "github")
        request["repositoryDelivery"] = dict(writer, connection=None)
        self.run_request(request)
        self.assertEqual([], self.dispatched[-1]["connections"])
        request["repositoryDelivery"] = writer
        with self.assertRaisesRegex(JobError, "before sending a write credential"):
            self.run_request(request)
        request["approved"] = True
        request["repositoryDelivery"] = self.envelope(request["source"]["location"], "checkout", "github")
        with self.assertRaisesRegex(JobError, "does not authorize this repository operation"):
            self.run_request(request)
        request["repositoryDelivery"] = writer
        self.run_request(request)
        self.assertEqual("pull-request", self.dispatched[-1]["connections"][0]["repositoryPurpose"])

    def test_oauth_is_rejected_on_http_mcp_and_model_connection_lists(self):
        grant = self.envelope(self.azure, "checkout", "azure-devops")
        for node in ("http", "mcp-discover", "staff", "coder"):
            with self.subTest(node=node):
                request = dict(self.request, connections=[grant["connection"]], node={"id": node, "type": node, "config": {}})
                with self.assertRaisesRegex(JobError, "dedicated Git operation"):
                    self.run_request(request)
        self.assertEqual([], self.dispatched)

    def test_dot_github_repository_supports_checkout_and_pr_but_dot_traversal_and_bad_organizations_fail(self):
        request = copy.deepcopy(self.request)
        location = "https://github.com/org/.github.git"
        request["source"]["location"] = location
        request["repositoryCheckout"] = self.envelope("https://github.com/Org/.github", "checkout", "github")
        self.assertEqual("succeeded", self.run_request(request)["status"])
        self.assertEqual(location, self.dispatched[0]["source"]["location"])
        delivery = dict(request, node={"type": "deliver", "id": "deliver", "config": {"mode": "draft-pr"}},
                        connections=[], repositoryDelivery=self.envelope(location, "pull-request", "github"))
        self.assertEqual("succeeded", self.run_request(delivery)["status"])
        self.assertEqual("pull-request", self.dispatched[-1]["connections"][0]["repositoryPurpose"])
        for invalid in ("org/.", "org/..", "_org/.github", "a" * 40 + "/.github", "Korg/.github"):
            with self.subTest(repository=invalid), self.assertRaisesRegex(JobError, "canonical"):
                oauth_repository("https://github.com/" + invalid)

    def test_azure_oauth_git_and_both_pr_connectors_use_bearer(self):
        request = copy.deepcopy(self.request)
        request["source"]["location"] = self.azure
        request["repositoryCheckout"] = self.envelope(self.azure, "checkout", "azure-devops")
        self.run_request(request)
        source_grant = self.dispatched[0]["connections"][0]
        env = repository.credential_environment(self.azure, source_grant)
        self.assertEqual("Authorization: Bearer " + self.secret, env["GIT_CONFIG_VALUE_0"])
        self.assertIn("/_git/Private%20Repo", env["GIT_CONFIG_KEY_0"])
        self.assertNotIn("GIT_ASKPASS", env)
        configured = repository.git("config", "--get-urlmatch", "http.extraHeader", self.azure + "/info/refs", extra_env=env)
        self.assertEqual("Authorization: Bearer " + self.secret, configured.stdout.decode().strip())
        unrelated = repository.git("config", "--get-urlmatch", "http.extraHeader", self.azure.replace("Private", "Other"),
                                   extra_env=env, accepted=(0, 1))
        self.assertEqual(1, unrelated.returncode)
        with self.assertRaisesRegex(JobError, "not bound"):
            repository.credential_environment(self.azure.replace("Private", "Other"), source_grant)

        write_grant = dict(source_grant, repositoryPurpose="pull-request")
        captured = []

        def draft_call(url, method="GET", headers=None, body=None, **_):
            captured.append((url, headers["Authorization"]))
            return {"value": []} if method == "GET" else {"pullRequestId": 3}

        with patch("connectors.json_request", side_effect=draft_call), patch.object(repository, "verify_remote_base"), \
             patch.object(repository, "published_branch"):
            url = azure_request(request["source"], "b" * 40, "a" * 40, write_grant, "studio/one", "Title", "Body", "main", True)
        self.assertIn("Project%20Area/_git/Private%20Repo/pullrequest/3", url)
        self.assertEqual({"Bearer " + self.secret}, {auth for _, auth in captured})
        metadata = {"name": "Private Repo", "id": str(uuid4()), "defaultBranch": "refs/heads/main"}
        with patch.object(merge_delivery, "json_request", return_value=metadata) as endpoint:
            merge_delivery.Azure(request["source"], write_grant)
        self.assertEqual("Bearer " + self.secret, endpoint.call_args.kwargs["headers"]["Authorization"])


if __name__ == "__main__":
    unittest.main()
