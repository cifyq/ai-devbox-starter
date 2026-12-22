"""Planner payload, published-plan constraints and Git import diagnostics."""

from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import DOCKER, Broker, Handler, PlanRequestError, PlanTimeout, docker
from common import JobError, outcome
from plans import parse_plan, propose
import repository


def conn(provider="codex"):
    return {"id": str(uuid.uuid4()), "name": provider, "provider": provider, "scope": "personal",
            "authMode": "key", "secret": "fixture-studio-key", "endpoint": None}


def planning(brief="Bir kayıt formu oluştur.", grant=None):
    return {"projectId": str(uuid.uuid4()), "brief": brief, "connection": grant or conn()}


def unit_broker():
    broker = object.__new__(Broker)
    broker.timeout = 90
    broker.token = "fixture-runner-bearer"
    broker.slots = threading.BoundedSemaphore(4)
    broker.stopping = threading.Event()
    broker.http_origins = frozenset()
    broker.accounts = Mock()
    broker.accounts.usage_lock.return_value = threading.Lock()
    broker.accounts.job_mount.return_value = "fixture-account-mount"
    broker.job = Mock(return_value=outcome("succeeded", "plan", plan={"name": "Example", "steps": []}))
    return broker


class Plans(unittest.TestCase):
    def test_validates_fenced_instructions_and_rejects_unsupported_configuration(self):
        draft = {"name": " API ", "steps": [{"type": "coder", "label": " Implement ", "prompt": "Build the API."}]}
        blocks = "  ```json\n" + json.dumps(draft) + "\n```  "
        self.assertEqual(parse_plan(blocks)["steps"][0]["label"], "Implement")
        for steps in ([], draft["steps"] * 11, [{"type": "trigger", "label": "Start"}],
                      [{"type": "coder", "label": "Write", "config": {"connectionId": "fake"}}],
                      [{"type": "test", "label": "Shell", "prompt": "arbitrary command"}],
                      [{"type": "deliver", "label": "PR", "mode": "push"}],
                      [{"type": "test", "label": "Local", "command": ["node", "--test"]}]):
            with self.subTest(steps=steps), self.assertRaises(JobError):
                parse_plan(json.dumps(draft | {"steps": steps}))
        with self.assertRaises(JobError):
            parse_plan('{"name": "one", "name": "two", "steps": []}')
        with self.assertRaises(JobError):
            parse_plan("x" * 33_000)

    def test_only_the_brief_and_contract_become_model_input(self):
        brief = "CSV ayrıştırıcısına boş alan desteği ekle ve JS testleriyle doğrula."
        selected = conn("claude")
        response = json.dumps({"name": "API", "steps": [{"type": "test", "label": "HTTP doğrulama"}]}, ensure_ascii=False)
        with patch("plans.invoke", return_value=response) as invoke:
            plan = propose({"brief": brief, "connections": [selected], "httpOrigins": [], "ignored": "private-project-path"})
            self.assertEqual(plan["output"]["plan"]["steps"][0]["type"], "test")
            provider, actual, prompt, *_ = invoke.call_args.args
            self.assertEqual(provider, "claude")
            self.assertEqual(actual, selected)
            self.assertEqual(json.loads(prompt.rsplit("\n\nBrief:\n", 1)[-1]), brief)
            self.assertNotIn(selected["secret"], prompt)
            self.assertNotIn(selected["id"], prompt)
            self.assertNotIn("private-project-path", prompt)
            with self.assertRaises(JobError):
                propose({"brief": selected["secret"], "connections": [selected], "httpOrigins": []})
            invoke.assert_called_once()
        with patch("plans.invoke", return_value=response.replace("HTTP doğrulama", selected["secret"])), self.assertRaises(JobError):
            propose({"brief": brief, "connections": [selected], "httpOrigins": []})

    def test_device_lease_is_held_only_for_the_selected_native_job(self):
        broker = unit_broker()
        request = planning("Ö" * 4000)
        self.assertEqual(broker.plan(request)["name"], "Example")
        self.assertIsNone(broker.job.call_args.kwargs["account_mount"])
        self.assertNotIn("source", broker.job.call_args.args[0])
        self.assertFalse(broker.accounts.job_mount.called)
        key = request["connection"]["id"]
        request["connection"].update(authMode="device", secret=key)
        with patch.object(broker, "job", wraps=broker.job) as job:
            broker.plan(request)
            self.assertEqual(job.call_args.kwargs["account_mount"], "fixture-account-mount")
        broker.accounts.job_mount.assert_called_once_with(request["projectId"], request["connection"])
        self.assertFalse(broker.accounts.usage_lock.return_value.locked())
        with self.assertRaises(PlanRequestError):
            broker.plan(dict(request, brief="Ö" * 4001))

    def test_private_route_returns_http_errors_with_no_credential_detail(self):
        broker = unit_broker()
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.broker = broker
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                def call(token, body):
                    request = Request(f"http://127.0.0.1:{server.server_port}/plans", data=json.dumps(body).encode(),
                                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                    try:
                        response = urlopen(request, timeout=3)
                    except HTTPError as exc:
                        response = exc
                    with response:
                        body = response.read()
                        return response.code, json.loads(body), len(body)
                self.assertEqual(call("wrong", planning())[0], 401)
                self.assertEqual(call(broker.token, {"bogus": True})[0], 400)
                broker.job.return_value = outcome("waiting_connection", "private")
                denied = call(broker.token, planning())
                self.assertEqual(denied[0], 422)
                self.assertNotIn("private", json.dumps(denied[1]))
                broker.job.side_effect = PlanTimeout("The workflow planning request timed out.")
                self.assertEqual(call(broker.token, planning())[0], 504)
                broker.job.side_effect = JobError("Invalid plan")
                self.assertEqual(call(broker.token, planning())[0], 502)
                broker.job.side_effect = None
                multilingual = {"name": "Доработка", "steps": [{"type": "coder", "label": f"Задача {index + 1}",
                                                                "prompt": "Проверка " * 190} for index in range(7)]}
                plan = parse_plan(json.dumps(multilingual, ensure_ascii=False))
                broker.job.return_value = outcome("succeeded", "Generated plan", plan=plan)
                code, response, size = call(broker.token, planning())
                self.assertEqual(code, 200)
                self.assertEqual(response, plan)
                self.assertLess(size, 64 * 1024)
            finally:
                server.shutdown()
                worker.join()


class GitDiagnostics(unittest.TestCase):
    def test_fetch_error_classes_and_public_details(self):
        source = {"kind": "git", "location": "https://github.com/example/studio", "ref": "main"}
        sentinels = {
            "git_ref_not_found": "fatal: couldn't find remote ref main",
            "git_access_denied": "fatal: unable to access: The requested URL returned error: 403",
            "git_unavailable": "fatal: Could not resolve host: github.com",
            "git_fetch_failed": "fatal: invalid index-pack output",
        }
        for code, diagnostic in sentinels.items():
            result = subprocess.CompletedProcess([], 128, stdout=b"", stderr=f"{diagnostic} secret-sentinel".encode())
            with self.subTest(code=code), patch.object(repository.subprocess, "run", return_value=result):
                with self.assertRaises(repository.GitFetchError) as caught:
                    repository.fetch_source(source, None)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.source, source)
                self.assertNotIn("secret-sentinel", str(caught.exception))
        with patch.object(repository.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 240)):
            with self.assertRaises(repository.GitFetchError) as caught:
                repository.fetch_source(source, None)
            self.assertEqual(caught.exception.code, "git_unavailable")


