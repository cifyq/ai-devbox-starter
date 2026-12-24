import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import JobError, bounded_reply_artifact
import job
import repository
import roles

DIFF = "diff --git a/new.txt b/new.txt\nnew file mode 100644\n--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+hello\n"
SECRET = "sk-fixture-secret-value"
parse = roles.parse_coder_reply


class ReplyParser(unittest.TestCase):
    def test_accepted_diff_forms_and_fence_narration(self):
        for reply in (DIFF, "Here is the change:\n\n" + DIFF, f"Intro\n```diff\n{DIFF}```\nDone.",
                      f"```patch\n{DIFF}```", f"Note\n```\n{DIFF}```\nTrailing narration."):
            with self.subTest(reply=reply[:30]):
                kind, value = parse(reply)
                self.assertEqual(kind, "diff")
                self.assertTrue(value.startswith("diff --git "))
                self.assertNotIn("narration", value)
                self.assertNotIn("```", value)

    def test_ambiguous_or_unusable_replies_are_invalid(self):
        for reply in (f"```diff\n{DIFF}```\n```diff\n{DIFF}```", f"```diff\n{DIFF}```\n```json\n{{\"cannot_implement\":\"x\"}}\n```",
                      f"```python\nprint(1)\n```\n{DIFF}", "I would convert the Python code to C#.",
                      f"```diff\n{DIFF}", '{"no_code_change":"x"}', '{"cannot_implement":"x","extra":1}',
                      '{"cannot_implement":"a","cannot_implement":"b"}', '{"cannot_implement":"  "}',
                      '{"needs_input":{"question":"q"}}'):
            with self.subTest(reply=reply[:40]):
                self.assertEqual(parse(reply)[0], "invalid")

    def test_json_replies(self):
        self.assertEqual(parse('{"cannot_implement":"No Python code exists."}'), ("cannot_implement", "No Python code exists."))
        self.assertEqual(parse('```json\n{"cannot_implement":"r"}\n```'), ("cannot_implement", "r"))
        self.assertEqual(parse('{"no_code_change":"retest"}', allow_no_change=True), ("no_code_change", "retest"))
        self.assertEqual(parse('{"needs_input":{}}', allow_needs_input=True)[0], "invalid")
        self.assertEqual(parse('{"use_branch":"branch-2"}', branches={"branch-1", "branch-2"}), ("use_branch", "branch-2"))
        for reply, branches in (('{"use_branch":"branch-2"}', None), ('{"use_branch":"branch-3"}', {"branch-2"}),
                                ('{"use_branch":"main"}', {"main"}), ('{"use_branch":2}', {"branch-2"}),
                                ('{"use_branch":"branch-2","cannot_implement":"x"}', {"branch-2"})):
            self.assertEqual(parse(reply, branches=branches)[0], "invalid")

    def test_saved_reply_is_redacted_bounded_and_clean(self):
        body = f"token {SECRET}\x00\x07ok\n" + "x" * 20_000 + "TAIL-END"
        saved = bounded_reply_artifact("coder-reply-1.txt", body, [SECRET])
        self.assertLessEqual(len(saved["content"].encode()), 8192)
        self.assertNotIn(SECRET, saved["content"])
        self.assertIn("[redacted]", saved["content"])
        self.assertIn("[truncated]", saved["content"])
        self.assertTrue(saved["content"].endswith("TAIL-END"))
        self.assertNotIn("\x00", saved["content"])
        self.assertNotIn("\x07", saved["content"])
        # Control characters cannot split a credential, and the cut cannot leave a fragment of one.
        self.assertEqual(bounded_reply_artifact("n", "pa\x00ss", ["pass"])["content"], "[redacted]")
        for offset in (6140, 6144 - 10, 6144 - 3, 6144):
            text = "y" * offset + "s3cr3t-at-the-cut-" + "z" * 9000
            cut = bounded_reply_artifact("n", text, ["s3cr3t-at-the-cut-"])["content"]
            self.assertNotIn("s3cr3t", cut)
            self.assertNotIn("the-cut-", cut)

    def test_unfenced_patch_is_cut_at_the_last_hunk(self):
        prose = "Done. This adds a greeting file."
        for suffix in ("", "\n\n" + prose, "\n" + prose):
            kind, value = parse("Here you go:\n" + DIFF + suffix)
            self.assertEqual((kind, value), ("diff", DIFF.rstrip("\n")))
        two = DIFF + DIFF.replace("new.txt", "other.txt")
        self.assertEqual(parse("Intro\n" + two + "\nThanks")[1], two.rstrip("\n"))
        # Diff-like lines directly after a hunk are part of an undercounted patch, as git apply --recount treats them.
        self.assertEqual(parse("Here you go:\n" + DIFF + "+ more\n")[1], DIFF + "+ more")
        # After a blank line they are cut-off changes or bullets: reject rather than commit or drop.
        for leftover in ("+ Also added a greeting file.", "- Removed a thing", "  indented narration"):
            with self.subTest(leftover=leftover):
                self.assertEqual(parse("Here you go:\n" + DIFF + "\n" + leftover + "\n")[0], "invalid")

    def test_git_header_lines_after_the_separator_are_invalid(self):
        for leftover in ("diff --git a/new.txt b/new.txt\nold mode 100644\nnew mode 100755",
                         "old mode 100644", "rename from a.txt", "similarity index 100%", "--- a/x", "+++ b/x"):
            with self.subTest(leftover=leftover):
                self.assertEqual(parse("Intro\n" + DIFF + "\n" + leftover + "\n")[0], "invalid")

    def test_undercounted_bare_diffs_keep_all_contiguous_lines(self):
        one = DIFF.replace("+hello\n", "+hello\n+world\n")
        two = one + one.replace("new.txt", "other.txt")
        for reply in (one, "Intro\n" + one + "\nBye.", two, "Intro\n" + two + "\n\nBye."):
            with self.subTest(reply=reply[:20] + str(len(reply))):
                kind, value = parse(reply)
                self.assertEqual(kind, "diff")
                self.assertIn("+world", value)
                self.assertNotIn("Bye", value)
        self.assertEqual(parse("Intro\n" + two)[1].count("+world"), 2)

    def test_fenced_diff_with_another_unfenced_diff_is_invalid(self):
        self.assertEqual(parse(f"```diff\n{DIFF}```\n{DIFF}")[0], "invalid")
        self.assertEqual(parse(f"```diff\n{DIFF}```\nNo second change.")[0], "diff")


