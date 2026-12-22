from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker, docker, select_grants
from common import JobError, MissingConnection, json_line, outcome
from connectors import http_node
from mcp import TOOL_RESULT_LIMIT, bound_tool_result
from provider_fixture import Handler
from roles import invoke_role, mcp_discover, profile_test


def profile_payload(origin):
    codex = {"id": "codex-id", "name": "profile-model", "provider": "codex",
             "endpoint": origin + "/v1", "secret": "fixture-codex-token"}
    docs = {"id": "http-id", "name": "profile-mcp-0", "provider": "http",
            "endpoint": origin, "secret": "fixture-http-token"}
    profile = {"name": "Weather reviewer", "instructions": "Use the response contract.",
               "skills": [{"name": "weather-notes", "content": "Check the status code with fixture-profile-skill."}],
               "mcpServers": [{"name": "Fixture docs", "url": origin + "/mcp", "tools": ["lookup"],
                               "connection": "profile-mcp-0"}]}
    return {"connections": [codex, docs], "httpOrigins": [origin], "mcpOrigins": [origin], "node": {"config": {
        "agent": "codex", "model": "gpt-5.4", "connection": "profile-model", "profile": profile,
    }}}


class ProfileCases(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.history = []
        self.server.profile_history = []
        self.server_thread = threading.Thread(target=self.server.serve_forever)
        self.server_thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.payload = profile_payload(self.origin)

    def tearDown(self):
        self.server.shutdown()
        self.server_thread.join()
        self.server.server_close()

    def methods(self):
        return [item["method"] for item in self.server.profile_history]

    def test_discovery_negotiates_stream_and_lists_all_pages_without_calling_tools(self):
        payload = {**self.payload, "node": {"config": {"url": self.origin + "/mcp", "connection": "profile-mcp-0"}}}
        self.assertEqual(mcp_discover(payload)["output"]["tools"], ["lookup", "private_tool"])
        self.assertEqual(self.methods(), ["initialize", "notifications/initialized", "tools/list", "tools/list", "DELETE"])
        self.assertEqual(self.server.profile_history[3]["params"], {"cursor": "fixture-next-page"})

    def test_named_grants_and_probe_send_no_skill_content_or_tool_calls(self):
        config = self.payload["node"]["config"]
        grants = self.payload["connections"]
        self.assertEqual(select_grants("profile-test", config, grants + [{**grants[1], "name": "extra-http"}]), grants)
        with self.assertRaises(MissingConnection):
            select_grants("profile-test", config, grants[:1])
        with patch("roles.invoke", return_value="STUDIO_PROFILE_OK") as model:
            self.assertEqual(profile_test(self.payload)["output"]["tools"], {"Fixture docs": ["lookup"]})
        self.assertNotIn("fixture-profile-skill", model.call_args.args[2])
        self.assertNotIn("tools/call", self.methods())

    def test_role_sends_skill_and_only_selected_tool_to_model_and_scrubs_result(self):
        request = {"server": "Fixture docs", "name": "lookup", "arguments": {"query": "weather"}}
        response = '{"verdict":"approve","summary":"Fixture evidence validated.","findings":[]}'
        with patch("roles.invoke", side_effect=[json.dumps({"mcp_tool": request}), response]) as model:
            reply, calls = invoke_role(self.payload, "Review this change.")
        prompt, next_prompt = (call.args[2] for call in model.call_args_list)
        self.assertIn("fixture-profile-skill", prompt)
        self.assertIn("lookup", prompt)
        self.assertNotIn("private_tool", prompt)
        self.assertIn("fixture returned a useful fact", next_prompt)
        self.assertNotIn("fixture-http-token", next_prompt)
        self.assertNotIn("http://fixture.invalid", next_prompt)
        self.assertEqual(reply, response)
        self.assertEqual(calls, [{"server": "Fixture docs", "name": "lookup", "isError": False}])
        self.assertEqual([event["params"] for event in self.server.profile_history if event["method"] == "tools/call"], [
            {"name": "lookup", "arguments": {"query": "weather"}},
        ])

    def test_unapproved_tool_and_model_credentials_cannot_reach_the_server(self):
        for name, args, reason in (
            ("private_tool", {}, "has not approved"),
            ("lookup", {"token": "fixture-codex-token"}, "credential material"),
        ):
            with self.subTest(name=name):
                request = {"mcp_tool": {"server": "Fixture docs", "name": name, "arguments": args}}
                with patch("roles.invoke", return_value=json.dumps(request)), self.assertRaisesRegex(JobError, reason):
                    invoke_role(self.payload, "Review this change.")
        self.assertNotIn("tools/call", self.methods())

    def test_auth_failure_after_call_stops_without_retrying_tool_effects(self):
        request = {"mcp_tool": {"server": "Fixture docs", "name": "lookup", "arguments": {}}}
        with patch("roles.invoke", side_effect=[json.dumps(request), MissingConnection("model key expired")]):
            with self.assertRaisesRegex(JobError, "after an MCP call") as error:
                invoke_role(self.payload, "Review this change.")
        self.assertNotIsInstance(error.exception, MissingConnection)
        self.assertEqual(self.methods().count("tools/call"), 1)

    def test_next_model_turn_keeps_each_request_with_its_result(self):
        calls = [{"server": "Fixture docs", "name": "lookup", "arguments": {"id": value}}
                 for value in ("item-A", "item-B")]
        replies = [json.dumps({"mcp_tool": request}) for request in calls] + ['{"verdict":"approve"}']
        with patch("roles.invoke", side_effect=replies) as model:
            _, trace = invoke_role(self.payload, "Review this change.")
        prefix = "\n\n# Results of your MCP calls in this role turn\n"
        history = json.loads(model.call_args.args[2].split(prefix, 1)[1])
        self.assertEqual([turn["request"] for turn in history], calls)
        for value, turn in zip(("item-A", "item-B"), history):
            self.assertIn("fixture returned a useful fact " + value, turn["result"]["text"][0])
        self.assertEqual(trace, [{"server": "Fixture docs", "name": "lookup", "isError": False}] * 2)

    def test_broker_tags_profile_auth_failure_without_tagging_source_auth_failure(self):
        config = self.payload["node"]["config"]
        request = {"projectId": "project", "runId": "run", "node": {"type": "reviewer", "id": "reviewer",
            "config": {**config, "sourceConnection": "private-source"}},
            "source": {"kind": "git", "location": "https://github.com/team/private.git"},
            "connections": self.payload["connections"]}
        env = {"STUDIO_JOB_IMAGE": "fixture", "STUDIO_RUNNER_TOKEN": "fixture-" + "r" * 40}
        with patch.dict(os.environ, env), patch("broker.docker", return_value=Mock(stdout=b"sha256:" + b"a" * 64)):
            with patch.object(Broker, "reconcile"):
                broker = Broker()
        source_failure = outcome("waiting_connection", "Please update the private Git connection.")
        profile_failure = outcome("waiting_connection", "The selected model rejected its credential.")
        with patch.object(broker, "ensure_source", side_effect=[source_failure, None]), patch.object(broker, "job", return_value=profile_failure):
            self.assertNotIn("connectionScope", broker.execute(request)["output"])
            self.assertEqual(broker.execute(request)["output"]["connectionScope"], "profile")

    def test_tool_call_budget_and_size_limits_stop_extra_requests(self):
        request = {"mcp_tool": {"server": "Fixture docs", "name": "lookup", "arguments": {"data": "x" * 12_289}}}
        with patch("roles.invoke", return_value=json.dumps(request)), self.assertRaisesRegex(JobError, "bounded JSON object"):
            invoke_role(self.payload, "Review this change.")
        self.assertNotIn("tools/call", self.methods())
        request["mcp_tool"]["arguments"] = {}
        with patch("roles.invoke", return_value=json.dumps(request)) as model, self.assertRaisesRegex(JobError, "all three MCP calls"):
            invoke_role(self.payload, "Review this change.")
        self.assertEqual(model.call_count, 4)
        self.assertEqual(self.methods().count("tools/call"), 3)

    def test_missing_or_origin_mismatched_tools_fail_before_the_model(self):
        config = self.payload["node"]["config"]
        server = config["profile"]["mcpServers"][0]
        with patch("roles.invoke") as model:
            server["tools"] = ["removed-tool"]
            with self.assertRaisesRegex(JobError, "no longer available"):
                profile_test(self.payload)
            model.assert_not_called()
            self.payload["connections"][1]["endpoint"] = "https://example.test/"
            self.payload["httpOrigins"].append("https://example.test")
            self.payload["mcpOrigins"].append("https://example.test")
            with self.assertRaisesRegex(JobError, "bound to a different origin"):
                profile_test(self.payload)
            model.assert_not_called()
        self.assertNotIn("tools/call", self.methods())

    def test_discovery_refuses_redirects_and_origin_without_permission(self):
        config = {"url": self.origin + "/mcp-redirect", "connection": "profile-mcp-0"}
        payload = {**self.payload, "node": {"config": config}}
        with self.assertRaisesRegex(JobError, "HTTP 302"):
            mcp_discover(payload)
        with self.assertRaisesRegex(JobError, "administrator-approved"):
            mcp_discover({**payload, "mcpOrigins": []})
        self.assertEqual([entry["path"] for entry in self.server.profile_history], ["/mcp-redirect"])

    def test_discovery_limits_the_response_before_parsing(self):
        config = {"url": self.origin + "/mcp-oversize", "connection": "profile-mcp-0"}
        with self.assertRaisesRegex(JobError, "exceeds the size limit"):
            mcp_discover({**self.payload, "node": {"config": config}})

    def test_large_tool_data_becomes_a_bounded_text_preview(self):
        for result in (
            {"text": ["sourced excerpt" + "ş\n" * 20_000], "structuredContent": None},
            {"text": [], "structuredContent": {"document": "sourced excerpt" + "ş\n" * 20_000}},
        ):
            with self.subTest(kind="text" if result["text"] else "structured"):
                evidence = bound_tool_result({"server": "Fixture docs", "name": "lookup", "isError": False, **result})
                self.assertTrue(evidence["truncated"])
                self.assertIn("sourced excerpt", evidence["text"][0])
                self.assertLessEqual(len(json_line(evidence)), TOOL_RESULT_LIMIT)

    def test_mcp_origins_and_credentials_are_separate_from_generic_http(self):
        config = {"url": self.origin + "/mcp", "connection": "profile-mcp-0"}
        payload = {**self.payload, "node": {"config": config}, "httpOrigins": []}
        with self.assertRaisesRegex(JobError, "outside the administrator HTTP allowlist"):
            mcp_discover(payload)
        dedicated = {**payload["connections"][1], "provider": "mcp"}
        payload["connections"] = [dedicated]
        self.assertEqual(mcp_discover(payload)["output"]["tools"], ["lookup", "private_tool"])
        self.assertEqual(select_grants("mcp-discover", config, [dedicated]), [dedicated])
        with self.assertRaises(MissingConnection):
            select_grants("http", config, [dedicated])
        with self.assertRaisesRegex(JobError, "outside the administrator allowlist"):
            http_node(payload)

    def test_default_mcp_origins_can_be_disabled(self):
        env = {"STUDIO_JOB_IMAGE": "fixture", "STUDIO_RUNNER_TOKEN": "fixture-" + "r" * 40,
               "STUDIO_HTTP_TARGETS": "https://custom.example"}
        with patch.dict(os.environ, env, clear=True), patch("broker.docker", return_value=Mock(stdout=b"sha256:" + b"a" * 64)):
            with patch.object(Broker, "reconcile"):
                default = Broker()
                os.environ["STUDIO_MCP_TARGETS"] = ""
                disabled = Broker()
        self.assertEqual(default.http_origins, {"https://custom.example"})
        self.assertEqual(default.mcp_origins, {"https://custom.example", "https://learn.microsoft.com", "https://api.githubcopilot.com"})
        self.assertEqual(disabled.mcp_origins, {"https://custom.example"})


@unittest.skipUnless(os.environ.get("STUDIO_TEST_JOB_IMAGE") and os.environ.get("STUDIO_TEST_NATIVE_FIXTURE"),
                     "set STUDIO_TEST_JOB_IMAGE and STUDIO_TEST_NATIVE_FIXTURE for native Docker checks")
class ProfileDockerCases(unittest.TestCase):
    def test_selected_skill_and_mcp_tool_reach_real_native_clis(self):
        fixture = docker("create", "--network", "bridge", "python:3.13-alpine",
                         "python", "-B", "/fixture.py").stdout.decode().strip()
        self.addCleanup(docker, "container", "rm", "--force", fixture, check=False)
        docker("cp", str(Path(__file__).with_name("provider_fixture.py")), f"{fixture}:/fixture.py")
        docker("start", fixture)
        address = docker("container", "inspect", "--format", "{{.NetworkSettings.Networks.bridge.IPAddress}}",
                         fixture).stdout.decode().strip()
        origin = f"http://{address}:8080"
        time.sleep(0.25)
        deployment = "fixture-profile-" + uuid.uuid4().hex
        project_id, run_id = "weather", "native-profile"
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "fixture"
            project.mkdir()
            (project / "README.md").write_text("Native profile integration project.\n")
            env = {"STUDIO_JOB_IMAGE": os.environ["STUDIO_TEST_JOB_IMAGE"], "STUDIO_RUNNER_TOKEN": "fixture-" + "p" * 40,
                   "STUDIO_LOCAL_SOURCE_ROOT": temporary, "STUDIO_HTTP_TARGETS": origin, "STUDIO_JOB_NAMESPACE": deployment}
            with patch.dict(os.environ, env):
                broker = Broker()
            self.addCleanup(docker, "volume", "rm", broker.volume_name(project_id, run_id), check=False)
            scope = {"projectId": project_id, "runId": run_id}
            payload = profile_payload(origin)
            config, grants = payload["node"]["config"], payload["connections"]
            discovery = broker.execute({**scope, "node": {"id": "discover", "type": "mcp-discover", "config": {
                "url": origin + "/mcp", "connection": "profile-mcp-0",
            }}, "connections": grants})
            self.assertEqual(discovery["output"]["tools"], ["lookup", "private_tool"], discovery)

            providers = {
                name: {"agent": name, "model": model, "grant": {**grants[0], "provider": name,
                       "secret": f"fixture-{name}-token", "endpoint": origin + path}}
                for name, model, path in (("codex", "gpt-5.4", "/v1"), ("claude", "claude-sonnet-4-6", ""),
                                          ("copilot", "gpt-4.1", "/v1"))
            }
            for name, provider in providers.items():
                with self.subTest(test=name):
                    checked = broker.execute({**scope, "node": {"id": name, "type": "profile-test", "config": {
                        **config, "agent": name, "model": provider["model"],
                    }}, "connections": [provider["grant"], grants[1]]})
                    self.assertEqual(checked["status"], "succeeded", checked)
                    self.assertEqual(checked["output"]["tools"], {"Fixture docs": ["lookup"]})
            volume = docker("volume", "inspect", broker.volume_name(project_id, run_id), check=False)
            self.assertNotEqual(volume.returncode, 0, "Connection tests must not create a run volume.")

            def role(kind, provider, prompt, node_id):
                return broker.execute({**scope, "source": {"kind": "local", "location": "fixture"},
                    "node": {"type": kind, "id": node_id, "config": {
                        **config, "agent": provider["agent"], "model": provider["model"], "prompt": prompt,
                    }}, "connections": [provider["grant"], grants[1]]})

            coded = role("coder", providers["copilot"], "Implement the WeatherForecast API.", "coder")
            self.assertEqual(coded["status"], "succeeded", coded)
            self.assertEqual(coded["output"]["mcpCalls"], [{"server": "Fixture docs", "name": "lookup", "isError": False}])
            blocked = role("reviewer", providers["codex"], "Call a tool outside the profile.", "blocked-review")
            self.assertEqual(blocked["status"], "failed", blocked)
            self.assertIn("this profile has not approved", blocked["output"]["summary"])
            reviewed = role("reviewer", providers["claude"], "Review the WeatherForecast changes.", "reviewer")
            self.assertEqual(reviewed["status"], "succeeded", reviewed)
            self.assertEqual(reviewed["output"]["mcpCalls"], coded["output"]["mcpCalls"])
            self.assertEqual(reviewed["output"]["snapshot"], coded["output"]["snapshot"])
            history = json.loads(docker("exec", fixture, "python", "-c",
                "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8080/profile-history').read().decode())").stdout)
            calls = [entry for entry in history if entry["method"] == "tools/call"]
            self.assertEqual([entry["params"] for entry in calls], [{"name": "lookup", "arguments": {"query": "weather"}}] * 2)
            turns = [entry for entry in history if entry["method"] == "model" and "fixture-profile-skill" in entry["prompt"]]
            self.assertEqual({entry["path"] for entry in turns}, {"/v1/chat/completions", "/v1/responses", "/v1/messages"})
            self.assertFalse(any("fixture-http-token" in entry["prompt"] for entry in turns))
