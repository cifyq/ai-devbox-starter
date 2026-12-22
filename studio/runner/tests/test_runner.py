from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker, Handler, docker, export_local, select_grants
from common import JobError, MissingConnection, allowed_origins, git_remote, redact, redaction_values
from connectors import api_chat, deliver, http_node
import repository
from provider_fixture import WEATHER_VERIFIER
from roles import round_turns, verified_vote


def connection(name, endpoint=None):
    return {"id": f"{name}-id", "name": name, "provider": name, "endpoint": endpoint, "secret": f"fixture-{name}-token"}


def assert_weather_contract(test, observations):
    observed_get, observed_post = observations
    test.assertEqual(observed_get, {
        "method": "GET", "path": "/weatherforecast", "status": 200, "contentType": "application/json",
        "body": {"location": "Sample City", "temperatureC": 18, "summary": "Clear"},
    })
    test.assertEqual({key: observed_post[key] for key in ("method", "path", "status")}, {
        "method": "POST", "path": "/weatherforecast", "status": 405,
    })
    test.assertIn("GET", observed_post["allow"])


class ValidationCases(unittest.TestCase):
    def test_connector_grants_follow_roles(self):
        items = [connection(item) for item in ("codex", "claude", "github", "http", "openai")]
        bindings = {"codex": "codex", "claude": "claude"}
        self.assertEqual([item["provider"] for item in select_grants("council", {"connections": bindings}, items)],
                         ["codex", "claude"])
        self.assertEqual(select_grants("coder", {"agent": "claude", "connection": "claude"}, items), [items[1]])
        self.assertEqual(select_grants("test", {"connection": "github"}, items), [])
        with self.assertRaises(MissingConnection):
            select_grants("agent", {"connection": "codex"}, items)
        with self.assertRaises(MissingConnection):
            select_grants("coder", {"agent": "codex", "connection": "codex-id"}, items)

    def test_git_rejects_unapproved_transports_and_origins(self):
        allow = allowed_origins("https://github.com")
        self.assertEqual(git_remote("https://github.com/example/repo.git", allow), "https://github.com/example/repo.git")
        for remote in ("file:///project", "git@github.com:owner/repo", "https://user@github.com/owner/repo",
                       "https://github.com.example/owner/repo", "https://github.com/%2e%2e/private", "http://github.com/a/b"):
            with self.subTest(remote=remote), self.assertRaises(JobError):
                git_remote(remote, allow)

    def test_import_omits_git_metadata_and_refuses_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "nested" / "fixture"
            project.mkdir(parents=True)
            (project / "README.md").write_text("studio fixture\n")
            (project / ".git").write_text("gitdir: outside\n")
            (root / "other-project").write_text("private\n")
            archive = io.BytesIO()
            export_local(root, "nested/fixture", archive)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as captured:
                self.assertEqual(captured.getnames(), ["README.md"])
                self.assertEqual(captured.extractfile("README.md").read(), b"studio fixture\n")
            (project / "escape").symlink_to(root / "other-project")
            with self.assertRaisesRegex(JobError, "regular files"):
                export_local(root, "nested/fixture", io.BytesIO())
            (root / "alias").symlink_to(project)
            with self.assertRaises(JobError):
                export_local(root, "alias", io.BytesIO())
            with self.assertRaises(JobError):
                export_local(root, "nested/../fixture", io.BytesIO())

    def test_git_patch_advances_snapshot_and_invalidates_previous_review(self):
        patch_body = ("diff --git a/fixture b/fixture\nnew file mode 100644\n--- /dev/null\n+++ b/fixture\n"
                      "@@ -0,0 +1 @@\n+studio\n")
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            state = work / "state"
            state.mkdir()
            source = {"kind": "local", "location": "fixture"}
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w"):
                pass
            archive.seek(0)
            with patch.multiple(repository, STATE=state, BARE=state / "repository.git"):
                base = repository.capture_source({"source": source}, archive, work)
                repository.record_review("first-review", base, "claude")
                directory = repository.checkout(work / "scratch")
                revision = repository.record_patch("first-coder", patch_body, directory)
                self.assertEqual(repository.was_coded("first-coder"), revision)
                self.assertEqual(repository.snapshot(), revision)
                self.assertIn("+studio", repository.diff(base, revision))
                self.assertFalse(repository.has_review(revision))
                repository.record_review("second-review", revision, "copilot")
                self.assertTrue(repository.has_review(revision))
                self.assertFalse(repository.has_passing_tests(revision))
                repository.record_test("build", revision, "failed")
                self.assertFalse(repository.has_passing_tests(revision))
                repository.record_test("build", revision, "succeeded")
                self.assertTrue(repository.has_passing_tests(revision))
                scratch = repository.checkout(work / "second-scratch")
                second = repository.record_patch("second-coder", patch_body.replace("fixture", "second"), scratch)
                self.assertFalse(repository.has_passing_tests(second))
                repository.record_review("third-review", second, "claude")
                with self.assertRaisesRegex(JobError, "Passing test evidence"):
                    deliver({"node": {"config": {"mode": "diff"}},
                             "previous": {"test": {"status": "succeeded", "output": {"snapshot": second}}}})
                with self.assertRaisesRegex(JobError, "current snapshot"):
                    repository.record_test("build", revision, "succeeded")

    def test_acceptance_requires_unconditional_attestation_and_exact_candidate(self):
        original = {"participant": "claude", "candidate_id": "fixture/v1@sha256:exact", "verdict": "accept",
                    "reason": "The provided tests cover every acceptance criterion.", "blocking_objections": [], "unconditional_accept": True}
        self.assertEqual(verified_vote(json.dumps(original), "claude", original["candidate_id"]), original)
        for changes in ({"candidate_id": "unverified"}, {"unconditional_accept": False}, {"unconditional_accept": 1},
                        {"reason": "I accept if the endpoints are changed."}, {"blocking_objections": ["change endpoints"]},
                        {"reason": "I accept, provided the endpoint changes."}, {"reason": "Provided that the endpoint changes, I accept."},
                        {"reason": "Provided the endpoint changes, I accept."},
                        {"reason": "The candidate meets the requirements, provided the endpoint changes."}):
            with self.subTest(changes=changes), self.assertRaises(JobError):
                verified_vote(json.dumps(original | changes), "claude", original["candidate_id"])
        without_flag = {key: value for key, value in original.items() if key != "unconditional_accept"}
        with self.assertRaises(JobError):
            verified_vote(json.dumps(without_flag), "claude", original["candidate_id"])
        with self.assertRaises(JobError):
            verified_vote(json.dumps(original)[:-1] + ', "unconditional_accept": true}', "claude", original["candidate_id"])

    def test_outstanding_council_turn_is_not_replayed_without_auth_failure_evidence(self):
        state = {"round": 1, "calls": {"1-codex": {"phase": "issued"}}}
        payload = {"connections": [connection("codex")]}
        with tempfile.TemporaryDirectory() as temporary, patch("roles.invoke") as invocation:
            with self.assertRaisesRegex(JobError, "uncertain effects"):
                round_turns(Path(temporary), "decisions/fixture", state, payload)
            invocation.assert_not_called()

    def test_secret_redaction_includes_nested_encoded_forms(self):
        conn = connection("github")
        secrets = redaction_values([conn])
        result = redact({"value": [conn["secret"], f"prefix{secrets[0]}suffix"]}, secrets)
        self.assertEqual(result, {"value": ["[redacted]", "prefix[redacted]suffix"]})

    def test_github_and_azure_delivery_send_only_reviewed_snapshot(self):
        for provider, remote, target, existing, created, draft_flag, expected_url in (
            ("github", "https://github.com/acme/demo.git", {"default_branch": "main"}, [], {"number": 11},
             "draft", "https://github.com/acme/demo/pull/11"),
            ("azure-devops", "https://dev.azure.com/acme/project/_git/demo", {"defaultBranch": "refs/heads/main"},
             {"value": []}, {"pullRequestId": 22}, "isDraft", "https://dev.azure.com/acme/project/_git/demo/pullrequest/22"),
        ):
            with (
                self.subTest(provider=provider),
                patch.object(repository, "snapshot", side_effect=lambda ref=repository.HEAD: "base" if ref == repository.BASE else "current"),
                patch.object(repository, "has_review", return_value=False) as reviewed,
                patch.object(repository, "has_passing_tests", return_value=False) as passed,
                patch.object(repository, "diff", return_value="diff evidence"),
                patch.object(repository, "published_branch") as push,
                patch.object(repository, "remote_branch", return_value="stale") as remote_ref,
                patch("connectors.json_request", side_effect=[target, existing, created]) as request,
            ):
                source = {"kind": "git", "location": remote, "ref": "HEAD"}
                conn = connection(provider)
                config = {"mode": "approved-pr"}
                payload = {"source": source, "node": {"config": config}, "connections": [conn], "runId": "fixture"}
                with self.assertRaisesRegex(JobError, "exact snapshot"):
                    deliver(payload)
                reviewed.return_value = True
                with self.assertRaisesRegex(JobError, "Passing test evidence"):
                    deliver(payload)
                self.assertFalse(request.called)
                self.assertFalse(push.called)
                passed.return_value = True
                self.assertEqual(deliver(payload)["status"], "waiting_approval")
                self.assertFalse(request.called)
                self.assertFalse(push.called)
                config["mode"] = "draft-pr"
                with self.assertRaisesRegex(JobError, "target branch differs"):
                    deliver(payload)
                self.assertFalse(push.called)
                self.assertEqual(request.call_count, 1)
                request.reset_mock(side_effect=True)
                request.side_effect = [target, existing]
                remote_ref.side_effect = ["base", "advanced"]
                with self.assertRaisesRegex(JobError, "target branch differs"):
                    deliver(payload)
                self.assertTrue(push.called)
                self.assertEqual(request.call_count, 2)
                self.assertTrue(all(len(call.args) == 1 for call in request.call_args_list))
                request.reset_mock(side_effect=True)
                request.side_effect = [target, existing, created]
                remote_ref.side_effect = None
                remote_ref.return_value = "base"
                self.assertEqual(deliver(payload)["output"]["pullRequestUrl"], expected_url)
                self.assertEqual(push.call_args.args[1], "current")
                self.assertEqual(request.call_args.args[1], "POST")
                self.assertIs(request.call_args.args[3][draft_flag], True)
                self.assertEqual(remote_ref.call_args.args[1], "main")


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, self.headers.get("Authorization")))
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/secret")
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"received":true}')

    def do_POST(self):
        self.server.calls.append((self.path, self.headers.get("Authorization")))
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == "/echo-body":
            response = {"request": raw.decode(), "type": self.headers.get("Content-Type")}
        else:
            received = json.loads(raw)
            response = {"choices": [{"message": {"content": received["messages"][0]["content"]}}]}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(response).encode())


