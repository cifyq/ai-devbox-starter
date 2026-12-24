import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import job
import repository
import roles


def patch_for(criterion="Receipt lists items", manifest=True, script=True, kind="shell", name="check.sh",
              checks=None, path="check.sh"):
    files = {}
    if script:
        files[name] = "exit 0\n"
    if manifest:
        files[".studio/verification.json"] = json.dumps({"version": 1, "checks": checks or [
            {"id": "receipt", "criterion": criterion, "kind": kind, "path": path}]}) + "\n"
    text = ""
    for path, body in files.items():
        lines = body.splitlines()
        text += (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
                 f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines))
    return text


class Preflight(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.base = repository.snapshot()
        self.count = 0

    def dispatch(self, replies, mode="project", config=None, calls=()):
        self.count += 1
        payload = {"node": {"id": f"build{self.count}", "type": "coder", "config": config or {"agent": "codex", "prompt": "Add."}},
                   "source": self.source, "previous": {}}
        if mode:
            payload["verificationMode"] = mode
        with tempfile.TemporaryDirectory(dir=self.work) as directory, \
                patch.object(roles, "invoke_role", side_effect=[(item, list(calls)) for item in replies]) as invoke:
            return job.dispatch(payload, io.BytesIO(), Path(directory)), invoke

    def refs(self):
        return [line for line in repository.bare("show-ref").stdout.decode().splitlines() if "refs/studio/coder/" in line]

    def test_invalid_criterion_gets_one_corrected_retry(self):
        bad = patch_for("x" * 251)
        result, invoke = self.dispatch([bad, patch_for("short")])
        self.assertEqual(invoke.call_count, 2)
        retry = invoke.call_args_list[1].args[1]
        self.assertIn("The runner rejected .studio/verification.json in your diff before testing: "
                      "Verification criterion must be nonempty text of at most 240 characters: receipt has 251.", retry)
        self.assertIn("A diff is required.\nYour previous diff:\n" + bad.rstrip("\n"), retry)
        self.assertEqual(result["status"], "succeeded")
        retried = result["output"]["verificationRetry"]
        self.assertIs(retried["fixed"], True)
        self.assertIn("receipt has 251", retried["error"])
        self.assertEqual(repository.bare("rev-list", "--count", f"{self.base}..HEAD").stdout.decode().strip(), "1")
        self.assertIn("Receipt", repository.bare("show", "HEAD:.studio/verification.json").stdout.decode() + "Receipt")
        self.assertIn("short", repository.bare("show", "HEAD:.studio/verification.json").stdout.decode())

    def test_failed_retry_commits_the_original_patch(self):
        bad = patch_for("x" * 251)
        for name, second in (("still invalid", patch_for("y" * 300)), ("not a diff", "I cannot."),
                             ("apply fails", bad.replace("+++ b/check.sh", "+++ b/other.sh").replace("@@ -0,0", "@@ -3,0"))):
            with self.subTest(name=name):
                result, invoke = self.dispatch([bad, second])
                self.assertEqual(invoke.call_count, 2)
                self.assertIs(result["output"]["verificationRetry"]["fixed"], False)
                self.assertEqual(result["status"], "succeeded")
                self.assertIn("x" * 251, repository.bare("show", "HEAD:.studio/verification.json").stdout.decode())
                self.assertEqual(
                    repository.bare("rev-list", "--count", f"{self.base}..HEAD").stdout.decode().strip(), "1")
                repository.bare("update-ref", "HEAD", self.base)

    def test_no_retry_after_tool_calls_and_nothing_committed_by_failed_validation(self):
        bad = patch_for("x" * 251)
        result, invoke = self.dispatch([bad], calls=[{"server": "s"}])
        invoke.assert_called_once()
        self.assertIs(result["output"]["verificationRetry"]["fixed"], False)
        self.assertIn("x" * 251, repository.bare("show", "HEAD:.studio/verification.json").stdout.decode())
        # A failed validation inside record_patch leaves no commit and no pushed ref.
        repository.bare("update-ref", "HEAD", self.base)
        before = self.refs()
        directory = repository.checkout(self.work / "co")

        def reject(_):
            raise roles.verification.InvalidVerification("no")
        with self.assertRaises(roles.verification.InvalidVerification):
            repository.record_patch("other", bad, directory, None, reject)
        self.assertEqual(repository.snapshot(), self.base)
        self.assertEqual(self.refs(), before)
        self.assertEqual(repository.git("status", "--porcelain", cwd=directory).stdout, b"")

    def test_preflight_runs_only_in_project_mode_and_covers_definition_errors(self):
        bad = patch_for("x" * 251)
        for mode in (None, "weatherforecast"):
            with self.subTest(mode=mode):
                result, invoke = self.dispatch([bad], mode=mode)
                invoke.assert_called_once()
                self.assertNotIn("verificationRetry", result["output"])
                repository.bare("update-ref", "HEAD", self.base)
        cases = {"missing manifest": patch_for(manifest=False), "missing file": patch_for(script=False),
                 "bad kind": patch_for(kind="python"),
                 "duplicate ids": patch_for(checks=[{"id": "a", "criterion": "c", "kind": "shell", "path": "check.sh"}] * 2)}
        unusable = patch_for(script=False, path="n" * 300 + ".sh")
        repository.bare("update-ref", "HEAD", self.base)
        result, invoke = self.dispatch([unusable])
        invoke.assert_called_once()
        self.assertEqual(result["status"], "succeeded")
        self.assertNotIn("verificationRetry", result["output"])
        self.assertNotIn(str(self.work), json.dumps(result))
        for name, text in cases.items():
            with self.subTest(name=name):
                repository.bare("update-ref", "HEAD", self.base)
                result, invoke = self.dispatch([text, patch_for("fine")])
                self.assertEqual(invoke.call_count, 2)
                self.assertIs(result["output"]["verificationRetry"]["fixed"], True)

    def test_prompt_states_the_criterion_limit_and_valid_diff_is_untouched(self):
        result, invoke = self.dispatch([patch_for("fine")])
        invoke.assert_called_once()
        self.assertIn("Each check needs a criterion of at most 240 characters", invoke.call_args.args[1])
        self.assertNotIn("verificationRetry", result["output"])


if __name__ == "__main__":
    unittest.main()
