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
import verification
from test_agent_import import CONFIG, SECRET, new_file, report
from test_review_scope import DIFF

ENVIRONMENT = {"packageRegistries": ["nuget"], "serviceKinds": ["postgres", "redis", "rabbitmq"]}


class EnvironmentReview(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.base = repository.snapshot()
        self.count = 0

    def run_node(self, replies, node, **extra):
        self.count += 1
        payload = {"source": self.source, "previous": {}, "node": node} | extra
        with tempfile.TemporaryDirectory(dir=self.work) as directory, \
                patch.object(roles, "invoke_role", side_effect=[(item, []) for item in replies]) as invoke:
            return job.dispatch(payload, io.BytesIO(), Path(directory)), invoke

    def coded(self):
        self.run_node([DIFF], {"id": "build", "type": "coder", "config": {"agent": "codex", "prompt": "Add."}})

    def review(self, review, **extra):
        self.coded()
        node = {"id": "review", "type": "reviewer", "config": {"agent": "codex", "prompt": "Review."}}
        return self.run_node([review if isinstance(review, str) else json.dumps(review)], node, **extra)

    def test_reviewer_and_coder_prompts_state_what_the_environment_provides(self):
        _, invoke = self.review({"verdict": "approve", "summary": "ok", "findings": []}, environment=ENVIRONMENT)
        prompt = invoke.call_args.args[1]
        self.assertIn("Verification environment:", prompt)
        self.assertIn("packages are restored from nuget.org", prompt)
        self.assertIn("service containers of these kinds: postgres, redis, rabbitmq", prompt)
        self.assertIn("Evidence that requires a capability the verification environment lacks is not a finding", prompt)
        _, invoke = self.run_node([DIFF], {"id": "again", "type": "coder", "config": {"agent": "codex", "prompt": "Add."}},
                                  environment=ENVIRONMENT, verificationMode="project")
        prompt = invoke.call_args.args[1]
        self.assertIn("service containers of these kinds", prompt)
        self.assertIn('"services" array', prompt)
        self.assertIn("Do not use Testcontainers or Docker", prompt)
        self.assertIn("Accepted versions: postgres: 13 to 18", prompt)
        self.assertIn("start only in a test step with the project recipe", prompt)

    def test_without_an_environment_the_text_is_offline_only_and_services_are_absent(self):
        for extra in ({}, {"environment": {"packageRegistries": [], "serviceKinds": []}}):
            with self.subTest(extra=extra):
                text = roles.environment_capabilities(extra) + roles.verification_prompt(*roles.environment_of(extra))
                self.assertIn("offline", text)
                for absent in ("nuget.org", "service containers", "Services:", '"services" array', "Available kinds"):
                    self.assertNotIn(absent, text)
        self.assertEqual(roles.environment_of({"packageRegistries": ["nuget"]}), (("nuget",), ()))

    def test_agent_prompt_has_the_environment_service_rules_and_the_notice(self):
        context = self.work / "context"
        context.mkdir()
        task = {"node": {"id": "build", "type": "coder", "config": CONFIG}, "previous": {}, "environment": ENVIRONMENT,
                "serviceNotice": "Declared services were not started: pull failed"}
        prompt = roles.agent_prompt(task, self.base, context)
        for text in ("Verification environment:", "reachable by name", "Declared services were not started: pull failed"):
            self.assertIn(text, prompt)
        plain = roles.agent_prompt({k: v for k, v in task.items() if k not in ("environment", "serviceNotice")},
                                   self.base, context)
        self.assertNotIn("reachable by name", plain)

    def test_environment_blocked_is_bounded_stored_and_never_blocks(self):
        blocked = [" ", 3, "Needs a real broker: no RabbitMQ", "x" * 2500] + [f"b{n}" for n in range(10)]
        with patch.object(repository, "record_review") as record:
            result, _ = self.review({"verdict": "request_changes", "summary": "s", "findings": [],
                                     "environmentBlocked": blocked})
        output = result["output"]
        self.assertEqual((result["status"], output["verdict"], output["findings"]), ("succeeded", "approve", []))
        record.assert_called_once()
        stored = json.loads(next(item for item in output["artifacts"] if item["name"] == "review.json")["content"])
        self.assertEqual("approve", stored["verdict"])
        self.assertEqual(len(output["environmentBlocked"]), 8)
        self.assertEqual(output["environmentBlocked"][0], "Needs a real broker: no RabbitMQ")
        self.assertLessEqual(len(output["environmentBlocked"][1]), 2000)

    def test_findings_stay_blocking_next_to_environment_blocked_items(self):
        result, _ = self.review({"verdict": "approve", "summary": "s", "findings": ["Set mandatory on BasicPublish."],
                                 "environmentBlocked": ["No real RabbitMQ"]})
        output = result["output"]
        self.assertEqual((result["status"], output["verdict"]), ("failed", "approve"))
        self.assertEqual(output["findings"], ["Set mandatory on BasicPublish."])
        self.assertEqual(output["environmentBlocked"], ["No real RabbitMQ"])

    def test_the_coder_manifest_check_rejects_services_the_enabled_kinds_do_not_include(self):
        manifest = self.work / verification.MANIFEST
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"version": 1, "services": [{"name": "db", "kind": "postgres"}], "checks": [
            {"id": "a", "criterion": "c", "kind": "shell", "path": "a.sh"}]}))
        (self.work / "a.sh").write_text("true\n")
        roles.preflight_validate(self.work)
        roles.preflight_validate(self.work, ("postgres",))
        for kinds in ((), ("redis",)):
            with self.subTest(kinds=kinds), self.assertRaises(verification.InvalidVerification):
                roles.preflight_validate(self.work, kinds)

    def test_malformed_environment_blocked_is_omitted(self):
        for value in ("text", None, [], [" ", 4]):
            with self.subTest(value=value):
                result, _ = self.review({"verdict": "approve", "summary": "s", "findings": [], "environmentBlocked": value})
                self.assertEqual(result["status"], "succeeded")
                self.assertNotIn("environmentBlocked", result["output"])

    def test_relevant_results_carry_services_and_not_implemented(self):
        services = {"status": "ready", "items": [{"name": "db", "kind": "postgres", "serverVersion": "PostgreSQL 17.2",
                                                   "status": "healthy", "imageId": "sha256:abc", "image": "x"}]}
        text = roles.relevant_results({"previous": {"test": {"status": "failed", "output": {
            "summary": "s", "services": services, "notImplemented": "Environment: no cloud"}}}})
        self.assertIn('"serverVersion": "PostgreSQL 17.2"', text)
        self.assertNotIn("sha256:abc", text)
        self.assertIn("Environment: no cloud", text)

    def test_correction_prompts_ask_for_partial_repair(self):
        repair = {"round": 2, "coderId": "again", "reviewerId": "review", "expectedSnapshot": self.base,
                  "findings": ["a", "b"]}
        _, invoke = self.run_node(["not a diff", "not a diff"],
                                  {"id": "again", "type": "coder", "config": {"agent": "codex", "prompt": "Add."}},
                                  repair=repair)
        prompt = invoke.call_args_list[0].args[1]
        self.assertIn("Fix every finding that can be fixed on this snapshot", prompt)
        self.assertIn("only when none of the findings can be fixed; unresolved ones will be re-reviewed", prompt)
        context = self.work / "context"
        context.mkdir()
        (context / "findings.json").write_text("[]")
        agent = roles.agent_prompt({"node": {"id": "again", "type": "coder", "config": CONFIG}, "previous": {},
                                    "repair": repair}, self.base, context)
        self.assertIn("fix every finding you can", agent)
        self.assertIn("starting with `Environment:`", agent)
        self.assertIn("Change nothing only if no finding can be fixed", agent)

    def test_a_correction_with_a_diff_and_not_implemented_succeeds(self):
        self.count += 1
        result = {"version": 1, "base": repository.snapshot(), "patch": new_file("fix.txt"),
                  "report": report(notImplemented="Environment: needs a real RabbitMQ"),
                  "exit": {"code": 0, "timedOut": False}, "usage": {"durationMs": 1}, "transcriptTail": ""}
        repair = {"round": 2, "coderId": "again", "reviewerId": "review", "expectedSnapshot": repository.snapshot(),
                  "findings": ["a", "b"]}
        payload = {"node": {"id": "again", "type": "coder", "config": CONFIG}, "source": self.source, "previous": {},
                   "agentResult": result, "repair": repair,
                   "connections": [{"id": "c", "provider": "codex", "secret": SECRET, "endpoint": None,
                                    "authMode": "api-key", "scope": "project", "name": "codex"}]}
        with tempfile.TemporaryDirectory(dir=self.work) as directory:
            outcome = job.dispatch(payload, io.BytesIO(), Path(directory))
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["output"]["notImplemented"], "Environment: needs a real RabbitMQ")


if __name__ == "__main__":
    unittest.main()
