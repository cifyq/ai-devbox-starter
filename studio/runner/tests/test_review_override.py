from pathlib import Path
import sys
import unittest
from unittest.mock import DEFAULT, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from broker import forwarded_context
from common import JobError
from connectors import SKIP_NOTE, deliver
from contracts import validate_review_override
import repository
import test_merge_delivery as merge_tests

REVISION, BASE = "b" * 40, "a" * 40
MESSAGE = "A completed independent review is required for this exact snapshot."


def override(**changes):
    value = {"reviewerId": "reviewer", "snapshot": REVISION, "decision": "skip_findings", "actorId": "user-1",
             "decidedAt": "2026-12-10T10:00:00Z", "skippedFindings": ["Rename the helper."]}
    return value | changes


class Validator(unittest.TestCase):
    def test_accepts_the_server_shape(self):
        self.assertEqual(override(), validate_review_override(override()))
        validate_review_override(override(decidedAt="2026-12-10T10:00:00.123+02:00", skippedFindings=["x"] * 20))

    def test_rejects_malformed_overrides(self):
        bad = [None, [], {}, override(extra=1), override(snapshot="B" * 40), override(snapshot="b" * 39),
               override(snapshot="b" * 64), override(decision="approve"), override(reviewerId="bad id"),
               override(reviewerId=3), override(actorId=""), override(actorId="x" * 201), override(actorId="a\x00b"),
               override(decidedAt="yesterday"), override(decidedAt=5), override(skippedFindings=[]),
               override(skippedFindings=["x"] * 21), override(skippedFindings="x"), override(skippedFindings=[""]),
               override(skippedFindings=["x" * 2001]), override(skippedFindings=["a‮b"]),
               override(skippedFindings=["\ud800"]), override(skippedFindings=[1])]
        missing = override()
        del missing["actorId"]
        for value in bad + [missing]:
            with self.subTest(value=value), self.assertRaises(JobError):
                validate_review_override(value)


class Forwarding(unittest.TestCase):
    def test_only_deliver_steps_receive_a_validated_override(self):
        self.assertEqual({"reviewOverride": override()}, forwarded_context({"reviewOverride": override()}, "deliver"))
        for node_type in ("coder", "reviewer", "test", "council"):
            self.assertNotIn("reviewOverride", forwarded_context({"reviewOverride": override()}, node_type))
        self.assertEqual({}, forwarded_context({"reviewOverride": None}, "deliver"))
        with self.assertRaises(JobError):
            forwarded_context({"reviewOverride": override(decision="approve")}, "deliver")


class ConnectorDelivery(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "runId": "override-run",
            "node": {"id": "delivery", "type": "deliver", "config": {"mode": "diff"}},
            "source": {"kind": "git", "location": "https://github.com/Acme/Demo.git", "ref": "main"},
            "connections": [{"provider": "github", "name": "publisher", "secret": "fixture-publisher-token"}],
        }
        self.enterContext(patch.multiple(repository, diff=DEFAULT, has_review=DEFAULT, has_passing_tests=DEFAULT,
                                        snapshot=DEFAULT, record_review=DEFAULT, credential_environment=DEFAULT,
                                        published_branch=DEFAULT, verify_remote_base=DEFAULT))
        repository.diff.return_value = "fixture patch"
        repository.has_review.return_value = False
        repository.has_passing_tests.return_value = True
        repository.snapshot.side_effect = lambda ref=repository.HEAD: BASE if ref == repository.BASE else REVISION

    def test_exact_snapshot_override_replaces_recorded_review_and_is_reported(self):
        self.payload["reviewOverride"] = override()
        result = deliver(self.payload)
        self.assertEqual("succeeded", result["status"])
        self.assertTrue(result["output"]["summary"].endswith(SKIP_NOTE))
        self.assertEqual({"reviewerId": "reviewer", "decision": "skip_findings", "actorId": "user-1"},
                         result["output"]["reviewOverride"])
        repository.record_review.assert_not_called()

    def test_mismatched_snapshot_or_missing_override_keeps_the_review_requirement(self):
        for extra in ({}, {"reviewOverride": override(snapshot="c" * 40)}):
            with self.subTest(extra=extra), self.assertRaisesRegex(JobError, MESSAGE):
                deliver(self.payload | extra)

    def test_recorded_review_needs_no_override_and_reports_none(self):
        repository.has_review.return_value = True
        output = deliver(self.payload)["output"]
        self.assertNotIn("reviewOverride", output)
        self.assertNotIn(SKIP_NOTE, output["summary"])

    def test_override_does_not_bypass_tests_or_the_approval_gate(self):
        self.payload["reviewOverride"] = override()
        repository.has_passing_tests.return_value = False
        with self.assertRaisesRegex(JobError, "Passing test evidence is required"):
            deliver(self.payload)
        repository.has_passing_tests.return_value = True
        self.payload["node"]["config"] = {"mode": "approved-pr"}
        result = deliver(self.payload)
        self.assertEqual("waiting_approval", result["status"])
        self.assertTrue(result["output"]["summary"].endswith(SKIP_NOTE))

    def test_draft_and_approved_pull_requests_use_the_override(self):
        for mode, extra in (("draft-pr", {}), ("approved-pr", {"approved": True})):
            self.payload["node"]["config"] = {"mode": mode}
            self.payload["reviewOverride"] = override()
            with self.subTest(mode=mode), patch("connectors.json_request") as api:
                api.side_effect = [{"default_branch": "main"}, [], {"number": 17}]
                result = deliver(self.payload | extra)
                self.assertEqual("succeeded", result["status"], result)
                self.assertEqual("skip_findings", result["output"]["reviewOverride"]["decision"])
                self.assertTrue(result["output"]["summary"].endswith(SKIP_NOTE))
            repository.record_review.assert_not_called()


class MergeOverride(merge_tests.ProtectedDelivery):
    def review_current(self):
        repository.record_test("test", repository.snapshot(), "succeeded")  # tests only, no review evidence

    def test_override_delivers_without_review_evidence_and_reports_it(self):
        self.start()
        self.assertFalse(repository.has_review(self.feature))
        self.job_payload["reviewOverride"] = override(snapshot=self.feature)
        result = deliver(self.job_payload)
        self.assertEqual("merged", result["output"]["mergeState"], result)
        self.assertTrue(result["output"]["summary"].endswith(SKIP_NOTE))
        self.assertEqual({"reviewerId": "reviewer", "decision": "skip_findings", "actorId": "user-1"},
                         result["output"]["reviewOverride"])
        self.assertFalse(repository.has_review(self.feature))

    def test_override_does_not_bypass_passing_tests(self):
        self.start()
        self.job_payload["reviewOverride"] = override(snapshot=self.feature)
        with patch.object(repository, "has_passing_tests", return_value=False), \
                self.assertRaisesRegex(JobError, "independent review and passing test evidence"):
            deliver(self.job_payload)

    def test_mismatched_override_still_requires_review(self):
        self.start()
        for extra in ({}, {"reviewOverride": override(snapshot="c" * 40)}):
            with self.subTest(extra=extra), self.assertRaisesRegex(JobError, "independent review"):
                deliver(self.job_payload | extra)


for _name in dir(merge_tests.ProtectedDelivery):
    if _name.startswith("test_") and _name not in MergeOverride.__dict__:
        setattr(MergeOverride, _name, None)

if __name__ == "__main__":
    unittest.main()
