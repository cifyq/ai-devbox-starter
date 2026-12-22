import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import JobError
from connectors import deliver
import job
import merge_delivery
import repository
import roles


AZURE_ID = "71148bef-e68a-44f8-aa47-0b2d630204b0"
MERGE_SHA = "f" * 40


class ProviderFixture:
    def __init__(self, test, provider, *, auto=False, status=200):
        self.test = test
        self.azure = provider == "azure-devops"
        self.auto = auto
        self.status = status
        self.calls = []
        self.pull = None
        self.after_create = None
        self.merge_hook = None

    def json_request(self, url, method="GET", headers=None, body=None, **_):
        path = urlsplit(url).path.rstrip("/")
        if not path.endswith(("/pulls", "/pullrequests", "/17")):
            if self.azure:
                return {"id": AZURE_ID, "name": "Repo", "defaultBranch": "refs/heads/main"}
            return {"id": 42, "full_name": "org/repo", "default_branch": "main",
                    "allow_merge_commit": True, "allow_squash_merge": True, "allow_auto_merge": self.auto}
        if method == "POST":
            self.calls.append(("create", body))
            if self.azure:
                self.pull = {"pullRequestId": 17, **body, "repository": {"id": AZURE_ID}, "status": "active",
                             "lastMergeTargetCommit": {"commitId": self.test.original},
                             "lastMergeSourceCommit": {"commitId": self.test.feature}}
            else:
                self.pull = {"number": 17, "node_id": "PR_17", "body": body["body"], "state": "open", "draft": False,
                             "head": {"ref": body["head"], "repo": {"id": 42}, "sha": self.test.feature},
                             "base": {"ref": body["base"], "repo": {"id": 42}, "sha": self.test.original},
                             "merged": False}
            if self.after_create:
                self.after_create()
            return self.pull
        if path.endswith("/17"):
            return self.pull
        return {"value": [self.pull] if self.pull else []} if self.azure else [self.pull] if self.pull else []

    def query(self, url, method, headers, body):
        self.calls.append((method, body))
        if self.merge_hook:
            self.merge_hook()
        if method == "POST":
            self.pull["auto_merge"] = {"enabled_at": "2026-12-10T00:00:00Z"}
            return 200, "application/json", b"{}"
        if self.status == 200:
            if self.azure:
                self.pull.update(status="completed", mergeStatus="succeeded", lastMergeCommit={"commitId": MERGE_SHA})
            else:
                self.pull.update(state="closed", merged=True, merge_commit_sha=MERGE_SHA)
        if self.status == 202 and self.azure:
            self.pull.update(mergeStatus="queued", completionQueueTime="2026-12-10T00:00:00Z")
        return self.status, "application/json", b"{}"


