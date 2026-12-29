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


class ReviewScope(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.run_node([DIFF], {"node": {"id": "build", "type": "coder", "config": {"agent": "codex", "prompt": "Add."}}})

    def run_node(self, replies, payload):
        payload = {"source": self.source, "previous": {}} | payload
        with tempfile.TemporaryDirectory(dir=self.work) as directory, \
                patch.object(roles, "invoke_role", side_effect=[(item, []) for item in replies]) as invoke:
            return job.dispatch(payload, io.BytesIO(), Path(directory)), invoke

    def review(self, review, **extra):
        node = {"id": "review", "type": "reviewer", "config": {"agent": "codex", "prompt": "Review."}}
        reply = review if isinstance(review, str) else json.dumps(review)
        return self.run_node([reply], {"node": node} | extra)

    def test_prompts_scope_findings_and_correction_rounds(self):
        _, invoke = self.review({"verdict": "approve", "summary": "ok", "findings": []})
        first = invoke.call_args.args[1]
        self.assertIn("optional suggestions (list of strings) and optional environmentBlocked (list of strings). Findings block delivery",
                      first)
        self.assertIn("Approve only if findings is empty.", first)
        self.assertIn("Unsupported operation:", first)
        self.assertNotIn("Check that each prior finding is resolved", first)
        repair = {"round": 2, "coderId": "build", "reviewerId": "review", "expectedSnapshot": repository.snapshot(),
                  "findings": ["old finding"]}
        _, invoke = self.review({"verdict": "approve", "summary": "ok", "findings": []}, repair=repair)
        second = invoke.call_args.args[1]
        self.assertIn("This is review correction round 2. A finding may only be (1) a prior finding above", second)
        self.assertIn("(2) a defect or regression the correction introduces, (3) a failing or missing verification "
                      "result that this environment can produce, or (4) a defect against the task or its acceptance criteria", second)
        self.assertIn("as a suggestion.", second)
        self.assertNotIn("Check that each prior finding is resolved", second)

    def test_suggestions_never_block_and_are_normalized(self):
        suggestions = [" ", 3, "keep", "x" * 2500] + [f"s{n}" for n in range(10)]
        with patch.object(repository, "record_review") as record:
            result, _ = self.review({"verdict": "approve", "summary": "ok", "findings": [], "suggestions": suggestions})
        self.assertEqual(result["status"], "succeeded")
        record.assert_called_once()
        output = result["output"]["suggestions"]
        self.assertEqual(len(output), 8)
        self.assertEqual(output[0], "keep")
        self.assertLessEqual(len(output[1]), 2000)
        self.assertEqual(output[2:], [f"s{n}" for n in range(6)])

    def test_malformed_or_empty_suggestions_are_omitted_and_do_not_fail(self):
        for value in ("text", {"a": 1}, None, [], [" ", 4]):
            with self.subTest(value=value):
                result, _ = self.review({"verdict": "approve", "summary": "ok", "findings": [], "suggestions": value})
                self.assertEqual(result["status"], "succeeded")
                self.assertNotIn("suggestions", result["output"])

    def test_findings_still_block_even_with_suggestions(self):
        result, _ = self.review({"verdict": "request_changes", "summary": "no", "findings": ["bug"],
                                 "suggestions": ["nicety"]})
        self.assertEqual((result["status"], result["output"]["findings"], result["output"]["suggestions"]),
                         ("failed", ["bug"], ["nicety"]))


if __name__ == "__main__":
    unittest.main()