class ConnectorCases(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        self.server.calls = []
        self.server_thread = threading.Thread(target=self.server.serve_forever)
        self.server_thread.start()
        self.address = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server_thread.join()
        self.server.server_close()

    def test_api_post_uses_selected_base_and_key(self):
        result = api_chat({"node": {"config": {"model": "fixture-model", "prompt": "fixture prompt"}},
                           "connections": [connection("openai", self.address + "/api")], "httpOrigins": [self.address]})
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["output"]["text"], "fixture prompt")
        self.assertEqual(self.server.calls, [("/api/chat/completions", "Bearer fixture-openai-token")])

    def test_http_auth_is_origin_bound_and_does_not_follow_redirects(self):
        payload = {"node": {"config": {"url": self.address + "/redirect"}}, "httpOrigins": [self.address],
                   "connections": [connection("http", self.address)]}
        result = http_node(payload)
        self.assertEqual(result["output"]["httpStatus"], 302)
        self.assertEqual(self.server.calls, [("/redirect", "Bearer fixture-http-token")])
        payload["connections"][0]["endpoint"] = "https://example.test"
        payload["httpOrigins"].append("https://example.test")
        with self.assertRaisesRegex(JobError, "different origin"):
            http_node(payload)
        self.assertEqual(len(self.server.calls), 1)

    def test_http_serializes_explicit_null_but_leaves_missing_body_empty(self):
        config = {"url": self.address + "/echo-body", "method": "POST"}
        payload = {"node": {"config": config}, "httpOrigins": [self.address], "connections": []}
        empty = http_node(payload)["output"]["body"]
        config["body"] = None
        null = http_node(payload)["output"]["body"]
        self.assertEqual(empty, {"request": "", "type": None})
        self.assertEqual(null, {"request": "null", "type": "application/json"})