class CoderDispatch(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.payload = {"node": {"id": "build", "type": "coder", "config": {"agent": "codex", "prompt": "Convert it."}},
                        "source": self.source, "previous": {},
                        "connections": [{"provider": "codex", "name": "m", "secret": SECRET}]}

    def dispatch(self, payload=None):
        with tempfile.TemporaryDirectory(dir=self.work) as directory:
            return job.dispatch(self.payload if payload is None else payload, io.BytesIO(), Path(directory))

    def coder_refs(self):
        return [line for line in repository.bare("show-ref").stdout.decode().splitlines() if "refs/studio/coder/" in line]

    def test_prose_reply_retries_once_then_fails_with_redacted_artifacts(self):
        replies = [(f"I will port it. {SECRET}", []), ("Still prose, no diff.", [])]
        with patch.object(roles, "invoke_role", side_effect=replies) as invoke:
            failed = self.dispatch()
        self.assertEqual(invoke.call_count, 2)
        output = failed["output"]
        self.assertEqual((failed["status"], output["errorCode"], output["changed"]), ("failed", "coder_format_invalid", False))
        self.assertIn("complete, bounded unified Git diff", output["summary"])
        self.assertEqual([item["name"] for item in output["artifacts"]], ["coder-reply-1.txt", "coder-reply-2.txt"])
        self.assertIn("[redacted]", output["artifacts"][0]["content"])
        self.assertNotIn(SECRET, str(failed))
        self.assertEqual(self.coder_refs(), [])
        retry_prompt = invoke.call_args_list[1].args[1]
        self.assertIn("Your previous reply could not be used", retry_prompt)
        self.assertNotIn("I will port it", retry_prompt)

    def test_lenient_reply_commits_and_a_valid_retry_commits_and_redispatch_skips_the_model(self):
        with patch.object(roles, "invoke_role", side_effect=[("No diff yet.", []), (f"Done:\n```diff\n{DIFF}```\nbye", [])]) as invoke:
            result = self.dispatch()
            self.assertEqual(invoke.call_count, 2)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(self.coder_refs()), 1)
        with patch.object(roles, "invoke_role") as invoke:
            self.assertEqual(self.dispatch(), result)
            invoke.assert_not_called()

    def test_undercounted_bare_diff_commits_every_line(self):
        one = DIFF.replace("+hello\n", "+hello\n+world\n")
        two = one.replace("new.txt", "a.txt") + one.replace("new.txt", "b.txt")
        for reply in (one, "Here:\n" + two + "\nDone."):
            with patch.object(roles, "invoke_role", return_value=(reply, [])) as invoke:
                result = self.dispatch(dict(self.payload, node=dict(self.payload["node"], id=f"n{len(reply)}")))
            invoke.assert_called_once()
            self.assertEqual(result["status"], "succeeded")
            self.assertIn("+world", result["output"]["artifacts"][0]["content"])

    def test_cannot_implement_fails_without_retry(self):
        reply = '{"cannot_implement":"There is no Python code\\nin this repository."}'
        with patch.object(roles, "invoke_role", return_value=(reply, [])) as invoke:
            failed = self.dispatch()
        invoke.assert_called_once()
        output = failed["output"]
        self.assertEqual((failed["status"], output["errorCode"]), ("failed", "coder_cannot_implement"))
        self.assertEqual(output["reason"], "There is no Python code\nin this repository.")
        self.assertIn("There is no Python code in this repository.", output["summary"])
        self.assertNotIn("\n", output["summary"])
        self.assertEqual(self.coder_refs(), [])

    def test_no_retry_after_mcp_calls(self):
        with patch.object(roles, "invoke_role", return_value=("prose", [{"server": "s", "name": "t"}])) as invoke:
            with self.assertRaisesRegex(JobError, "bounded unified Git diff"):
                self.dispatch()
        invoke.assert_called_once()

    def test_initial_patch_that_does_not_apply_keeps_the_redacted_reply(self):
        reply = "diff --git a/missing.txt b/missing.txt\n--- a/missing.txt\n+++ b/missing.txt\n@@ -1 +1 @@\n-old\n+new\n"
        with patch.object(roles, "invoke_role", return_value=(reply + SECRET, [])):
            failed = self.dispatch()
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["output"]["errorCode"], "coder_patch_rejected")
        self.assertEqual([item["name"] for item in failed["output"]["artifacts"]], ["coder-reply-1.txt"])
        self.assertNotIn(SECRET, str(failed))
        self.assertEqual(self.coder_refs(), [])

    def test_clarification_value_that_is_not_an_object_is_ignored(self):
        with patch.object(roles, "invoke_role", return_value=(DIFF, [])):
            self.assertEqual(self.dispatch(dict(self.payload, clarification=None))["status"], "succeeded")

    def test_prompt_documents_cannot_implement_and_still_asks_for_a_bare_diff(self):
        with patch.object(roles, "invoke_role", return_value=(DIFF, [])) as invoke:
            self.dispatch()
        prompt = invoke.call_args.args[1]
        self.assertIn('{"cannot_implement":"short reason"}', prompt)
        self.assertIn("Return one complete unified Git diff", prompt)
        self.assertNotIn("narration", prompt)
        self.assertNotIn("fence", prompt)


