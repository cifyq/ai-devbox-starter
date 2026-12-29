import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import job
import repository
import roles
from test_reference_branch import CONTEXT, INVENTORY, USE
from test_verification_preflight import patch_for

DIFF = "diff --git a/hello.txt b/hello.txt\nnew file mode 100644\n--- /dev/null\n+++ b/hello.txt\n@@ -0,0 +1 @@\n+hi\n"
ASKED = {"allowed": True, "round": 1, "maxRounds": 2, "answers": []}
# SHA-256 of the prompts as they were before the execution and interaction fields existed.
# Payloads without an environment payload (no registries, no services) must still build exactly those prompts.
GOLDEN = "64af2ad74fef534867fe51c6b69fb9c28b46cad0f91a3e0b5b0412e897d981ed"


def unsupported(**changes):
    value = {"operation": "Uzak dalları sil", "codePart": True, "report": "Elle silin."} | changes
    return json.dumps({"unsupported_operation": value})


class Harness(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.snapshot = repository.snapshot()

    def dispatch(self, replies, config=None, node_id="build", **extra):
        config = {"agent": "codex", "prompt": "Gereksiz branchleri sil."} | (config or {})
        payload = {"node": {"id": node_id, "type": "coder", "config": config}, "source": self.source,
                   "previous": {}} | extra
        replies = [(item, []) for item in replies]
        with tempfile.TemporaryDirectory(dir=self.work) as directory, \
                patch.object(roles, "invoke_role", side_effect=replies) as invoke:
            return job.dispatch(payload, io.BytesIO(), Path(directory)), invoke


class PromptsWithoutNewFields(Harness):
    def prompts(self):
        found = []
        repair = {"round": 1, "coderId": "build", "reviewerId": "r", "expectedSnapshot": self.snapshot,
                  "findings": ["Add a test."]}
        for extra in ({}, {"clarification": ASKED}, {"verificationMode": "project"}, {"repair": repair},
                      {"repair": repair, "repairClarification": None}):
            _, invoke = self.dispatch(["not a diff"] * 2, **extra)
            found.append(invoke.call_args_list[0].args[1].replace(self.snapshot, "SNAPSHOT"))
        return found

    def test_payloads_without_execution_and_interaction_build_the_same_prompts_as_before(self):
        digest = hashlib.sha256(json.dumps(self.prompts()).encode()).hexdigest()
        self.assertEqual(digest, GOLDEN)

    def test_ask_and_absent_interaction_still_pause_for_the_owner(self):
        for config in ({}, {"interaction": "ask"}, {"execution": "prompt", "interaction": "ask"}):
            with self.subTest(config=config):
                result, invoke = self.dispatch([unsupported()], config, clarification=ASKED)
                self.assertEqual((result["status"], result["output"]["questionSource"]),
                                 ("waiting_approval", "unsupported_operation"))
                self.assertEqual({key: result["output"].get(key) for key in ("execution", "interaction")},
                                 {key: config.get(key) for key in ("execution", "interaction")})


class AutonomousPromptMode(Harness):
    CONFIG = {"interaction": "autonomous"}

    def test_unsupported_part_with_code_is_reported_and_the_code_is_delivered(self):
        result, invoke = self.dispatch([unsupported(), DIFF], self.CONFIG, clarification=ASKED)
        output = result["output"]
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(output["unsupportedOperations"], [{"operation": "Uzak dalları sil", "report": "Elle silin."}])
        self.assertEqual(output["interaction"], "autonomous")
        self.assertEqual(invoke.call_count, 2)
        retry = invoke.call_args_list[1].args[1]
        self.assertIn("No project owner is available to answer.", retry)
        self.assertIn("Do not implement, script or test the unsupported operation", retry)
        self.assertNotIn("needs_input", invoke.call_args_list[0].args[1])
        self.assertEqual(repository.snapshot(), output["snapshot"])

    def test_unsupported_without_a_deliverable_part_fails_and_never_pauses(self):
        for replies in ([unsupported(codePart=False)], [unsupported(), unsupported()],
                        [unsupported(), json.dumps({"cannot_implement": "nothing is left"})]):
            with self.subTest(replies=replies):
                result, _ = self.dispatch(replies, self.CONFIG, clarification=ASKED)
                self.assertEqual((result["status"], result["output"]["errorCode"], result["output"]["reason"]),
                                 ("failed", "unsupported_operation", "Uzak dalları sil"))
                self.assertEqual(result["output"]["report"], "Elle silin.")
                self.assertEqual(repository.snapshot(), self.snapshot)

    def test_cannot_implement_fails_instead_of_asking_even_when_the_server_allows_questions(self):
        result, invoke = self.dispatch([json.dumps({"cannot_implement": "kod yok"})], self.CONFIG, clarification=ASKED)
        self.assertEqual((result["status"], result["output"]["errorCode"], invoke.call_count),
                         ("failed", "coder_cannot_implement", 1))
        self.assertNotIn("needs_input", invoke.call_args_list[0].args[1])

    def test_a_question_reply_is_not_accepted(self):
        question = json.dumps({"needs_input": {"question": "Hangisi?", "options": [], "allowFreeText": True}})
        result, _ = self.dispatch([question, question], self.CONFIG, clarification=ASKED)
        self.assertEqual((result["status"], result["output"]["errorCode"]), ("failed", "coder_format_invalid"))


class ModelCallBudget(Harness):
    """AR-2: the code-only re-invocation, branch loading and the verification retry share three model calls."""

    def test_no_order_of_the_recovery_steps_exceeds_three_calls(self):
        self.enterContext(patch.object(repository, "branch_inventory", return_value=INVENTORY))
        self.enterContext(patch.object(repository, "reference_context",
                                       side_effect=lambda ident, budget, target: ({"id": ident}, CONTEXT)))
        bad, good = patch_for("x" * 251), patch_for("ok")
        for number, replies in enumerate(([unsupported(), USE, bad, good], [USE, unsupported(), bad, good],
                                          [unsupported(), bad, good], ["no diff", unsupported(), bad, good])):
            with self.subTest(replies=[text[:20] for text in replies]):
                result, invoke = self.dispatch(
                    replies, {"interaction": "autonomous"}, f"n{number}", verificationMode="project", clarification=None)
                self.assertLessEqual(invoke.call_count, 3)
                self.assertNotEqual(result["status"], "waiting_approval")


if __name__ == "__main__":
    unittest.main()
