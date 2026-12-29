import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker
import roles
import verification


class VerificationContract(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = self.directory / verification.MANIFEST
        self.manifest.parent.mkdir()
        self.target = self.directory / "-suite name.sh"
        self.target.write_text("exit 0\n")
        self.check = {"id": "receipt", "criterion": "Receipt includes all items",
                      "kind": "shell", "path": self.target.name}

    def write_manifest(self, *checks):
        self.manifest.write_text(json.dumps({"version": 1, "checks": list(checks)}))

    def test_literal_path_with_leading_dash_and_spaces(self):
        self.write_manifest(self.check)
        self.assertEqual(verification.definitions(self.directory), [self.check])
        self.assertEqual(verification.arguments(self.check, self.target, None),
                         ["/bin/bash", "--noprofile", "--norc", "--", str(self.target)])

    def test_rejects_only_supported_project_files_and_unique_ids(self):
        outside = self.directory / "linked.sh"
        outside.symlink_to(self.target)
        for check in (self.check | {"path": "../outside.sh"}, self.check | {"path": outside.name},
                      self.check | {"path": "*.sh"}, self.check | {"kind": "bash -c"}):
            self.write_manifest(check)
            with self.subTest(check=check), self.assertRaises(verification.InvalidVerification):
                verification.definitions(self.directory)
        self.write_manifest(self.check, self.check)
        with self.assertRaisesRegex(verification.InvalidVerification, "repeats"):
            verification.definitions(self.directory)
        self.manifest.write_text('{"version":1,"version":1,"checks":[]}')
        with self.assertRaisesRegex(verification.InvalidVerification, "valid UTF-8 JSON"):
            verification.definitions(self.directory)

    def test_test_framework_requires_executed_tests(self):
        results = self.directory / "results"
        results.mkdir()
        self.assertFalse(verification.has_passing_report(results))
        report = results / "suite.trx"
        template = '<TestRun xmlns="urn:trx"><ResultSummary><Counters passed="{}"/></ResultSummary></TestRun>'
        report.write_text(template.format(0))
        self.assertFalse(verification.has_passing_report(results))
        report.write_text(template.format(1))
        self.assertTrue(verification.has_passing_report(results))
        self.assertFalse(verification.has_passing_node_test(f"ok 1 - {self.target}\n# pass 1", self.target))
        self.assertFalse(verification.has_passing_node_test("ok 1 - /temp/\\#script.mjs\n# pass 1", "/temp/#script.mjs"))
        self.assertFalse(verification.has_passing_node_test("ok 1 - no assertions # SKIP\n# pass 0", self.target))
        self.assertTrue(verification.has_passing_node_test("ok 1 - exercises checkout\n# pass 1", self.target))

    def test_large_trx_requires_passing_counters_in_a_complete_result_summary(self):
        report = self.directory / "suite.trx"
        run = '<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
        logs = ("<Results><UnitTestResult><Output><StdOut>" + "Test output.\n" * 120_000
                + "</StdOut></Output></UnitTestResult></Results>")
        summary = '<ResultSummary><Counters passed="{}"/></ResultSummary>'
        for content, accepted in (
            (run + logs + summary.format(1) + "</TestRun>", True),
            (run + logs + summary.format(0) + "</TestRun>", False),
            (run + logs + summary.format(1), False),
            (run + "<Output>" + summary.format(1) + "</Output></TestRun>", False),
            ("<Unexpected>" + summary.format(1) + "</Unexpected>", False),
            ("<!DOCTYPE TestRun>" + run + summary.format(1) + "</TestRun>", False),
        ):
            with self.subTest(characters=len(content), accepted=accepted):
                report.write_text(content)
                self.assertIs(verification.has_passing_report(self.directory), accepted)


class VerificationDispatch(unittest.TestCase):
    def test_legacy_baseline_keeps_network_but_project_verification_runs_offline(self):
        def result(summary, revision, status="succeeded", **output):
            return {"status": status, "output": {"summary": summary, "snapshot": revision, "artifacts": [], **output}}

        revision = "a" * 40
        legacy = result("WeatherForecast GET passed", revision, checks=[{"status": 200}])
        extra = result("Project check failed", revision, status="failed", verification=[{"exitCode": 7}])
        recorded = result("Recorded", revision)
        with tempfile.TemporaryDirectory() as imports, patch.dict(
            "os.environ", STUDIO_RUNNER_TOKEN="fixture-" + "x" * 40, STUDIO_JOB_IMAGE="fixture-job", STUDIO_PACKAGE_REGISTRIES="",
            STUDIO_LOCAL_SOURCE_ROOT=imports,
        ), patch("broker.docker", return_value=SimpleNamespace(stdout=b"sha256:" + b"f" * 64)), patch.object(
            Broker, "ensure_source", return_value=None,
        ):
            broker = Broker()
            query = {"projectId": "project", "runId": "run", "source": {"kind": "empty", "location": ""},
                     "node": {"id": "test", "type": "test", "config": {"recipe": "weatherforecast"}}}
            with patch.object(broker, "job", side_effect=[legacy, extra, recorded]) as dispatch:
                combined = broker.execute(query)
                self.assertEqual(combined["status"], "failed")
                self.assertEqual(combined["output"]["checks"], legacy["output"]["checks"])
                self.assertEqual(combined["output"]["verification"], extra["output"]["verification"])
                baseline, supplemental, proof = dispatch.call_args_list
                self.assertEqual([call.kwargs["network"] for call in (baseline, supplemental, proof)],
                                 ["bridge", "none", "none"])
                self.assertEqual(supplemental.args[0]["operation"], "supplement_weatherforecast")
                self.assertEqual(proof.args[0]["status"], "failed")
            timeout = result("The test command exceeded its execution time limit.", revision, status="failed",
                             errorCode="verification_unavailable")
            with patch.object(broker, "job", side_effect=[legacy, timeout, recorded]):
                combined = broker.execute(query)
                self.assertEqual(combined["status"], "failed")
                self.assertEqual(combined["output"]["errorCode"], "verification_unavailable")
                self.assertNotIn("exitCode", combined["output"])
                self.assertEqual(combined["output"]["checks"], legacy["output"]["checks"])
            query["node"]["config"]["recipe"] = "project"
            with patch.object(broker, "job", side_effect=[extra, recorded]) as dispatch:
                broker.execute(query)
                self.assertEqual(dispatch.call_args_list[0].kwargs["network"], "none")


class ReviewVerificationEvidence(unittest.TestCase):
    def test_all_check_results_and_late_http_observation_reach_the_reviewer(self):
        checks = [
            {"id": f"criterion-{index}", "criterion": f"Expected result {index}", "kind": "python",
             "path": "verify.py", "exitCode": 0, "passed": True, "detail": "Startup messages\n" * 47}
            for index in range(1, 9)
        ]
        checks[-1]["detail"] += "\nObserved GET /__verification_missing HTTP 404."
        revision = "a" * 40
        payload = {
            "node": {"id": "review", "config": {"agent": "codex", "prompt": "Review the code.", "taskBrief": "Original acceptance scope"}},
            "input": {"description": "Request input"},
            "previous": {
                "council": {"status": "succeeded", "output": {"decision": "Verify an undefined path gives 404."}},
                "test": {"status": "succeeded", "output": {"snapshot": revision, "verification": checks}},
                "stale": {"status": "succeeded", "output": {"snapshot": "b" * 40,
                          "verification": [{"id": "older-snapshot", "detail": "Stale check"}]}},
            },
        }
        response = '{"verdict":"approve","summary":"The results are accepted.","findings":[]}'
        with patch.multiple(roles.repository, snapshot=lambda ref=None: "b" * 40 if ref else revision,
                            repository_context=lambda *_: "Relevant source", diff=lambda *_: "Patch",
                            record_review=lambda *_: None), patch.object(roles, "invoke_role", return_value=(response, [])) as invoke:
            result = roles.reviewer(payload)
        prompt = invoke.call_args.args[1]
        self.assertEqual(result["status"], "succeeded")
        self.assertIn("Original acceptance scope", prompt)
        self.assertIn("Request input", prompt)
        self.assertIn("Verify an undefined path gives 404.", prompt)
        self.assertIn("Observed GET /__verification_missing HTTP 404", prompt)
        for check in checks:
            self.assertIn(f'"id": "{check["id"]}"', prompt)
        self.assertNotIn("older-snapshot", prompt)
