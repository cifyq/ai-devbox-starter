import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import PROJECT_CONTEXT_STEPS, Broker, forwarded_context
from common import JOB_NODES, JobError
import connectors
import project_context

CONTEXT = {"version": 1, "record": {
    "stack": {"language": "dotnet", "framework": "", "version": "", "locked": True},
    "buildCommand": "dotnet build", "testCommand": "", "conventions": "Use tabs.", "source": "manual",
    "updatedAt": "2026-12-24T00:00:00Z"}, "memory": {"mode": "none", "entries": []}}


class BrokerProjectContext(unittest.TestCase):
    def setUp(self):
        with (patch.dict(os.environ, {"STUDIO_RUNNER_TOKEN": "F" * 32, "STUDIO_JOB_IMAGE": "fixture"}, clear=True),
              patch("broker.docker", return_value=subprocess.CompletedProcess([], 0, b"sha256:" + b"0" * 64, b""))):
            self.broker = Broker()
        self.job = self.enterContext(patch.object(self.broker, "job", return_value={"status": "succeeded", "output": {}}))

    def execute(self, node_type, **extra):
        config = {"agent": "codex"} if node_type != "http" else {"url": "https://example.invalid"}
        if node_type == "agent":
            config = {"connection": "c", "model": "m", "prompt": "Say hi."}
        request = {"projectId": "p", "runId": "r", "node": {"id": "n", "type": node_type, "config": config},
                   "input": {"x": 1}, "previous": {},
                   "connections": [{"provider": "openai", "name": "c", "secret": "s"}]} | extra
        self.broker.execute(request)
        return self.job.call_args.args[0]

    def test_valid_context_is_forwarded_unchanged_for_the_agent_step_without_dropping_other_fields(self):
        payload = self.execute("agent", projectContext=CONTEXT)
        self.assertEqual(payload["projectContext"], CONTEXT)
        self.assertEqual(payload["input"], {"x": 1})
        self.assertEqual(payload["node"]["config"]["model"], "m")

    def test_exactly_the_five_step_types_forward_it(self):
        self.assertEqual(PROJECT_CONTEXT_STEPS, {"council", "coder", "reviewer", "staff", "agent"})
        for node_type in sorted(JOB_NODES):
            with self.subTest(node_type=node_type):
                forwarded = forwarded_context({"projectContext": CONTEXT}, node_type)
                self.assertEqual("projectContext" in forwarded, node_type in PROJECT_CONTEXT_STEPS)
                if forwarded:
                    self.assertIs(forwarded["projectContext"], CONTEXT)
        self.assertNotIn("projectContext", self.execute("http", projectContext=CONTEXT))

    def test_absent_or_null_context_adds_nothing_and_malformed_or_oversized_is_rejected(self):
        self.assertNotIn("projectContext", self.execute("agent"))
        self.assertNotIn("projectContext", self.execute("agent", projectContext=None))
        big = json.loads(json.dumps(CONTEXT))
        big["record"]["conventions"] = "x" * 17_000
        for bad in (big, {"version": 2}, [], "text", {"version": 1, "record": []}):
            with self.subTest(bad=str(bad)[:30]), self.assertRaises(JobError):
                self.execute("agent", projectContext=bad)


class AgentChatContext(unittest.TestCase):
    def prompt_for(self, **extra):
        payload = {"node": {"id": "a", "type": "agent", "config": {"model": "m", "prompt": "Say hi."}},
                   "connections": [{"provider": "openai", "name": "c", "secret": "s", "endpoint": None}],
                   "httpOrigins": [], "input": {"x": 1}, "previous": {}} | extra
        reply = {"choices": [{"message": {"content": "hi"}}]}
        with patch.object(connectors, "json_request", return_value=reply) as request, \
                patch.object(project_context.repository, "bare", side_effect=AssertionError("no repository access")):
            connectors.api_chat(payload)
        return request.call_args.args[3]["messages"][0]["content"]

    def test_agent_prompt_gets_the_bounded_block_without_repository_files(self):
        context = json.loads(json.dumps(CONTEXT))
        context["record"]["conventions"] = "Use tabs. " * 600
        prompt = self.prompt_for(projectContext=context)
        self.assertIn('"language": "dotnet"', prompt)
        self.assertIn("Use tabs.", prompt)
        self.assertNotIn(project_context.CONVENTIONS_LABEL, prompt)
        block = prompt[prompt.index("# Project context"):]
        self.assertLess(len(block.encode()), 4_096 + 1_024 + 1_024)
        self.assertTrue(prompt.startswith("Say hi."))

    def test_agent_prompt_is_unchanged_without_a_context(self):
        self.assertEqual(self.prompt_for(), 'Say hi.\n\nWorkflow input:\n{"x": 1}')


if __name__ == "__main__":
    unittest.main()
