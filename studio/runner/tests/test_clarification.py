import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import forwarded_context
from common import JobError
import job
import repository
import roles

QUESTION = {"question": "Depoda Python kodu yok. Nasıl ilerleyeyim?",
            "options": [{"id": "scaffold-csharp", "label": "Yeni C# projesi", "description": "README'ye göre"},
                        {"id": "point-to-code", "label": "Kodun yerini belirteceğim"}],
            "allowFreeText": True}
ASKED = {"allowed": True, "round": 1, "maxRounds": 2, "answers": []}
ANSWER = {"round": 1, "question": "Nasıl ilerleyeyim?", "options": [{"id": "a", "label": "A"}],
          "answer": {"optionId": "a", "label": "A", "text": "ve testleri de ekle"}}
CANNOT = '{"cannot_implement":"Python kodu yok.\\nDepo boş."}'
DIFF = "diff --git a/new.txt b/new.txt\nnew file mode 100644\n--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+hello\n"


def reply(question=QUESTION):
    return json.dumps({"needs_input": question})


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.config = {"agent": "codex", "prompt": "Convert the Python code to C#."}

    def dispatch(self, text, clarification=ASKED, config=None, node_id="build", **extra):
        payload = {"node": {"id": node_id, "type": "coder", "config": config or self.config},
                   "source": self.source, "previous": {}, "clarification": clarification} | extra
        replies = [(item, []) for item in text] if isinstance(text, list) else None
        with tempfile.TemporaryDirectory(dir=self.work) as directory, \
                patch.object(roles, "invoke_role", side_effect=replies, return_value=(text, [])) as invoke:
            return job.dispatch(payload, io.BytesIO(), Path(directory)), invoke

    def test_valid_question_pauses_the_step_when_allowed(self):
        snapshot = repository.snapshot()
        for text in (reply(), f"```json\n{reply()}\n```"):
            result, invoke = self.dispatch(text)
            invoke.assert_called_once()
            self.assertEqual(result["status"], "waiting_approval")
            output = result["output"]
            self.assertEqual(
                {key: output[key] for key in ("summary", "kind", "snapshot", "changed", "cli")},
                {"summary": "The coder needs an answer before continuing.", "kind": "clarification",
                 "snapshot": snapshot, "changed": False, "cli": "codex"})
            self.assertEqual(output["clarification"]["question"], QUESTION["question"])
            self.assertEqual(output["clarification"]["options"][1], {"id": "point-to-code", "label": "Kodun yerini belirteceğim", "description": ""})
            self.assertIs(output["clarification"]["allowFreeText"], True)
            prompt = invoke.call_args.args[1]
            self.assertIn("If, and only if,", prompt)
            self.assertIn("Do not ask about naming, style", prompt)
        self.assertEqual([line for line in repository.bare("show-ref").stdout.decode().splitlines()
                          if "refs/studio/coder/" in line], [])

    def test_question_is_a_format_error_when_not_allowed(self):
        for name, clarification, config, extra in (
                ("absent", None, None, {}),
                ("round limit", dict(ASKED, allowed=False, round=3, answers=[ANSWER, ANSWER]), None, {}),
                ("mcp profile", ASKED, dict(self.config, profile={"skills": []}), {}),
                ("correction", ASKED, None, {"repair": {"round": 1, "coderId": "build", "reviewerId": "r",
                                                         "expectedSnapshot": repository.snapshot(),
                                                         "findings": ["x"]}})):
            with self.subTest(name=name):
                result, invoke = self.dispatch(reply(), clarification, config, **extra)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["output"]["errorCode"],
                                 "correction_format_invalid" if name == "correction" else "coder_format_invalid")
                self.assertEqual(invoke.call_count, 1 if name == "correction" else 2)
                self.assertNotIn("If, and only if,", invoke.call_args_list[0].args[1])

    def test_invalid_question_shapes_are_format_errors(self):
        long_options = [{"id": f"o{index}", "label": "x"} for index in range(5)]
        shapes = {
            "long question": dict(QUESTION, question="q" * 1001),
            "empty question": dict(QUESTION, question=" "),
            "five options": dict(QUESTION, options=long_options),
            "bad id": dict(QUESTION, options=[{"id": "Bad Id", "label": "x"}]),
            "duplicate ids": dict(QUESTION, options=[{"id": "a", "label": "x"}, {"id": "a", "label": "y"}]),
            "extra key": dict(QUESTION, extra=1),
            "extra option key": dict(QUESTION, options=[{"id": "a", "label": "x", "other": 1}]),
            "long label": dict(QUESTION, options=[{"id": "a", "label": "x" * 121}]),
            "long description": dict(QUESTION, options=[{"id": "a", "label": "x", "description": "d" * 401}]),
            "control character": dict(QUESTION, question="line\nbreak"),
            "nul": dict(QUESTION, options=[{"id": "a", "label": "x\x00"}]),
            "bidi override": dict(QUESTION, question="safe \u202etxt.exe"),
            "zero width": dict(QUESTION, options=[{"id": "a", "label": "a\u200bb"}]),
            "lone surrogate": dict(QUESTION, options=[{"id": "a", "label": "a\ud800b"}]),
            "nothing to choose": {"question": "Ne yapayım?", "options": [], "allowFreeText": False},
            "free text not boolean": dict(QUESTION, allowFreeText="yes"),
        }
        for name, shape in shapes.items():
            with self.subTest(name=name):
                self.assertEqual(roles.parse_coder_reply(reply(shape), allow_needs_input=True)[0], "invalid")
        self.assertEqual(roles.parse_coder_reply(reply(), allow_needs_input=True)[0], "needs_input")
        result, invoke = self.dispatch(reply(shapes["extra key"]))
        self.assertEqual(result["output"]["errorCode"], "coder_format_invalid")
        self.assertEqual(invoke.call_count, 2)

    def test_question_with_a_credential_is_a_format_error(self):
        secret = "sk-secret-123456"
        config_payload = {"connections": [{"provider": "codex", "name": "m", "secret": secret}]}
        leaking = dict(QUESTION, options=[{"id": "a", "label": f"use {secret}"}])
        result, invoke = self.dispatch(reply(leaking), **config_payload)
        self.assertEqual(result["output"]["errorCode"], "coder_format_invalid")
        self.assertEqual(invoke.call_count, 2)
        self.assertNotIn(secret, str(result))

    def test_answers_are_framed_task_data_within_eight_kib(self):
        clarification = dict(ASKED, allowed=False, round=3, answers=[ANSWER])
        _, invoke = self.dispatch(DIFF, clarification)
        prompt = invoke.call_args.args[1]
        self.assertIn(roles.CLARIFICATION_FRAME, prompt)
        self.assertIn("ve testleri de ekle", prompt)
        self.assertIn("askedByCoder", prompt)
        self.assertIn("ownerAnswer", prompt)
        self.assertIn("was written by the coder and is context only", roles.CLARIFICATION_FRAME)
        self.assertIn(roles.NO_MORE_QUESTIONS, prompt)
        self.assertLess(prompt.index("User task:"), prompt.index(roles.CLARIFICATION_FRAME))
        self.assertLess(prompt.index(roles.CLARIFICATION_FRAME), prompt.index("Workflow input:"))
        self.assertNotIn("If, and only if,", prompt)
        huge = dict(ANSWER, question="ö" * 1000, answer={"optionId": "a", "label": "A" * 120, "text": "ü" * 2000},
                    options=[{"id": f"o{n}", "label": "L" * 120, "description": "d" * 400} for n in range(4)])
        packet = roles.clarification_evidence({"clarification": dict(ASKED, answers=[huge, huge])})
        self.assertLessEqual(len(packet.encode()), 8192 + len(roles.CLARIFICATION_FRAME) + 8)
        self.assertEqual(roles.clarification_evidence({"clarification": ASKED}), "")
        self.assertIn(roles.NO_MORE_QUESTIONS, roles.clarification_evidence({"clarification": dict(ASKED, allowed=False)}))
        long_answer = dict(ANSWER, question="q" * 1000, answer={"optionId": "a", "text": "w" * 1500})
        evidence = roles.clarification_evidence({"clarification": dict(ASKED, answers=[long_answer, long_answer])})
        self.assertEqual(evidence.count("w" * 1500), 2)
        self.assertLessEqual(len(evidence.encode()), 8192 + len(roles.CLARIFICATION_FRAME) + 8)
        _, invoke = self.dispatch(DIFF, dict(ASKED, round=2, answers=[ANSWER]), node_id="second")
        self.assertNotIn(roles.NO_MORE_QUESTIONS, invoke.call_args.args[1])
        self.assertIn("If, and only if,", invoke.call_args.args[1])

    def test_cannot_implement_is_not_offered_while_asking_is_allowed(self):
        _, invoke = self.dispatch(DIFF)
        asking = invoke.call_args.args[1]
        self.assertNotIn("refers to code that does not exist here", asking)
        self.assertIn("Do not return cannot_implement. If you cannot implement the task as stated", asking)
        for clarification, config in ((dict(ASKED, allowed=False), None), (ASKED, dict(self.config, profile={"skills": []}))):
            result, invoke = self.dispatch(CANNOT, clarification, config, node_id="closed")
            self.assertIn("refers to code that does not exist here", invoke.call_args.args[1])
            self.assertNotIn("Do not return cannot_implement", invoke.call_args.args[1])
            self.assertEqual((invoke.call_count, result["output"]["errorCode"]), (1, "coder_cannot_implement"))

    def test_cannot_implement_is_nudged_then_converted_to_the_fixed_question(self):
        result, invoke = self.dispatch([CANNOT, reply()])
        self.assertEqual((result["status"], invoke.call_count), ("waiting_approval", 2))
        self.assertIn("asking the owner is available: return needs_input with options", invoke.call_args.args[1])
        self.assertNotIn("questionSource", result["output"])
        for replies in ([CANNOT, CANNOT], ["prose", CANNOT]):
            result, invoke = self.dispatch(replies, node_id="converted")
            output = result["output"]
            self.assertEqual((result["status"], invoke.call_count), ("waiting_approval", 2))
            self.assertEqual((output["kind"], output["questionSource"], output["changed"]), ("clarification", "cannot_implement", False))
            self.assertEqual(output["reason"], "Python kodu yok.\nDepo boş.")
            self.assertEqual(output["clarification"], {
                "question": "Kodlayıcı görevi bu haliyle uygulayamadı: Python kodu yok. Depo boş. Nasıl ilerleyelim?",
                "options": [
                    {"id": "show-code", "label": "Kodun yerini göstereceğim",
                     "description": "Kodun bulunduğu dalı, klasörü veya depoyu yanıt metnine yazın."},
                    {"id": "start-fresh", "label": "Sıfırdan oluştur",
                     "description": "Eksik kodu beklemeden görevi depodaki bilgilere göre baştan uygula."}],
                "allowFreeText": True})
        self.assertEqual(roles.visible("a\ud800b\u200bc\x07d"), "abcd")
        # A junk retry after a cannot_implement reply still reaches the owner with the reason already held.
        result, invoke = self.dispatch([CANNOT, "prose only"], node_id="junk")
        self.assertEqual((result["status"], invoke.call_count, result["output"]["questionSource"]),
                         ("waiting_approval", 2, "cannot_implement"))
        repair = {"round": 1, "coderId": "build", "reviewerId": "r", "expectedSnapshot": repository.snapshot(), "findings": ["x"]}
        for name, extra, expected in (
                ("repair", {"repair": repair}, "coder_cannot_implement"),
                ("staging", {"stagingCorrection": {"cycle": 1, "baseSnapshot": repository.snapshot()}}, None)):
            result, invoke = self.dispatch(CANNOT, ASKED, node_id="build" if name == "repair" else "stage", **extra)
            self.assertEqual((result["status"], invoke.call_count, result["output"].get("errorCode")), ("failed", 1, expected))
            self.assertNotIn("questionSource", result["output"])
        hostile = roles.cannot_implement_question("x\u202e\x07" + "y" * 3000)
        self.assertLessEqual(len(hostile["question"]), 1000)
        self.assertIn("x" + "y" * 899 + ". Nas", hostile["question"] + ". Nas")
        self.assertNotIn("y" * 900, hostile["question"])
        secret = "sk-secret-123456"
        result, _ = self.dispatch(['{"cannot_implement":"needs %s"}' % secret] * 2, node_id="leak",
                                  connections=[{"provider": "codex", "name": "m", "secret": secret}])
        self.assertNotIn(secret, json.dumps(result))

    def test_reserved_answers_add_fixed_guidance_for_the_next_prompt(self):
        for option, line in (("start-fresh", "do not wait for the missing code"), ("show-code", "The owner described where the code is in ownerAnswer.text.")):
            answers = [dict(ANSWER, answer={"optionId": option, "label": "x", "text": "dal python-src"})]
            _, invoke = self.dispatch(DIFF, dict(ASKED, round=2, answers=answers), node_id=option)
            self.assertIn(line, invoke.call_args.args[1])
            self.assertLess(invoke.call_args.args[1].index(roles.CLARIFICATION_FRAME), invoke.call_args.args[1].index(line))
            self.assertNotIn("reply use_branch", invoke.call_args.args[1])  # No branch list is shown here.
        _, invoke = self.dispatch(DIFF, dict(ASKED, round=2, answers=[ANSWER]), node_id="plain")
        self.assertNotIn("The owner chose", invoke.call_args.args[1])
        self.assertNotIn("reply use_branch", invoke.call_args.args[1])


