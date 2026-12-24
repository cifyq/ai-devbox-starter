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

ASKED = {"allowed": True, "round": 1, "maxRounds": 2, "answers": []}
CODE_ONLY = {"round": 1, "question": "Nasıl ilerleyelim?", "options": [{"id": "code-only", "label": "Kod"}],
             "answer": {"optionId": "code-only", "label": "Kod"}}
REPORT = "Silinebilecek dallar: feature/old. Sahibi doğrulamalıdır.\nİkinci satır\tsekme"


def unsupported(**changes):
    value = {"operation": "Uzak dalları sil", "codePart": True, "report": REPORT} | changes
    return json.dumps({"unsupported_operation": value})


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.config = {"agent": "codex", "prompt": "Gereksiz branchleri sil."}

    def dispatch(self, text, clarification=ASKED, config=None, **extra):
        payload = {"node": {"id": "build", "type": "coder", "config": config or self.config},
                   "source": self.source, "previous": {}, "clarification": clarification} | extra
        replies = [(item, []) for item in text] if isinstance(text, list) else None
        with tempfile.TemporaryDirectory(dir=self.work) as directory, \
                patch.object(roles, "invoke_role", side_effect=replies, return_value=(text, [])) as invoke:
            return job.dispatch(payload, io.BytesIO(), Path(directory)), invoke

    def test_prompt_rule_everywhere_and_reply_form_only_when_ordinary(self):
        repair = {"round": 1, "coderId": "build", "reviewerId": "r", "expectedSnapshot": repository.snapshot(),
                  "findings": ["x"]}
        for name, extra in (("ordinary", {}), ("correction", {"repair": repair})):
            _, invoke = self.dispatch("no diff", **extra)
            prompt = invoke.call_args_list[0].args[1]
            with self.subTest(name=name):
                self.assertIn("Studio cannot delete, rename or create remote branches or tags", prompt)
                self.assertIn("Never write scripts, tools or tests that perform such an operation.", prompt)
                self.assertEqual('{"unsupported_operation":{"operation"' in prompt, name == "ordinary")

    def test_valid_reply_pauses_with_the_fixed_question_and_report(self):
        snapshot = repository.snapshot()
        result, invoke = self.dispatch(unsupported())
        invoke.assert_called_once()
        output = result["output"]
        self.assertEqual(result["status"], "waiting_approval")
        self.assertEqual((output["kind"], output["questionSource"], output["operation"], output["codePart"],
                          output["report"], output["changed"], output["snapshot"]),
                         ("clarification", "unsupported_operation", "Uzak dalları sil", True, REPORT, False, snapshot))
        question = output["clarification"]
        self.assertTrue(question["question"].startswith(
            "Bu görev Studio'nun yapamadığı bir işlem istiyor: Uzak dalları sil. Studio yalnızca"))
        self.assertTrue(question["question"].endswith("Kodlayıcının önerisi aşağıdaki raporda. Nasıl ilerleyelim?"))
        self.assertEqual([option["id"] for option in question["options"]], ["code-only"])
        self.assertIs(question["allowFreeText"], True)
        self.assertEqual([line for line in repository.bare("show-ref").stdout.decode().splitlines()
                          if "refs/studio/coder/" in line], [])

    def test_no_code_part_offers_free_text_only(self):
        result, _ = self.dispatch(unsupported(codePart=False))
        question = result["output"]["clarification"]
        self.assertEqual((question["options"], question["allowFreeText"], result["output"]["codePart"]),
                         ([], True, False))

    def test_report_is_cleaned_and_malformed_replies_take_the_single_retry(self):
        result, _ = self.dispatch(unsupported(report="a\u0000b‮c\nd", operation="x\n​y"))
        self.assertEqual((result["output"]["report"], result["output"]["operation"]), ("abc\nd", "xy"))
        result, _ = self.dispatch(unsupported(report="\n" * 2500 + "r" * 4000 + "\n" * 2500))
        self.assertEqual(result["output"]["report"], "r" * 4000)
        bad = (json.dumps({"unsupported_operation": {"operation": "x", "codePart": True}}),
               unsupported(codePart="yes"), unsupported(operation=""), unsupported(operation="x" * 201),
               unsupported(report=" \n"), unsupported(report="x" * 4001),
               json.dumps({"unsupported_operation": {"operation": "x", "codePart": True, "report": "r", "x": 1}}))
        for text in bad:
            with self.subTest(text=text[:60]):
                result, invoke = self.dispatch([text, unsupported()])
                self.assertEqual(invoke.call_count, 2)
                self.assertIn("could not be used", invoke.call_args_list[1].args[1])
                self.assertEqual(result["status"], "waiting_approval")
        result, invoke = self.dispatch([bad[0], bad[0]])
        self.assertEqual((result["status"], result["output"]["errorCode"], invoke.call_count),
                         ("failed", "coder_format_invalid", 2))

    def test_not_askable_ordinary_step_fails_with_the_report(self):
        result, invoke = self.dispatch(unsupported(), clarification=None)
        invoke.assert_called_once()
        output = result["output"]
        self.assertEqual((result["status"], output["errorCode"], output["reason"], output["report"], output["changed"]),
                         ("failed", "unsupported_operation", "Uzak dalları sil", REPORT, False))
        self.assertEqual(output["summary"], "The task asks for an operation Studio cannot perform: Uzak dalları sil")

    def test_other_steps_and_code_only_answers_are_invalid(self):
        repair = {"round": 1, "coderId": "build", "reviewerId": "r", "expectedSnapshot": repository.snapshot(),
                  "findings": ["x"]}
        asked = dict(ASKED, round=2, answers=[CODE_ONLY])
        staging = {"cycle": 1, "baseSnapshot": repository.snapshot()}
        for name, kwargs, reason in (("correction", {"repair": repair}, "not available for this step"),
                                     ("profile", {"config": dict(self.config, profile={"skills": []})},
                                      "not available for this step"),
                                     ("staging", {"stagingCorrection": staging}, "not available for this step"),
                                     ("code-only", {"clarification": asked}, "already chose the code-only part")):
            with self.subTest(name=name):
                result, invoke = self.dispatch([unsupported(), unsupported()], **kwargs)
                self.assertNotEqual(result["output"].get("errorCode"), "unsupported_operation")
                self.assertNotEqual(result["status"], "waiting_approval")
                if name == "code-only":
                    self.assertIn(reason, invoke.call_args_list[1].args[1])
                    self.assertIn("The owner chose only the file-change part of the task.",
                                  invoke.call_args_list[0].args[1])

    def test_code_only_guidance_line(self):
        line = roles.answer_guidance({"answers": [CODE_ONLY]})
        self.assertIn("Do not implement, script or test the unsupported operation", line)


if __name__ == "__main__":
    unittest.main()