class ProtectedDelivery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.root / "state"
        state.mkdir()
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        self.remote = self.root / "remote.git"
        self.checkout = self.root / "target"
        self.checkout.mkdir()
        repository.git("init", "--bare", "--initial-branch=main", self.remote)
        repository.git("init", "--initial-branch=main", cwd=self.checkout)
        path = self.checkout / "behavior.txt"
        path.write_text("shared original\n")
        repository.git("add", "behavior.txt", cwd=self.checkout)
        repository.git("commit", "-m", "Original target", cwd=self.checkout)
        self.original = self.target_push()
        self.feature_patch = (
            "diff --git a/behavior.txt b/behavior.txt\n--- a/behavior.txt\n+++ b/behavior.txt\n"
            "@@ -1 +1 @@\n-shared original\n+reviewed behavior\n"
        )

        self.enterContext(patch.object(repository, "remote_branch", side_effect=self.remote_branch))
        self.enterContext(patch.object(repository, "published_branch", side_effect=self.publish))
        self.job_payload = {"runId": "test-run", "node": {"id": "deliver", "type": "deliver", "config": {"mode": "merge-pr"}}}

    def target_push(self):
        repository.git("push", str(self.remote), "main", cwd=self.checkout)
        return self.remote_branch(None, "main", None)

    def target_advance(self, content="upstream behavior\n"):
        (self.checkout / "behavior.txt").write_text(content)
        repository.git("commit", "-am", "Independent target update", cwd=self.checkout)
        return self.target_push()

    def remote_branch(self, _source, branch, _conn):
        call = repository.git("--git-dir", self.remote, "rev-parse", "--verify", f"refs/heads/{branch}", accepted=(0, 128))
        return call.stdout.decode().strip() or None

    def publish(self, _source, revision, branch, _conn):
        before = self.remote_branch(None, branch, None)
        if before and before != revision:
            raise JobError("The delivery branch already exists with a different snapshot.")
        repository.bare("push", self.remote, f"{revision}:refs/heads/{branch}")

    def start(self, provider="github", **fixture_options):
        self.source = {"kind": "git", "location": "https://github.com/org/repo" if provider == "github"
                       else "https://dev.azure.com/Org/Project/_git/Repo", "ref": "main"}
        self.job_payload.update(source=self.source, connections=[{"provider": provider, "secret": "fixture-token"}])

        # Simulate isolated HTTPS transport using a real Git fixture. Preserve
        # command arguments and ref writes for both initialization and repair.
        git = repository.bare

        def local_https(*args, **kwargs):
            converted = tuple(str(self.remote) if arg == self.source["location"] else arg for arg in args)
            if "fetch" in args:
                converted = tuple(arg if arg != "protocol.allow=never" else "protocol.file.allow=always" for arg in converted)
            return git(*converted, **kwargs)

        self.enterContext(patch.object(repository, "bare", side_effect=local_https))
        repository.capture_source(dict(self.job_payload), io.BytesIO(), self.root)
        self.feature = repository.record_patch("coder", self.feature_patch, repository.checkout(self.root / "feature"))
        self.review_current()
        fixture = ProviderFixture(self, provider, **fixture_options)
        self.enterContext(patch.object(merge_delivery, "query", side_effect=fixture.query))
        self.enterContext(patch.object(merge_delivery, "json_request", side_effect=fixture.json_request))
        return fixture

    def review_current(self):
        revision = repository.snapshot()
        repository.record_review("review", revision, "claude")
        repository.record_test("test", revision, "succeeded")

    def test_github_merges_exact_head_and_replays_without_remutation(self):
        fixture = self.start()
        result = deliver(self.job_payload)
        self.assertEqual("merged", result["output"].get("mergeState"), result)
        self.assertEqual(MERGE_SHA, result["output"]["mergeSnapshot"])
        self.assertEqual("refs/heads/main", result["output"]["targetRef"])
        self.assertEqual({"sha": self.feature, "merge_method": "merge"}, fixture.calls[1][1])
        self.assertEqual(result, deliver(self.job_payload))
        self.assertEqual(["create", "PUT"], [method for method, _ in fixture.calls])
        self.assertEqual(["diff", "link"], [entry["type"] for entry in result["output"]["artifacts"]])

    def test_azure_completion_has_source_guard_and_policy_bypass_false(self):
        fixture = self.start("azure-devops")
        result = deliver(self.job_payload)
        self.assertEqual("merged", result["output"].get("mergeState"), result)
        self.assertEqual(("PATCH", {"status": "completed", "lastMergeSourceCommit": {"commitId": self.feature},
                                    "completionOptions": {"bypassPolicy": False, "deleteSourceBranch": False}}),
                         fixture.calls[1])
        self.assertEqual(result, deliver(self.job_payload))
        self.assertEqual(["create", "PATCH"], [method for method, _ in fixture.calls])

    def test_github_auto_merge_is_only_pending_after_provider_arms_exact_head(self):
        fixture = self.start(auto=True, status=405)
        result = deliver(self.job_payload)
        self.assertEqual("pending", result["output"].get("mergeState"), result)
        self.assertEqual({"pullRequestId": "PR_17", "expectedHeadOid": self.feature, "mergeMethod": "MERGE"},
                         fixture.calls[2][1]["variables"]["input"])
        self.assertEqual(result, deliver(self.job_payload))
        self.assertEqual(["create", "PUT", "POST"], [method for method, _ in fixture.calls])
        self.target_advance()
        stopped = deliver(self.job_payload)["output"]
        self.assertEqual("blocked", stopped["mergeState"])
        self.assertEqual(result["output"]["pullRequestUrl"], stopped["pullRequestUrl"])
        self.assertEqual(self.feature, repository.snapshot())

    def test_azure_pending_requires_provider_completion_queue(self):
        fixture = self.start("azure-devops", status=202)
        result = deliver(self.job_payload)
        self.assertEqual("pending", result["output"].get("mergeState"), result)
        self.assertEqual(result, deliver(self.job_payload))
        self.assertEqual(["create", "PATCH"], [method for method, _ in fixture.calls])

    def test_pending_poll_observes_confirmed_merge_without_any_provider_mutation(self):
        fixture = self.start(auto=True, status=405)
        initial = deliver(self.job_payload)
        self.assertEqual("pending", initial["output"]["mergeState"])
        poll = dict(self.job_payload, recheckMerge=True)
        self.assertEqual(initial, deliver(poll))
        self.assertNotIn("mergeSnapshot", initial["output"])
        fixture.pull.update(state="closed", merged=True, merge_commit_sha=MERGE_SHA)
        completed = deliver(poll)
        self.assertEqual("merged", completed["output"]["mergeState"])
        self.assertEqual(MERGE_SHA, completed["output"]["mergeSnapshot"])
        self.assertEqual(self.feature, completed["output"]["snapshot"])
        self.assertEqual(["create", "PUT", "POST"], [method for method, _ in fixture.calls])

    def test_policy_refusal_preserves_patch_and_link(self):
        fixture = self.start(status=403)
        result = deliver(self.job_payload)
        self.assertEqual("failed", result["status"])
        self.assertEqual("blocked", result["output"].get("mergeState"), result)
        self.assertIn("Check the required checks", result["output"]["summary"])
        self.assertEqual("https://github.com/org/repo/pull/17", result["output"]["pullRequestUrl"])
        self.assertEqual(["diff", "link"], [entry["type"] for entry in result["output"]["artifacts"]])
        self.assertEqual(["create", "PUT"], [method for method, _ in fixture.calls])

    def test_uncertain_merge_request_stops_target_repair_and_preserves_pr(self):
        fixture = self.start()

        def interrupted():
            raise TimeoutError("fixture lost the completion response")

        fixture.merge_hook = interrupted
        first = deliver(self.job_payload)
        self.assertEqual("blocked", first["output"]["mergeState"])
        self.target_advance()
        after = deliver(self.job_payload)
        self.assertEqual("blocked", after["output"]["mergeState"])
        self.assertEqual(first["output"]["pullRequestUrl"], after["output"]["pullRequestUrl"])
        self.assertEqual(self.feature, repository.snapshot())
        self.assertEqual(["create", "PUT"], [method for method, _ in fixture.calls])

    def test_stale_pr_head_and_wrong_repository_never_reach_merge(self):
        fixture = self.start()
        fixture.after_create = lambda: fixture.pull["head"].update(sha="c" * 40)
        first = deliver(self.job_payload)
        self.assertIn("head differs", first["output"]["summary"])
        fixture.pull["head"].update(sha=self.feature, repo={"id": 99})
        second = deliver(self.job_payload)
        self.assertIn("different repository refs", second["output"]["summary"])
        self.assertEqual(["create"], [method for method, _ in fixture.calls])

    def test_failed_evidence_stops_before_using_writer(self):
        fixture = self.start()
        repository.record_test("failed-test", self.feature, "failed")
        with self.assertRaisesRegex(JobError, "passing test evidence"):
            deliver(self.job_payload)
        self.assertEqual([], fixture.calls)

    def test_target_overlap_retains_old_patch_and_requires_new_diff_and_review(self):
        fixture = self.start()
        target = self.target_advance()
        conflict = deliver(self.job_payload)
        self.assertEqual("merge_target_changed", conflict["output"].get("errorCode"), conflict)
        self.assertEqual(self.feature, conflict["output"]["snapshot"])
        self.assertEqual(target, conflict["output"]["targetSnapshot"])
        self.assertEqual(target, repository.snapshot())
        self.assertEqual(target, repository.snapshot(repository.BASE))
        self.assertEqual(conflict, deliver(self.job_payload))
        self.assertEqual([], fixture.calls)
        correction = {"round": 1, "reviewerId": "review", "coderId": "coder", "expectedSnapshot": target,
                      "findings": ["Reconcile the reviewed behavior with the updated target."],
                      "mergeConflict": {"reviewedSnapshot": self.feature, "targetSnapshot": target}}
        coder = {"id": "coder", "type": "coder", "config": {"agent": "codex", "prompt": "Keep reviewed behavior."}}
        payload = {"node": coder, "source": self.source, "repair": correction, "connections": [], "previous": {}}
        merged_patch = ("diff --git a/behavior.txt b/behavior.txt\n--- a/behavior.txt\n+++ b/behavior.txt\n"
                        "@@ -1 +1,2 @@\n upstream behavior\n+reviewed behavior\n")
        with patch.object(roles, "invoke_role", return_value=('{"no_code_change":"skip"}', [])) as invoke:
            rejected = job.dispatch(payload, io.BytesIO(), self.root)
            self.assertEqual("failed", rejected["status"])
            self.assertIs(False, rejected["output"]["changed"])
            prompt = invoke.call_args.args[1]
            self.assertIn("-shared original\n+reviewed behavior", prompt)
            self.assertIn("--- Source file behavior.txt ---\nupstream behavior", prompt)
        with patch.object(roles, "invoke_role", return_value=(merged_patch, [])) as invoke:
            corrected = job.dispatch(payload, io.BytesIO(), self.root)
            self.assertTrue(corrected["output"]["changed"])
            self.assertEqual(corrected, job.dispatch(payload, io.BytesIO(), self.root))
            invoke.assert_called_once()
        self.assertEqual("upstream behavior\nreviewed behavior\n",
                         repository.bare("show", repository.HEAD + ":behavior.txt").stdout.decode())
        with self.assertRaisesRegex(JobError, "review and passing test"):
            deliver(self.job_payload)

    def test_target_moves_after_pr_creation_preserves_old_pr_link(self):
        fixture = self.start()
        fixture.after_create = self.target_advance
        first = deliver(self.job_payload)
        self.assertEqual("merge_target_changed", first["output"].get("errorCode"), first)
        self.assertEqual("https://github.com/org/repo/pull/17", first["output"]["pullRequestUrl"])
        self.assertEqual(first, deliver(self.job_payload))
        self.assertEqual(["create"], [method for method, _ in fixture.calls])

    def test_unrelated_target_rewrite_leaves_the_reviewed_snapshot_untouched(self):
        fixture = self.start()
        tree = repository.git("rev-parse", "HEAD^{tree}", cwd=self.checkout).stdout.decode().strip()
        unrelated = repository.git("commit-tree", tree, "-m", "Unrelated root", cwd=self.checkout).stdout.decode().strip()
        repository.git("push", self.remote, f"+{unrelated}:refs/heads/main", cwd=self.checkout)
        result = deliver(self.job_payload)
        self.assertEqual("blocked", result["output"]["mergeState"])
        self.assertIn("could not be verified as an advance", result["output"]["summary"])
        self.assertEqual(self.feature, repository.snapshot())
        self.assertEqual(self.original, repository.snapshot(repository.BASE))
        self.assertEqual([], fixture.calls)

    def test_interruption_between_head_and_base_ref_writes_is_recovered(self):
        self.start()
        target = self.target_advance()
        git = repository.bare

        def interrupted(*args, **kwargs):
            if args == ("update-ref", "--stdin"):
                git("update-ref", repository.HEAD, target, self.feature)
                (repository.BARE / f"{repository.BASE}.lock").touch()
                raise OSError("interrupted transaction by fixture")
            return git(*args, **kwargs)

        with patch.object(repository, "bare", side_effect=interrupted):
            self.assertEqual("blocked", deliver(self.job_payload)["output"]["mergeState"])
        self.assertEqual(target, repository.snapshot())
        self.assertEqual(self.original, repository.snapshot(repository.BASE))
        repaired = deliver(self.job_payload)["output"]
        self.assertEqual("merge_target_changed", repaired["errorCode"])
        self.assertEqual(target, repository.snapshot(repository.BASE))
        self.assertEqual(self.feature, repaired["snapshot"])


if __name__ == "__main__":
    unittest.main()