@unittest.skipUnless(os.environ.get("STUDIO_TEST_JOB_IMAGE"), "set STUDIO_TEST_JOB_IMAGE for the Docker smoke")
class DockerCases(unittest.TestCase):
    def test_weatherforecast_release_and_isolated_worktree(self):
        project_id = "fixture-" + uuid.uuid4().hex
        run_id = "fixture-run"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "fixture"
            source.mkdir()
            (source / "WeatherForecast.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net10.0</TargetFramework>'
                '<ImplicitUsings>enable</ImplicitUsings></PropertyGroup></Project>\n')
            program = (
                'var app = WebApplication.CreateBuilder(args).Build();\n'
                'app.MapGet("/weatherforecast", () => new { location = "Sample City", temperatureC = 18, summary = "Clear" });\n'
                'app.Run();\n')
            (source / "Program.cs").write_text(program)
            env = {"STUDIO_JOB_IMAGE": os.environ["STUDIO_TEST_JOB_IMAGE"], "STUDIO_RUNNER_TOKEN": "fixture-" + "r" * 40,
                   "STUDIO_LOCAL_SOURCE_ROOT": str(root)}
            with patch.dict(os.environ, env):
                broker = Broker()
            self.addCleanup(docker, "volume", "rm", broker.volume_name(project_id, run_id), check=False)
            request = {"projectId": project_id, "runId": run_id, "source": {"kind": "local", "location": "fixture"},
                       "connections": [connection("codex")], "node": {"id": "health", "type": "test", "config": {
                           "command": ["/bin/sh", "-ec", 'test "$(id -u)" = 10001 && test ! -e /var/run/docker.sock && '
                                       'test ! -w /state && test ! -e /imports && test -z "${OPENAI_API_KEY:-}" && '
                                       'test -z "${STUDIO_RUNNER_TOKEN:-}" && test -z "${DOCKER_HOST:-}" && '
                                       'test -f Program.cs && echo scratch > disposable.txt'],
                       }}}
            boundary = broker.execute(request)
            self.assertEqual(boundary["status"], "succeeded", boundary)
            request["node"] = {"id": "weather", "type": "test", "config": {"recipe": "weatherforecast"}}
            # A registered local project's bytes remain pinned once the run starts.
            (source / "Program.cs").write_text("bad source changed after capture\n")
            actual = broker.execute(request)
            self.assertEqual(actual["status"], "succeeded", actual)
            assert_weather_contract(self, actual["output"]["checks"])
            self.assertEqual(boundary["output"]["snapshot"], actual["output"]["snapshot"])

            (source / "Program.cs").write_text(program.replace("app.Run();", (
                'app.MapPost("/weatherforecast", (HttpContext context) => { '
                'context.Response.Headers.Allow = "TARGET"; return Results.StatusCode(405); });\n'
                'app.Run();'
            )))
            invalid_run = "invalid-allow"
            self.addCleanup(docker, "volume", "rm", broker.volume_name(project_id, invalid_run), check=False)
            invalid = broker.execute(dict(request, runId=invalid_run))
            self.assertEqual(invalid["status"], "failed", invalid)
            self.assertEqual(invalid["output"]["checks"][1], {
                "method": "POST", "path": "/weatherforecast", "status": 405, "allow": ["TARGET"],
            })

            (source / "Program.cs").write_text(program)
            checks = source / ".studio" / "acceptance"
            checks.mkdir(parents=True)
            (checks / "Acceptance.csproj").write_text(
                '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework>'
                '<OutputType>Exe</OutputType><ImplicitUsings>enable</ImplicitUsings></PropertyGroup></Project>')
            (checks / "Program.cs").write_text(WEATHER_VERIFIER)
            (checks.parent / "verification.json").write_text(json.dumps({
                "version": 1, "checks": [{"id": "weather-http", "criterion": "Unknown route returns 404",
                                         "kind": "dotnet-run", "path": ".studio/acceptance/Acceptance.csproj"}],
            }))
            with_verifier = "weather-with-project-verifier"
            self.addCleanup(docker, "volume", "rm", broker.volume_name(project_id, with_verifier), check=False)
            result = broker.execute(dict(request, runId=with_verifier))
            self.assertEqual(result["status"], "succeeded", result)
            assert_weather_contract(self, result["output"]["checks"])
            check, = result["output"]["verification"]
            self.assertEqual(check["id"], "weather-http")
            self.assertIs(check["passed"], True)
            self.assertIn("GET /__verification_missing -> 404", check["detail"])

    def test_project_verification_uses_pinned_native_tests_and_requires_assertions(self):
        project_id = "fixture-" + uuid.uuid4().hex
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "receipt"
            manifest = source / ".studio" / "verification.json"
            manifest.parent.mkdir(parents=True)
            native = source / "-receipt.test.mjs"
            native.write_text('import { test } from "node:test";\n'
                              'import assert from "node:assert/strict";\n'
                              'import { writeFileSync } from "node:fs";\n'
                              'test("computes receipt total", () => {\n'
                              'assert.equal([6, 4].reduce((sum, price) => sum + price, 0), 10);\n'
                              'writeFileSync("discarded.txt", "scratch");\n'
                              '});\n')
            (source / "verify suite.sh").write_text(
                'test "$(id -u)" = 10001 && test ! -w /state && test ! -e /var/run/docker.sock && '
                'test ! -e discarded.txt && test -z "${OPENAI_API_KEY:-}"\n')
            manifest.write_text(json.dumps({"version": 1, "checks": [
                {"id": "total", "criterion": "Receipt total matches item sum", "kind": "node-test", "path": native.name},
                {"id": "isolated", "criterion": "Other test artifacts are discarded", "kind": "shell", "path": "verify suite.sh"},
            ]}))
            with patch.dict(os.environ, STUDIO_JOB_IMAGE=os.environ["STUDIO_TEST_JOB_IMAGE"],
                            STUDIO_RUNNER_TOKEN="fixture-" + "r" * 40, STUDIO_LOCAL_SOURCE_ROOT=str(root)):
                broker = Broker()
            request = {"projectId": project_id, "source": {"kind": "local", "location": "receipt"},
                       "connections": [connection("codex")],
                       "node": {"id": "verify", "type": "test", "config": {"recipe": "project"}}}
            for run, expected in (("actual-assertions", "succeeded"), ("empty-test", "failed")):
                self.addCleanup(docker, "volume", "rm", broker.volume_name(project_id, run), check=False)
                result = broker.execute(dict(request, runId=run))
                self.assertEqual(result["status"], expected, result)
                receipt, shell = result["output"]["verification"]
                self.assertIs(shell["passed"], True)
                self.assertEqual(receipt["exitCode"], 0)
                self.assertEqual(receipt["passed"], expected == "succeeded")
                if expected == "succeeded":
                    self.assertIn("computes receipt total", receipt["detail"])
                    native.write_text("// No tests. Node itself still returns exit code zero.\n")
                else:
                    self.assertEqual(result["output"]["exitCode"], 1)
                    self.assertIn("no passing tests", receipt["detail"])

    @unittest.skipUnless(os.environ.get("STUDIO_TEST_NATIVE_FIXTURE"), "set STUDIO_TEST_NATIVE_FIXTURE for native CLI calls")
    def test_native_council_coder_review_and_diff(self):
        fixture_image = "python:3.13-alpine"
        fixture = docker("create", "--network", "bridge", fixture_image, "python", "-B", "/fixture.py").stdout.decode().strip()
        self.addCleanup(docker, "container", "rm", "--force", fixture, check=False)
        docker("cp", str(Path(__file__).with_name("provider_fixture.py")), f"{fixture}:/fixture.py")
        docker("start", fixture)
        address = docker("container", "inspect", "--format", "{{.NetworkSettings.Networks.bridge.IPAddress}}", fixture).stdout.decode().strip()
        origin = f"http://{address}:8080"
        time.sleep(0.25)

        project_id = "fixture-" + uuid.uuid4().hex
        run_id = "native-run"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "fixture").mkdir()
            (root / "fixture" / "README.md").write_text("Native Studio smoke fixture\n")
            env = {"STUDIO_JOB_IMAGE": os.environ["STUDIO_TEST_JOB_IMAGE"], "STUDIO_RUNNER_TOKEN": "fixture-" + "r" * 40,
                   "STUDIO_LOCAL_SOURCE_ROOT": str(root), "STUDIO_HTTP_TARGETS": origin}
            with patch.dict(os.environ, env):
                broker = Broker()
            self.addCleanup(docker, "volume", "rm", broker.volume_name(project_id, run_id), check=False)
            scope = {"projectId": project_id, "runId": run_id, "source": {"kind": "local", "location": "fixture"}}
            codex = connection("codex", origin + "/v1")
            claude = connection("claude", origin)
            copilot = connection("copilot", origin + "/v1")
            council_config = {"prompt": "Plan a .NET 10 WeatherForecast API and two HTTP checks.",
                              "codexModel": "gpt-5.4", "claudeModel": "claude-sonnet-4-6"}
            council_request = {**scope, "node": {"id": "council", "type": "council", "config": council_config},
                               "input": {"task": "Distinct WeatherForecast task alpha"},
                               "previous": {"research": {"status": "succeeded", "output": {"summary": "Distinct prior evidence alpha"}}},
                               "connections": [codex, dict(claude, secret="fixture-reject-vote")]}
            waiting = broker.execute(council_request)
            self.assertEqual(waiting["status"], "waiting_connection", waiting)
            self.assertEqual(waiting["output"]["participant"], "claude")
            names = {item["name"] for item in waiting["output"]["artifacts"]}
            self.assertTrue({"codex-vote.json", "claude-round-1.md", "claude-round-2.md", "candidate-v1.md"} <= names)

            def history():
                return json.loads(docker("exec", fixture, "python", "-c",
                    "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8080/history').read().decode())").stdout)

            rejected = history()
            self.assertTrue(any(item["rejected"] and item["cli"] == "claude" and item["round"] == 3 for item in rejected))
            self.assertEqual(broker.execute(council_request)["status"], "waiting_connection")
            self.assertEqual(history(), rejected)
            result = broker.execute(dict(council_request, connections=[codex, claude]))
            self.assertEqual(result["status"], "succeeded", result)
            finished = history()
            resumed = finished[len(rejected):]
            self.assertEqual(len(resumed), 1)
            self.assertEqual((resumed[0]["cli"], resumed[0]["round"], resumed[0]["rejected"]), ("claude", 3, False))
            self.assertIn(resumed[0]["packet"], {item["packet"] for item in rejected if item["rejected"]})
            self.assertEqual({(item["cli"], item["round"]) for item in finished if not item["rejected"]},
                             {(provider, number) for provider in ("codex", "claude") for number in (1, 2, 3)})
            self.assertEqual(sum(not item["rejected"] for item in finished), 6)
            results = {"council": result}
            workflow = (
                ("coder", "coder", {"agent": "copilot", "connection": "copilot", "model": "gpt-4.1",
                                    "prompt": "Implement the WeatherForecast API."}, [copilot]),
                ("test", "test", {"recipe": "weatherforecast"}, []),
                ("copilot-review", "reviewer", {"agent": "copilot", "connection": "copilot", "model": "gpt-4.1",
                                               "prompt": "Verify the WeatherForecast changes."}, [copilot]),
                ("reviewer", "reviewer", {"agent": "claude", "model": "claude-sonnet-4-6",
                                          "prompt": "Verify the WeatherForecast changes."}, [claude]),
                ("deliver", "deliver", {"mode": "diff"}, []),
            )
            for node, kind, config, connections in workflow:
                dispatch = {**scope, "node": {"id": node, "type": kind, "config": config},
                            "connections": connections, "previous": results}
                if config.get("agent") == "copilot":
                    bad = broker.execute(dict(dispatch, connections=[dict(copilot, secret="fixture-copilot-unauthorized")]))
                    self.assertEqual(bad["status"], "waiting_connection", (node, bad))
                    self.assertNotIn("fixture-copilot-unauthorized", json.dumps(bad))
                if kind == "coder":
                    non_auth = broker.execute(dict(dispatch, connections=[dict(copilot, secret="fixture-copilot-invalid-request")]))
                    self.assertEqual(non_auth["status"], "failed", non_auth)
                result = broker.execute(dispatch)
                self.assertEqual(result["status"], "succeeded", (node, result))
                results[node] = result
            votes = results["council"]["output"]["votes"]
            self.assertEqual({vote["participant"] for vote in votes}, {"codex", "claude"})
            self.assertEqual({vote["verdict"] for vote in votes}, {"accept"})
            self.assertTrue(all(vote["unconditional_accept"] for vote in votes))
            self.assertEqual(len({vote["candidate_id"] for vote in votes}), 1)
            assert_weather_contract(self, results["test"]["output"]["checks"])
            self.assertEqual(len({results[role]["output"]["snapshot"] for role in ("coder", "test", "reviewer", "deliver")}), 1)
            self.assertEqual(results["copilot-review"]["output"]["snapshot"], results["test"]["output"]["snapshot"])
            self.assertIn("HTTP 401", results["copilot-review"]["output"]["artifacts"][0]["content"])
            diff = results["deliver"]["output"]["artifacts"][0]["content"]
            self.assertIn('app.MapGet("/weatherforecast"', diff)
            self.assertIn("<TargetFramework>net10.0</TargetFramework>", diff)

            second = "native-second-task"
            self.addCleanup(docker, "volume", "rm", broker.volume_name(project_id, second), check=False)
            second_request = dict(council_request, runId=second, connections=[dict(codex, secret="fixture-reject-vote"), claude],
                                  input={"task": "Distinct WeatherForecast task beta"},
                                  previous={"research": {"status": "succeeded", "output": {"summary": "Distinct prior evidence beta"}}})
            codex_wait = broker.execute(second_request)
            self.assertEqual((codex_wait["status"], codex_wait["output"].get("participant")), ("waiting_connection", "codex"), codex_wait)
            second_result = broker.execute(dict(second_request, connections=[codex, claude]))
            self.assertEqual(second_result["status"], "succeeded", second_result)
            first_proposals = {item["cli"]: item["prompt"] for item in finished if item["round"] == 1}
            second_proposals = {item["cli"]: item["prompt"] for item in history()[len(finished):] if item["round"] == 1}
            for cli in ("codex", "claude"):
                self.assertIn("Distinct WeatherForecast task alpha", first_proposals[cli])
                self.assertIn("Distinct prior evidence alpha", first_proposals[cli])
                self.assertIn("Distinct WeatherForecast task beta", second_proposals[cli])
                self.assertIn("Distinct prior evidence beta", second_proposals[cli])
                self.assertNotIn("Distinct WeatherForecast task alpha", second_proposals[cli])

    @unittest.skipUnless(os.environ.get("STUDIO_TEST_NATIVE_FIXTURE"), "set STUDIO_TEST_NATIVE_FIXTURE for native CLI calls")
    def test_native_codex_only_council(self):
        fixture = docker("create", "--network", "bridge", "python:3.13-alpine",
                         "python", "-B", "/fixture.py").stdout.decode().strip()
        self.addCleanup(docker, "container", "rm", "--force", fixture, check=False)
        docker("cp", str(Path(__file__).with_name("provider_fixture.py")), f"{fixture}:/fixture.py")
        docker("start", fixture)
        address = docker("container", "inspect", "--format", "{{.NetworkSettings.Networks.bridge.IPAddress}}",
                         fixture).stdout.decode().strip()
        origin = f"http://{address}:8080"

        def history():
            return json.loads(docker("exec", fixture, "python", "-c",
                "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8080/history').read().decode())").stdout)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "fixture").mkdir()
            (root / "fixture" / "README.md").write_text("Distinct solo repository evidence.")
            env = {"STUDIO_JOB_IMAGE": os.environ["STUDIO_TEST_JOB_IMAGE"], "STUDIO_RUNNER_TOKEN": "fixture-" + "r" * 40,
                   "STUDIO_LOCAL_SOURCE_ROOT": str(root), "STUDIO_HTTP_TARGETS": origin}
            with patch.dict(os.environ, env):
                broker = Broker()
            project, run = "fixture-" + uuid.uuid4().hex, "solo-advice"
            self.addCleanup(docker, "volume", "rm", broker.volume_name(project, run), check=False)
            codex = dict(connection("codex", origin + "/v1"), name="custom-codex")
            claude = connection("claude", origin)
            config = {"mode": "codex-only", "prompt": "Choose a design based on the supplied API contract.",
                      "connections": {"codex": "custom-codex", "claude": "claude"}, "codexModel": "gpt-5.4",
                      "candidate": "Distinct proposed candidate.", "files": ["README.md"]}
            request = {"projectId": project, "runId": run, "source": {"kind": "local", "location": "fixture"},
                       "input": {"task": "Distinct solo workflow task."},
                       "previous": {"research": {"status": "succeeded", "output": {"summary": "Distinct solo prior evidence."}}}}

            def execute(node_id, key, *, resume=None, **changes):
                node = {"id": node_id, "type": "council", "config": config | changes}
                checkout = {} if resume is None else {"reuseLocalSource": True, "expectedLocalSourceRevision": resume}
                return broker.execute(dict(request, node=node, connections=[dict(codex, secret=key), claude], **checkout))

            waiting = execute("solo", "fixture-solo-rejected")
            self.assertEqual(waiting["status"], "waiting_connection", waiting)
            self.assertEqual(waiting["output"]["aliases"], ["custom-codex"])
            rejected = history()
            self.assertEqual(len(rejected), 1)
            self.assertEqual(rejected[0]["status"], 401)
            self.assertEqual(execute("solo", "fixture-solo-rejected"), waiting)
            self.assertEqual(history(), rejected)

            mismatch = execute("solo", codex["secret"], resume="0" * 40)
            self.assertEqual(mismatch["status"], "failed", mismatch)
            self.assertIn("no longer matches the recorded snapshot", mismatch["output"]["summary"])
            self.assertEqual(history(), rejected)

            result = execute("solo", codex["secret"], resume=waiting["output"]["snapshot"])
            self.assertEqual(result["status"], "succeeded", result)
            self.assertEqual(result["output"]["decision"],
                             "Keep the existing API contract and verify two responses after a Release publish.")
            self.assertNotIn("votes", result["output"])
            self.assertEqual(execute("solo", codex["secret"]), result)
            completed = history()
            self.assertEqual(len(completed), 2)
            self.assertEqual(completed[1]["packet"], rejected[0]["packet"])
            for fact in ("Distinct solo repository evidence.", "Distinct solo workflow task.",
                         "Distinct solo prior evidence.", "Distinct proposed candidate."):
                self.assertIn(fact, completed[1]["prompt"])

            blocked = execute("blocked", codex["secret"], prompt="Review fixture-solo-blocker.")
            self.assertEqual(blocked["status"], "failed", blocked)
            self.assertEqual(blocked["output"]["blockingObjections"], ["Obtain the API owner's decision about the public route."])
            invalid = execute("invalid", "fixture-solo-invalid")
            self.assertEqual(invalid["status"], "failed", invalid)
            self.assertEqual(execute("invalid", codex["secret"]), invalid)
            finished = history()
            self.assertEqual([call["status"] for call in finished], [401, 200, 200, 400])
            self.assertEqual({(call["cli"], call["mode"], call["model"]) for call in finished},
                             {("codex", "codex-only", "gpt-5.4")})
            self.assertTrue(all(set(call["tools"]) <= {"request_user_input"} for call in finished),
                            [call["tools"] for call in finished])

            request["runId"] = "solo-lost-checkout"
            volume = broker.volume_name(project, request["runId"])
            self.addCleanup(docker, "volume", "rm", volume, check=False)
            paused = execute("solo", "fixture-solo-rejected")
            self.assertEqual(paused["status"], "waiting_connection", paused)
            calls_before_resume = history()
            self.assertEqual(len(finished) + 1, len(calls_before_resume))
            docker("volume", "rm", volume)
            (root / "fixture" / "README.md").write_text("The live import now contains different evidence.")
            lost = execute("solo", codex["secret"], resume=paused["output"]["snapshot"])
            self.assertEqual(lost["status"], "failed", lost)
            self.assertIn("captured local checkout is unavailable", lost["output"]["summary"])
            self.assertFalse(broker.run_volume_exists(volume))
            self.assertEqual(history(), calls_before_resume)

            request["runId"] = "solo-uncaptured"
            volume = broker.volume_name(project, request["runId"])
            self.addCleanup(docker, "volume", "rm", volume, check=False)
            pre_capture = broker.execute(dict(request, connections=[], node={"id": "solo", "type": "council", "config": config}))
            self.assertEqual(pre_capture["status"], "waiting_connection", pre_capture)
            self.assertNotIn("snapshot", pre_capture["output"])
            self.assertFalse(broker.run_volume_exists(volume))
            self.assertEqual(history(), calls_before_resume)
            resumed = execute("solo", codex["secret"])
            self.assertEqual(resumed["status"], "succeeded", resumed)
            self.assertIn("The live import now contains different evidence.", history()[-1]["prompt"])

    def test_request_disconnect_stops_job_and_restarts_reconcile_own_namespace(self):
        namespace = "fixture-" + uuid.uuid4().hex
        labels = ("--label", "devbox.studio.job=true", "--label")
        fixture_image = os.environ["STUDIO_TEST_JOB_IMAGE"]
        stale = docker("create", *labels, f"devbox.studio.deployment={namespace}", fixture_image).stdout.decode().strip()
        other = docker("create", *labels, f"devbox.studio.deployment={namespace}-other", fixture_image).stdout.decode().strip()
        self.addCleanup(docker, "container", "rm", "--force", stale, check=False)
        self.addCleanup(docker, "container", "rm", "--force", other, check=False)
        project, run = "fixture-project", "cancelled-run"
        with tempfile.TemporaryDirectory() as temporary:
            (Path(temporary) / "fixture").mkdir()
            env = {"STUDIO_JOB_IMAGE": fixture_image, "STUDIO_RUNNER_TOKEN": "fixture-" + "r" * 40,
                   "STUDIO_LOCAL_SOURCE_ROOT": temporary, "STUDIO_JOB_NAMESPACE": namespace}
            with patch.dict(os.environ, env):
                broker = Broker()
            self.addCleanup(docker, "volume", "rm", broker.volume_name(project, run), check=False)
            self.assertNotEqual(docker("container", "inspect", stale, check=False).returncode, 0)
            self.assertEqual(docker("container", "inspect", other, check=False).returncode, 0)
            with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                server.broker = broker
                worker = threading.Thread(target=server.serve_forever)
                worker.start()
                begin = {"projectId": project, "runId": run, "source": {"kind": "local", "location": "fixture"},
                         "node": {"id": "long-test", "type": "test", "config": {"command": ["/bin/sh", "-ec", "sleep 45"]}}}
                body = json.dumps(begin).encode()
                try:
                    with socket.create_connection(("127.0.0.1", server.server_port)) as client:
                        headers = (f"POST /execute HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {broker.token}\r\n"
                                   f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n")
                        client.sendall(headers.encode() + body)
                        running = self.wait_for_job(namespace)
                    for _ in range(60):
                        if docker("container", "inspect", running, check=False).returncode:
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("The Docker job survived the broker client disconnect.")
                    self.assertFalse(docker("container", "ls", "--quiet", "--filter",
                                            f"label=devbox.studio.deployment={namespace}").stdout.strip())
                finally:
                    server.shutdown()
                    worker.join()

    def wait_for_job(self, namespace):
        for _ in range(100):
            jobs = docker("container", "ls", "--quiet", "--filter",
                          f"label=devbox.studio.deployment={namespace}").stdout.decode().split()
            for job in jobs:
                inspected = docker("container", "inspect", "--format", "{{.HostConfig.NetworkMode}}", job, check=False)
                if inspected.stdout.decode().strip() == "bridge":
                    return job
            time.sleep(0.05)
        self.fail("Timed out waiting for the actual test process to start.")


if __name__ == "__main__":
    unittest.main()
