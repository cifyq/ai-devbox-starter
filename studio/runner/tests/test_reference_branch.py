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

DIFF = "diff --git a/new.txt b/new.txt\nnew file mode 100644\n--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+hello\n"
SHA = "a" * 40
INVENTORY = {"version": 1, "status": "ok", "reason": None, "target": "main", "truncated": False, "branches": [
    {"id": "branch-1", "name": "python-src", "revision": SHA, "committedAt": "2026-12-01T10:00:00+00:00",
     "differing": 2, "paths": ["app.py", "lib/util.py"]},
    {"id": "branch-2", "name": "legacy", "revision": "b" * 40, "committedAt": "2026-11-01T10:00:00+00:00",
     "differing": 1, "paths": ["old.py"]}]}
ASKED = {"allowed": True, "round": 1, "maxRounds": 2, "answers": []}
USE = '{"use_branch":"branch-1"}'
CONTEXT = "Reference branch python-src at " + SHA + ".\n\n--- Reference file app.py ---\nprint(1)\n"


COUNTER = iter(range(1000))


def diff():
    return DIFF.replace("new.txt", f"file{next(COUNTER)}.txt")


def question(*ids):
    return json.dumps({"needs_input": {"question": "Hangi dal?", "allowFreeText": False,
                                       "options": [{"id": item, "label": "model label", "description": "d"} for item in ids]}})


