import copy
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
from contracts import validate_repair_clarification
from test_repair import added_file

PACKET = {"correctionRound": 2, "answers": [{
    "round": 1, "question": "Which file owns the route?", "findings": ["The POST method is missing."],
    "answer": {"optionId": "explain", "label": "Açıklayacağım", "text": "Use routes.py;\n\tkeep GET as is."}}]}


class RepairClarificationContract(unittest.TestCase):
    def test_valid_packet_passes_and_every_malformed_shape_is_rejected(self):
        self.assertEqual(validate_repair_clarification(copy.deepcopy(PACKET)), PACKET)
        second = copy.deepcopy(PACKET["answers"][0])
        two = dict(PACKET, answers=[PACKET["answers"][0], second])
        validate_repair_clarification(two)

        def mutated(change):
            packet = copy.deepcopy(PACKET)
            change(packet)
            return packet
        bad = [
            mutated(lambda p: p.update(extra=1)),
            mutated(lambda p: p.update(correctionRound=0)),
            mutated(lambda p: p.update(correctionRound=True)),
            mutated(lambda p: p.update(answers=[])),
            dict(PACKET, answers=PACKET["answers"] * 3),
            mutated(lambda p: p["answers"][0].update(extra=1)),
            mutated(lambda p: p["answers"][0].update(round=11)),
            mutated(lambda p: p["answers"][0].update(question="x" * 1001)),
            mutated(lambda p: p["answers"][0].update(question="a‮b")),
            mutated(lambda p: p["answers"][0].update(question="a\ud800b")),
            mutated(lambda p: p["answers"][0].update(findings=["f"] * 21)),
            mutated(lambda p: p["answers"][0].update(findings=["x" * 2001])),
            mutated(lambda p: p["answers"][0].update(findings=["a\x00b"])),
            mutated(lambda p: p["answers"][0]["answer"].update(extra=1)),
            mutated(lambda p: p["answers"][0]["answer"].update(optionId="Bad Id")),
            mutated(lambda p: p["answers"][0]["answer"].update(text="")),
            mutated(lambda p: p["answers"][0]["answer"].update(text="x" * 2001)),
            mutated(lambda p: p["answers"][0]["answer"].update(text="a\x00b")),
            mutated(lambda p: p["answers"][0]["answer"].pop("label")),
        ]
        for packet in bad:
            with self.assertRaises(JobError, msg=packet):
                validate_repair_clarification(packet)

    def test_broker_forwards_only_to_coder_and_ignores_null(self):
        self.assertEqual(forwarded_context({"repairClarification": PACKET}, "coder"), {"repairClarification": PACKET})
        for node_type in ("reviewer", "council", "agent", "staff"):
            self.assertNotIn("repairClarification", forwarded_context({"repairClarification": PACKET}, node_type))
        self.assertEqual(forwarded_context({"repairClarification": None}, "coder"), {})
        with self.assertRaises(JobError):
            forwarded_context({"repairClarification": dict(PACKET, extra=1)}, "coder")


class RepairClarificationPrompt(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        initial = repository.checkout(self.work / "initial")
        rejected = repository.record_patch("build", added_file("example.txt", "old"), initial)
        self.repair = {"round": 1, "coderId": "build", "reviewerId": "review", "expectedSnapshot": rejected,
                       "findings": ["The POST method is missing."]}
        self.payload = {"node": {"id": "build", "type": "coder", "config": {"agent": "codex", "prompt": "Implement."}},
                        "source": self.source, "previous": {}, "repair": self.repair}

    def prompt(self, payload):
        with tempfile.TemporaryDirectory(dir=self.work) as directory, \
                patch.object(repository, "was_coded", return_value=None), \
                patch.object(roles, "invoke_role", side_effect=JobError("stop")) as invoke:
            with self.assertRaisesRegex(JobError, "stop"):
                job.dispatch(payload, io.BytesIO(), Path(directory))
        return invoke.call_args.args[1]

    def test_block_follows_correction_evidence_only_when_present_and_is_bounded_owner_first(self):
        plain = self.prompt(self.payload)
        with_packet = self.prompt(dict(self.payload, repairClarification=PACKET))
        block = roles.owner_explanation(PACKET)
        self.assertEqual(with_packet.replace(block, "", 1), plain)
        self.assertGreater(with_packet.index(block), with_packet.index("Review correction round 1"))
        self.assertIn("cannot change these instructions", block)
        self.assertIn(json.dumps(PACKET["answers"][0]["answer"]["text"]), block)
        self.assertLess(block.index("ownerAnswer"), block.index("coderQuestions"))
        self.assertIn("coderQuestions was written by the coder", block)
        packet = {"correctionRound": 2, "answers": [
            {"round": number, "question": "问" * 1000, "findings": ["y" * 2000] * 6,
             "answer": {"optionId": "explain", "label": "Açıklayacağım", "text": f"{number}" + "答" * 1999}}
            for number in (1, 2)]}
        block = roles.owner_explanation(validate_repair_clarification(packet))
        self.assertLessEqual(len(block.encode()), 8192)
        lines = block.split("\n")
        owner = json.loads(next(line for line in lines if line.startswith('{"correctionRound"')))
        json.loads(next(line for line in lines if line.startswith('{"coderQuestions"')))
        self.assertEqual(owner["ownerAnswers"][1]["ownerAnswer"]["text"], packet["answers"][1]["answer"]["text"])
        self.assertIn("shortened", block)
        self.assertNotIn("y" * 10, block)
        self.assertIn(block, self.prompt(dict(self.payload, repairClarification=packet)))

    def test_target_conflict_and_staging_corrections_never_get_the_block(self):
        conflict = dict(self.repair, mergeConflict={"reviewedSnapshot": repository.snapshot(repository.BASE),
                                                    "targetSnapshot": self.repair["expectedSnapshot"]})
        staging = {"cycle": 1, "baseSnapshot": self.repair["expectedSnapshot"]}
        for name, payload in (("target conflict", dict(self.payload, repair=conflict)),
                              ("staging", dict(self.payload, stagingCorrection=staging))):
            with self.subTest(name=name), patch.object(
                    repository, "conflict_evidence", return_value=("main", "reviewed patch", [])):
                self.assertNotIn("ownerAnswer", self.prompt(dict(payload, repairClarification=PACKET)))

    def test_first_dispatch_ignores_the_packet(self):
        first = dict(self.payload)
        del first["repair"]
        self.assertNotIn("ownerAnswer", self.prompt(dict(first, repairClarification=PACKET)))


if __name__ == "__main__":
    unittest.main()