class BrokerForwarding(unittest.TestCase):
    def test_clarification_is_validated_and_forwarded_for_coder_steps_only(self):
        value = dict(ASKED, round=2, answers=[ANSWER])
        self.assertEqual(forwarded_context({"clarification": value}, "coder"), {"clarification": value})
        for node_type in ("reviewer", "council", "staff", "agent", "test", "deliver"):
            self.assertNotIn("clarification", forwarded_context({"clarification": value}, node_type))
        self.assertEqual(forwarded_context({"clarification": None}, "coder"), {})
        owner_text = dict(ANSWER, answer={"text": "emoji \U0001F468\u200d\U0001F469 ok\nsecond line"})
        forwarded_context({"clarification": dict(value, answers=[owner_text])}, "coder")
        for bad in (dict(value, answers=[dict(ANSWER, question="a\u202eb")]), dict(value, answers=[dict(ANSWER, answer={"text": "a\ud800b"})]), dict(value, extra=1), dict(value, allowed="yes"), dict(value, answers=[dict(ANSWER, extra=1)]),
                    dict(value, answers=[dict(ANSWER, answer={})]), dict(value, answers=[dict(ANSWER, question="")]),
                    dict(value, answers=[dict(ANSWER, options=[{"id": "BAD", "label": "x"}])]), [], "x"):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(JobError):
                forwarded_context({"clarification": bad}, "coder")


if __name__ == "__main__":
    unittest.main()