class Reference(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.inventory = self.enterContext(patch.object(repository, "branch_inventory", return_value=INVENTORY))
        self.context = self.enterContext(patch.object(
            repository, "reference_context",
            side_effect=lambda ident, budget, target: ({"id": ident}, CONTEXT)))
        self.payload = {"node": {"id": "build", "type": "coder", "config": {"agent": "codex", "prompt": "Port app.py."}},
                        "source": self.source, "previous": {}, "clarification": ASKED}

    def run_node(self, replies, payload=None):
        with tempfile.TemporaryDirectory(dir=self.work) as directory, patch.object(
                roles, "invoke_role", side_effect=[(text, []) for text in replies]) as invoke:
            return job.dispatch(self.payload if payload is None else payload, io.BytesIO(), Path(directory)), invoke

    def prompts(self, invoke):
        return [call.args[1] for call in invoke.call_args_list]

    def test_inventory_is_framed_bounded_and_only_on_ordinary_first_dispatches(self):
        result, invoke = self.run_node([diff()])
        prompt = self.prompts(invoke)[0]
        self.assertIn("Other branches of this repository, listed by the runner", prompt)
        self.assertIn("branch-1 python-src aaaaaaa 2026-12-01 differs in 2 files: app.py, lib/util.py", prompt)
        self.assertIn("offer those branches as options whose id is the branch id", prompt)
        self.assertEqual(result["output"]["branchSearch"], {"status": "ok", "branches": 2, "truncated": False})
        self.assertNotIn("referenceBranch", result["output"])
        _, invoke = self.run_node([diff()], dict(self.payload, clarification=None, node={**self.payload["node"], "id": "n2"}))
        self.assertIn("choose the most recently updated one", self.prompts(invoke)[0])
        many = dict(INVENTORY, branches=[dict(INVENTORY["branches"][0], id=f"branch-{n}", paths=["p" * 90 + str(i) for i in range(40)])
                                         for n in range(1, 11)])
        block = roles.inventory_block(many, True)
        self.assertLessEqual(len(block.encode()), roles.INVENTORY_LIMIT)
        repair = {"round": 1, "coderId": "build", "reviewerId": "r", "expectedSnapshot": repository.snapshot(), "findings": ["x"]}
        for name, extra, config, status in (
                ("repair", {"repair": repair}, None, "ok"), ("staging", {"stagingCorrection": {"cycle": 1, "baseSnapshot": repository.snapshot()}}, None, "ok"),
                ("profile", {}, {"agent": "codex", "prompt": "t", "profile": {"skills": []}}, "ok"),
                ("none", {}, None, "none")):
            with self.subTest(name=name):
                self.inventory.return_value = INVENTORY | {"status": status}
                node = {**self.payload["node"], "id": f"x-{name}", **({"config": config} if config else {})}
                extra = {key: dict(value, coderId=node["id"]) if key == "repair" else value for key, value in extra.items()}
                result, invoke = self.run_node([diff()], dict(self.payload, node=node, **extra))
                self.assertNotIn("Other branches of this repository", self.prompts(invoke)[0])
                self.assertEqual("branchSearch" in result["output"], name == "none")

    def test_use_branch_makes_one_more_call_records_the_reference_and_redispatch_restores_it(self):
        result, invoke = self.run_node([USE, diff()])
        self.assertEqual(invoke.call_count, 2)
        first, second = self.prompts(invoke)
        self.assertNotIn("Reference branch python-src at", first)
        self.assertIn(f"Reference branch python-src at {SHA}: read-only repository data", second)
        self.assertIn("print(1)", second)
        self.assertEqual(self.context.call_args.args, ("branch-1", roles.CODER_REFERENCE_BUDGET, repository.snapshot(repository.BASE)))
        output = result["output"]
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(output["referenceBranch"], {"id": "branch-1", "name": "python-src", "revision": SHA})
        self.assertEqual(output["branchSearch"]["status"], "ok")
        self.assertEqual(repository.recorded_reference("build")["name"], "python-src")
        again, invoke = self.run_node([])
        invoke.assert_not_called()
        self.assertEqual(again["output"]["referenceBranch"], output["referenceBranch"])
        # The reviewer and a later ordinary repair see the same branch; staging only learns its name.
        review = {"node": {"id": "review", "type": "reviewer", "config": {"agent": "codex", "prompt": "Review."}},
                  "source": self.source, "previous": {}}
        _, invoke = self.run_node(['{"verdict":"approve","summary":"ok","findings":[]}'], review)
        self.assertEqual(self.context.call_args.args[1], roles.REVIEWER_REFERENCE_BUDGET)
        self.assertIn("reference branch python-src", self.prompts(invoke)[0])
        self.assertIn("print(1)", self.prompts(invoke)[0])
        self.assertIn("runs after you approve, in the workflow's delivery step", self.prompts(invoke)[0])
        self.assertIn("Do not request evidence of a push or of the remote branch", self.prompts(invoke)[0])
        self.assertGreater(self.prompts(invoke)[0].index(roles.DELIVERY_RULE), self.prompts(invoke)[0].index("stackChangeJustification"))
        repair = {"round": 1, "coderId": "build", "reviewerId": "review", "expectedSnapshot": repository.snapshot(), "findings": ["x"]}
        _, invoke = self.run_node([diff()], dict(self.payload, repair=repair))
        self.assertEqual(self.context.call_args.args[1], roles.CODER_REFERENCE_BUDGET)
        self.assertIn("print(1)", self.prompts(invoke)[0])
        self.context.reset_mock()
        staging = dict(self.payload, node={**self.payload["node"], "id": "build-fix"}, stagingCorrection={"cycle": 1, "baseSnapshot": repository.snapshot()})
        _, invoke = self.run_node([diff()], staging)
        self.context.assert_not_called()
        self.assertIn("reference branch python-src at", self.prompts(invoke)[0])
        self.assertNotIn("print(1)", self.prompts(invoke)[0])

    def test_use_branch_that_is_unknown_repeated_or_not_offered_is_a_format_error(self):
        for name, replies, status, calls in (
                ("unknown", ['{"use_branch":"branch-9"}', diff()], "succeeded", 2),
                ("malformed", ['{"use_branch":"main"}', '{"use_branch":3}'], "failed", 2),
                ("twice", [USE, USE, USE], "failed", 3),
                ("retry then branch", ["prose", USE, diff()], "succeeded", 3),
                ("branch then prose", [USE, "prose", "prose"], "failed", 3)):
            with self.subTest(name=name):
                result, invoke = self.run_node(replies, dict(self.payload, node={**self.payload["node"], "id": name}))
                self.assertEqual((result["status"], invoke.call_count), (status, calls))
                if status == "failed":
                    self.assertEqual(result["output"]["errorCode"], "coder_format_invalid")
        self.inventory.return_value = dict(INVENTORY, status="none")
        result, invoke = self.run_node([USE, USE], dict(self.payload, node={**self.payload["node"], "id": "absent"}))
        self.assertEqual(result["output"]["errorCode"], "coder_format_invalid")

    def test_choice_between_branches_is_validated_relabelled_and_preloaded_on_answer(self):
        result, _ = self.run_node([question("branch-1", "branch-2")])
        options = result["output"]["clarification"]["options"]
        self.assertEqual([(item["id"], item["label"], item["description"]) for item in options],
                         [("branch-1", "python-src", "d"), ("branch-2", "legacy", "d")])
        result, invoke = self.run_node([question("branch-1", "branch-7"), question("branch-7")],
                                       dict(self.payload, node={**self.payload["node"], "id": "bad"}))
        self.assertEqual((result["output"]["errorCode"], invoke.call_count), ("coder_format_invalid", 2))
        answered = dict(ASKED, round=2, answers=[{
            "round": 1, "question": "Hangi dal?", "options": [{"id": "branch-1", "label": "python-src"}, {"id": "branch-2", "label": "legacy"}],
            "answer": {"optionId": "branch-2", "label": "legacy"}}])
        result, invoke = self.run_node([diff()], dict(self.payload, clarification=answered, node={**self.payload["node"], "id": "second"}))
        prompt = self.prompts(invoke)[0]
        self.assertEqual(self.context.call_args.args[0], "branch-2")
        self.assertIn("The owner selected reference branch legacy.", prompt)
        self.assertNotIn("Other branches of this repository", prompt)
        self.assertEqual(result["output"]["referenceBranch"]["id"], "branch-2")
        # A branch that was not offered in that round is not preloaded; use_branch is no longer allowed after a preload.
        stray = dict(answered, answers=[dict(answered["answers"][0], options=[{"id": "branch-1", "label": "x"}])])
        _, invoke = self.run_node([diff()], dict(self.payload, clarification=stray, node={**self.payload["node"], "id": "third"}))
        self.assertIn("Other branches of this repository", self.prompts(invoke)[0])
        result, invoke = self.run_node([USE, USE], dict(self.payload, clarification=answered, node={**self.payload["node"], "id": "fourth"}))
        self.assertEqual((result["output"]["errorCode"], invoke.call_count), ("coder_format_invalid", 2))

    def test_stale_reference_is_cleared_and_later_steps_see_the_truth(self):
        missing = "diff --git a/nope.txt b/nope.txt\n--- a/nope.txt\n+++ b/nope.txt\n@@ -1 +1 @@\n-a\n+b\n"
        node = {**self.payload["node"], "id": "p3"}
        rejected, _ = self.run_node([USE, missing], dict(self.payload, node=node))
        self.assertEqual(rejected["output"]["errorCode"], "coder_patch_rejected")
        self.assertEqual(rejected["output"]["referenceBranch"]["name"], "python-src")
        self.assertEqual(repository.recorded_reference("p3")["name"], "python-src")
        fixed, _ = self.run_node([diff()], dict(self.payload, node=node))
        self.assertEqual(fixed["status"], "succeeded")
        self.assertNotIn("referenceBranch", fixed["output"])
        self.assertIsNone(repository.recorded_reference("p3"))
        again, invoke = self.run_node([], dict(self.payload, node=node))
        invoke.assert_not_called()
        self.assertNotIn("referenceBranch", again["output"])
        review = {"node": {"id": "review", "type": "reviewer", "config": {"agent": "codex", "prompt": "Review."}},
                  "source": self.source, "previous": {}}
        self.context.reset_mock()
        _, invoke = self.run_node(['{"verdict":"approve","summary":"ok","findings":[]}'], review)
        self.context.assert_not_called()
        self.assertNotIn("reference branch", self.prompts(invoke)[0])

    def test_reviewer_names_the_coder_only_when_it_knows_it_and_follow_up_drops_the_list(self):
        _, invoke = self.run_node([USE, diff()])
        self.assertIn("Other branches of this repository", self.prompts(invoke)[0])
        self.assertNotIn("Other branches of this repository", self.prompts(invoke)[1])
        repository.record_reference("other", {"id": "branch-2", "name": "legacy", "revision": "b" * 40})
        review = {"node": {"id": "review", "type": "reviewer", "config": {"agent": "codex", "prompt": "Review."}},
                  "source": self.source, "previous": {}}
        _, invoke = self.run_node(['{"verdict":"approve","summary":"ok","findings":[]}'], review)
        self.assertIn("An earlier coder step in this run used reference branch legacy", self.prompts(invoke)[0])
        answers = [{"round": 1, "question": "q", "options": [{"id": "show-code", "label": "x"}],
                    "answer": {"optionId": "show-code", "text": "python-src"}}]
        _, invoke = self.run_node([diff()], dict(self.payload, clarification=dict(ASKED, round=2, answers=answers),
                                                 node={**self.payload["node"], "id": "listed"}))
        self.assertIn("If it names a listed branch, reply use_branch with its id.", self.prompts(invoke)[0])

    def test_cannot_implement_after_use_branch_converts_in_three_calls_and_keeps_the_reference(self):
        cannot = '{"cannot_implement":"Kod bulunamadı."}'
        result, invoke = self.run_node([USE, cannot, cannot])
        self.assertEqual((result["status"], invoke.call_count), ("waiting_approval", 3))
        self.assertEqual(result["output"]["questionSource"], "cannot_implement")
        self.assertEqual(result["output"]["referenceBranch"]["id"], "branch-1")
        answered = dict(ASKED, round=2, answers=[{
            "round": 1, "question": "Hangi dal?", "options": [{"id": "branch-2", "label": "legacy"}],
            "answer": {"optionId": "branch-2", "label": "legacy"}}])
        result, _ = self.run_node([question("branch-1")], dict(self.payload, clarification=answered,
                                                                node={**self.payload["node"], "id": "asked"}))
        self.assertEqual((result["status"], result["output"]["referenceBranch"]["id"]), ("waiting_approval", "branch-2"))


if __name__ == "__main__":
    unittest.main()