@unittest.skipUnless(os.environ.get("STUDIO_TEST_JOB_IMAGE"), "set STUDIO_TEST_JOB_IMAGE for the Docker smoke")
class DockerPlanner(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("STUDIO_TEST_NATIVE_FIXTURE"), "set STUDIO_TEST_NATIVE_FIXTURE for native CLI calls")
    def test_native_planner_and_empty_project_scaffold(self):
        fixture = docker("create", "--network", "bridge", "python:3.13-alpine", "python", "-B", "/fixture.py").stdout.decode().strip()
        self.addCleanup(docker, "container", "rm", "--force", fixture, check=False)
        docker("cp", str(Path(__file__).with_name("provider_fixture.py")), f"{fixture}:/fixture.py")
        docker("start", fixture)
        address = docker("container", "inspect", "--format", "{{.NetworkSettings.Networks.bridge.IPAddress}}", fixture).stdout.decode().strip()
        origin = f"http://{address}:8080"
        time.sleep(0.25)
        request = planning("Build WeatherForecast with one GET /weatherforecast route.")
        project, run = request["projectId"], "blank-repo"
        namespace = "fixture-plans-" + uuid.uuid4().hex[:16]
        env = {"STUDIO_JOB_IMAGE": os.environ["STUDIO_TEST_JOB_IMAGE"], "STUDIO_RUNNER_TOKEN": "fixture-plans-" + "a" * 40,
               "STUDIO_JOB_NAMESPACE": namespace, "STUDIO_HTTP_TARGETS": origin}
        with patch.dict(os.environ, env):
            broker = Broker()
        selected = request["connection"]
        selected.update(endpoint=origin + "/v1", secret="fixture-codex-token")
        plan = broker.plan(dict(request, model="gpt-5.4"))
        self.assertIn("WeatherForecast", plan["name"])
        self.assertIn(request["brief"], plan["steps"][0]["prompt"])
        self.assertEqual([step["type"] for step in plan["steps"]], ["coder", "test", "reviewer", "deliver"])
        self.assertNotIn(selected["secret"], json.dumps(plan))
        self.assertNotIn(namespace, json.dumps(plan))
        self.addCleanup(docker, "volume", "rm", broker.volume_name(project, run), check=False)
        scope = {"projectId": project, "runId": run, "source": {"kind": "empty", "location": ""}}
        coder = {"id": "build", "type": "coder", "config": {"agent": "codex", "connection": "codex", "model": "gpt-5.4",
                                                           "prompt": "Create the WeatherForecast API."}}
        result = broker.execute(dict(scope, node=coder, connections=[selected], verificationMode="project"))
        self.assertEqual(result["status"], "succeeded", result)
        patch_text = result["output"]["artifacts"][0]["content"]
        self.assertIn("new file mode", patch_text)
        self.assertIn('app.MapGet("/weatherforecast"', patch_text)
        self.assertIn(".studio/verification.json", patch_text)
        self.assertNotIn("README.md", patch_text)
        result = broker.execute(dict(scope, node={"id": "test", "type": "test", "config": {"recipe": "project"}}))
        self.assertEqual(result["status"], "succeeded", result)
        self.assertTrue(result["output"]["verification"])
        reviewer = {"id": "review", "type": "reviewer", "config": {**coder["config"], "prompt": "Check the generated API."}}
        reviewed = broker.execute(dict(scope, node=reviewer, connections=[selected]))
        self.assertEqual(reviewed["status"], "succeeded", reviewed)
        delivered = broker.execute(dict(scope, node={"id": "deliver", "type": "deliver", "config": {"mode": "diff"}}))
        self.assertEqual(delivered["status"], "succeeded", delivered)
        self.assertIn('app.MapGet("/weatherforecast"', delivered["output"]["artifacts"][0]["content"])
        with self.assertRaisesRegex(JobError, "requires a registered HTTPS Git repository"):
            broker.execute(dict(scope, node={"id": "deliver", "type": "deliver", "config": {"mode": "draft-pr"}}))

    @unittest.skipUnless(os.environ.get("STUDIO_TEST_NATIVE_FIXTURE"), "set STUDIO_TEST_NATIVE_FIXTURE for native CLI calls")
    def test_native_private_copilot_approval_and_revocation(self):
        code = Path(__file__).with_name("copilot_device_fixture.py").read_bytes()
        result = subprocess.run([*DOCKER, "run", "--rm", "-i", "--network", "none",
                                 "--add-host", "github.com:127.0.0.1", "--add-host", "api.github.com:127.0.0.1",
                                 "--add-host", "api.githubcopilot.com:127.0.0.1", "--entrypoint", "/usr/bin/python3",
                                 os.environ["STUDIO_TEST_JOB_IMAGE"], "-"],
                                input=code, capture_output=True, timeout=70)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIn(b"confirmed HTTP 401", result.stdout)