class CorrectionDispatch(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.rejected = repository.record_patch("build", DIFF, repository.checkout(self.work / "initial"))
        self.repair = {"round": 1, "coderId": "build", "reviewerId": "review", "expectedSnapshot": self.rejected,
                       "findings": ["Add a second file."]}
        self.payload = {"node": {"id": "build", "type": "coder", "config": {"agent": "codex", "prompt": "Fix it."}},
                        "source": self.source, "previous": {}, "repair": self.repair}

    def test_target_conflict_and_staging_make_one_call_and_keep_their_outcomes(self):
        conflict = dict(self.repair, mergeConflict={"reviewedSnapshot": repository.snapshot(repository.BASE),
                                                    "targetSnapshot": self.rejected})
        cases = (("target", dict(self.payload, repair=conflict)),
                 ("staging", dict(self.payload, stagingCorrection={"cycle": 1, "baseSnapshot": self.rejected})))
        for name, payload in cases:
            for reply in ("prose only", '{"cannot_implement":"Nothing to fix."}'):
                with self.subTest(name=name, reply=reply[:12]), patch.object(
                        repository, "conflict_evidence", return_value=("main", "reviewed patch", [])), patch.object(
                        roles, "invoke_role", return_value=(reply, [])) as invoke, tempfile.TemporaryDirectory(dir=self.work) as directory:
                    failed = job.dispatch(payload, io.BytesIO(), Path(directory))
                invoke.assert_called_once()
                self.assertEqual(failed["status"], "failed")
                self.assertNotIn("errorCode", failed["output"])
                self.assertEqual(bool(failed["output"]["artifacts"]), name == "target")
                if "cannot" in reply:
                    self.assertIn("Nothing to fix.", failed["output"]["summary"])


if __name__ == "__main__":
    unittest.main()
