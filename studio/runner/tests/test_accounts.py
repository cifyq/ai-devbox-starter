from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from http.server import ThreadingHTTPServer
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import account_login
from accounts import FORGOTTEN_SECONDS, START_ADMISSION_SECONDS, Accounts
from broker import Broker, DOCKER, Handler, docker
from common import DEVICE_URLS, JobError, connection, device_grant, json_line


def device_request(provider):
    return {"projectId": str(uuid.uuid4()), "connectionId": str(uuid.uuid4()), "provider": provider}


def grant_for(request):
    return {"id": request["connectionId"], "secret": request["connectionId"], "scope": "personal", "endpoint": None,
            "authMode": "device", "provider": request["provider"], "name": request["provider"]}


class AccountValidation(unittest.TestCase):
    def test_forget_acknowledged_before_delayed_http_start_never_creates_a_login(self):
        old = device_request("codex")
        fresh = {**old, "connectionId": str(uuid.uuid4())}
        volumes = set()
        entered, release, helper = threading.Event(), threading.Event(), threading.Event()

        def docker_fixture(*args, check=True):
            if args[:2] == ("volume", "inspect"):
                created = args[-1] in volumes
                return subprocess.CompletedProcess(args, int(not created), json_line(accounts.labels("codex")) if created else b"")
            if args[:2] == ("volume", "create"):
                volumes.add(args[-1])
                return subprocess.CompletedProcess(args, 0, b"")
            raise AssertionError(f"Unexpected Docker request {args[0:2]}")

        accounts = Accounts(docker_fixture, DOCKER, "fixture", "test-canceled-start")
        old_key = accounts.key(old["projectId"], old["connectionId"], old["provider"])
        fresh_key = accounts.key(fresh["projectId"], fresh["connectionId"], fresh["provider"])
        original = accounts.request

        def delayed(operation, payload, **kwargs):
            if operation == "start" and payload == old:
                entered.set()
                if not release.wait(5):
                    raise AssertionError("The test did not release the delayed start.")
            return original(operation, payload, **kwargs)

        def login(key, *_args):
            self.assertEqual(key, fresh_key)
            helper.set()

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.broker = SimpleNamespace(accounts=accounts, authorize=lambda header: header == "Bearer fixture")
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()

            def call(operation, payload):
                request = Request(f"http://127.0.0.1:{server.server_port}/accounts/{operation}", data=json_line(payload),
                                  headers={"Authorization": "Bearer fixture", "Content-Type": "application/json"})
                with urlopen(request, timeout=5) as response:
                    return response.code, json.load(response)

            try:
                with (patch.object(accounts, "request", side_effect=delayed),
                      patch.object(accounts, "login", side_effect=login) as launched,
                      ThreadPoolExecutor(max_workers=1) as pool):
                    pending = pool.submit(call, "start", old)
                    try:
                        self.assertTrue(entered.wait(5))
                        self.assertEqual(call("forget", old), (200, {"status": "expired"}))
                    finally:
                        release.set()
                    self.assertEqual(pending.result(timeout=5), (200, {"status": "expired"}))
                    self.assertEqual(call("status", old), (200, {"status": "expired"}))
                    self.assertEqual(volumes, set())
                    self.assertNotIn(old_key, accounts.attempts)
                    launched.assert_not_called()
                    self.assertEqual(call("start", fresh), (200, {"status": "pending"}))
                    self.assertTrue(helper.wait(5))
                    self.assertEqual(volumes, {accounts.volume(fresh_key)})
                    launched.assert_called_once()
            finally:
                release.set()
                server.shutdown()
                worker.join()

    def test_cancellations_keep_live_entries_when_full_and_expire_safely(self):
        request = device_request("codex")
        another = {**request, "connectionId": str(uuid.uuid4())}
        accounts = Accounts(lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, b""), DOCKER, "fixture", "bounded")
        with patch("accounts.FORGOTTEN_LIMIT", 1), patch("accounts.time.monotonic", return_value=100) as clock:
            self.assertEqual(accounts.request("forget", request), {"status": "expired"})
            clock.return_value = 100 + FORGOTTEN_SECONDS - 1
            with self.assertRaisesRegex(JobError, "canceled sign-in limit"):
                accounts.request("forget", another)
            self.assertEqual(accounts.request("start", request), {"status": "expired"})
            clock.return_value = 100 + FORGOTTEN_SECONDS
            self.assertEqual(accounts.request("forget", another), {"status": "expired"})
            self.assertEqual(len(accounts.forgotten), 1)
            self.assertEqual(accounts.request("status", request), {"status": "expired"})
            self.assertEqual(accounts.request("start", request, received_at=clock.return_value - START_ADMISSION_SECONDS),
                             {"status": "expired"})

    def test_device_grant_requires_matching_personal_reference(self):
        grant = grant_for(device_request("codex"))
        self.assertEqual(device_grant(grant), grant["id"])
        self.assertEqual(connection([grant], "codex", {"codex"}), grant)
        self.assertIsNone(device_grant({**grant, "authMode": "key"}))
        for invalid in (
            {**grant, "id": "../../outside"},
            {**grant, "secret": "raw-api-credential"},
            {**grant, "scope": "project"},
            {**grant, "endpoint": "https://api.example"},
            {**grant, "provider": "claude"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(JobError):
                device_grant(invalid)

    def test_only_exact_provider_url_can_leave_login_process(self):
        actual = account_login.device_prompt("codex", DEVICE_URLS["codex"], "DEMO-2468")
        self.assertEqual(actual, {"status": "pending", "verificationUrl": DEVICE_URLS["codex"], "userCode": "DEMO-2468"})
        for url in ("https://auth.openai.com/codex/device?extra=yes", DEVICE_URLS["copilot"], "https://example.test/device"):
            with self.subTest(url=url), self.assertRaises(JobError):
                account_login.device_prompt("codex", url, "DEMO-2468")
        with self.assertRaises(JobError):
            account_login.device_prompt("copilot", DEVICE_URLS["copilot"], "raw OAuth token")

    def test_codex_completes_only_matching_supported_personal_login(self):
        start = [
            {"id": 1, "result": {}},
            {"id": 2, "result": {"type": "chatgptDeviceCode", "loginId": "correct", "verificationUrl": DEVICE_URLS["codex"], "userCode": "DEMO-2468"}},
            {"method": "account/login/completed", "params": {"loginId": "other", "success": False}},
            {"method": "account/login/completed", "params": {"loginId": "correct", "success": True}},
        ]
        for plan in ("plus", "enterprise"):
            with self.subTest(plan=plan), tempfile.TemporaryDirectory() as directory:
                class Process:
                    stdin = io.BytesIO()

                process = Process()
                incoming = [*start, {"id": 3, "result": {"account": {"type": "chatgpt", "planType": plan}}}]
                with (patch.object(account_login, "login_process", return_value=nullcontext(process)),
                      patch.object(account_login, "records", return_value=(json_line(line) for line in incoming)),
                      patch.object(account_login, "report") as report):
                    if plan == "plus":
                        self.assertEqual(account_login.codex_login(Path(directory), {}, time.monotonic() + 1).name, "auth.json")
                    else:
                        with self.assertRaisesRegex(JobError, "personal Studio"):
                            account_login.codex_login(Path(directory), {}, time.monotonic() + 1)
                    report.assert_called_once_with({"status": "pending", "verificationUrl": DEVICE_URLS["codex"], "userCode": "DEMO-2468"})
                    sent = [json.loads(line) for line in process.stdin.getvalue().splitlines()]
                    self.assertEqual([message["method"] for message in sent],
                                     ["initialize", "initialized", "account/login/start", "account/read"])

    def test_helper_rejects_incomplete_credential_and_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "auth.json").write_text('{"tokens":{"access_token":"fixture-token"}}')
            with self.assertRaises(FileNotFoundError):
                account_login.verified_credential("codex", base)
            (base / ".studio-linked").write_text("codex")
            self.assertEqual(account_login.verified_credential("codex", base)[1]["tokens"]["access_token"], "fixture-token")
            (base / "auth.json").rename(base / "real.json")
            (base / "auth.json").symlink_to(base / "real.json")
            with self.assertRaises(JobError):
                account_login.verified_credential("codex", base)

    def test_a_session_cannot_leave_links_extra_files_or_another_identity_in_the_account(self):
        credential = '{"tokens":{"access_token":"t","account_id":"acct-1"}}'
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "auth.json").write_text(credential)
            (base / ".studio-linked").write_text("codex")
            (base / "auth.json.lock").write_text("")
            _, original = account_login.verified_credential("codex", base)
            identity = account_login.account_identity("codex", original)
            (base / "auth.json").write_text(credential.replace("t\"", "refreshed\""))
            _, refreshed = account_login.verified_credential("codex", base)
            self.assertEqual(identity, account_login.account_identity("codex", refreshed))
            (base / "auth.json").write_text(credential.replace("acct-1", "acct-2"))
            self.assertNotEqual(identity, account_login.account_identity("codex", account_login.verified_credential("codex", base)[1]))
            (base / "tmpabc").write_text("interrupted write")
            account_login.verified_credential("codex", base)
            for name, make in (("auth.lock", lambda path: path.symlink_to("/run/studio-account/auth.json")),
                               ("dir", lambda path: path.mkdir()), ("pipe", os.mkfifo)):
                with self.subTest(name=name):
                    make(base / name)
                    with self.assertRaises(JobError):
                        account_login.verified_credential("codex", base)
                    (base / name).unlink() if name != "dir" else (base / name).rmdir()

    def test_helper_reports_tampering_as_failed_and_other_storage_errors_as_error(self):
        for code, status in ((errno.ELOOP, "failed"), (errno.ENOENT, "failed"), (errno.EIO, "error"), (errno.EMFILE, "error")):
            with self.subTest(code=code), patch.object(account_login, "verified_credential", side_effect=OSError(code, "x")), \
                    patch.object(account_login, "report") as report, patch.object(sys, "argv", ["login", "verify", "codex"]):
                account_login.main()
                report.assert_called_once_with({"status": status})


@unittest.skipUnless(os.environ.get("STUDIO_TEST_JOB_IMAGE"), "set STUDIO_TEST_JOB_IMAGE for the Docker smoke")
class AccountStorage(unittest.TestCase):
    def setUp(self):
        self.image = os.environ["STUDIO_TEST_JOB_IMAGE"]
        self.namespace = "device-fixture-" + uuid.uuid4().hex[:18]
        self.accounts = Accounts(docker, DOCKER, self.image, self.namespace)
        self.request = device_request("codex")
        self.key = self.accounts.key(self.request["projectId"], self.request["connectionId"], "codex")
        self.volume = self.accounts.volume(self.key)

    def create_volume(self, key, *, linked):
        labels = [part for label, value in self.accounts.labels("codex").items() for part in ("--label", f"{label}={value}")]
        volume = self.accounts.volume(key)
        docker("volume", "create", "--driver", "local", *labels, volume)
        self.addCleanup(docker, "volume", "rm", volume, check=False)
        code = ('from pathlib import Path; d=Path("/run/studio-account");'
                'd.joinpath("auth.json").write_text(\'{"tokens": {"access_token": "fixture-token"}}\');')
        if linked:
            code += 'd.joinpath(".studio-linked").write_text("codex")'
        docker("run", "--rm", "--read-only", "--network", "none",
               "--mount", f"type=volume,source={volume},target=/run/studio-account",
               "--entrypoint", "/usr/bin/python3", self.image, "-c", code)

    def test_valid_login_survives_broker_restart_and_incomplete_volume_does_not(self):
        self.create_volume(self.key, linked=True)
        incomplete_key = self.accounts.key(self.request["projectId"], str(uuid.uuid4()), "codex")
        self.create_volume(incomplete_key, linked=False)
        restarted = Accounts(docker, DOCKER, self.image, self.namespace)
        restarted.reconcile()
        self.assertEqual(restarted.request("status", self.request), {"status": "connected"})
        self.assertFalse(restarted.owned(incomplete_key, "codex"))
        account = grant_for(self.request)
        self.assertEqual(restarted.job_mount(self.request["projectId"], account),
                         f"type=volume,source={self.volume},target=/run/studio-auth/{account['id']}")
        with self.assertRaisesRegex(JobError, "Reconnect"):
            restarted.job_mount(str(uuid.uuid4()), account)
        self.assertEqual(restarted.request("forget", self.request), {"status": "expired"})
        self.assertFalse(restarted.owned(self.key, "codex"))

    def test_only_selected_native_job_receives_device_mount(self):
        self.create_volume(self.key, linked=True)
        env = {"STUDIO_JOB_IMAGE": self.image, "STUDIO_RUNNER_TOKEN": "device-fixture-" + "r" * 35,
               "STUDIO_JOB_NAMESPACE": self.namespace}
        with patch.dict(os.environ, env):
            broker = Broker()

        request = {"projectId": self.request["projectId"], "runId": "test-device-binding",
                   "source": {"kind": "local", "location": "approved"}, "connections": [grant_for(self.request)],
                   "node": {"id": "implementation", "type": "coder", "config": {"agent": "codex", "connection": "codex"}}}
        result = {"status": "succeeded", "output": {}}
        with patch.object(broker, "ensure_source", return_value=None), patch.object(broker, "job", return_value=result) as job:
            broker.execute(request)
            self.assertIn(self.volume, job.call_args.kwargs["account_mount"])
            request["node"] = {"id": "checks", "type": "test", "config": {}}
            broker.execute(request)
            self.assertIsNone(job.call_args.kwargs["account_mount"])
            self.assertEqual(job.call_args.args[0]["connections"], [])

    def test_codex_only_council_mounts_only_the_selected_personal_account(self):
        self.create_volume(self.key, linked=True)
        env = {"STUDIO_JOB_IMAGE": self.image, "STUDIO_RUNNER_TOKEN": "device-fixture-" + "r" * 35,
               "STUDIO_JOB_NAMESPACE": self.namespace}
        with patch.dict(os.environ, env):
            broker = Broker()
        codex = dict(grant_for(self.request), name="personal-advisor")
        claude = {"name": "claude", "provider": "claude", "secret": "fixture-claude-token"}
        request = {"projectId": self.request["projectId"], "runId": "test-device-council",
                   "source": {"kind": "local", "location": "approved"}, "connections": [codex, claude],
                   "node": {"id": "advice", "type": "council", "config": {
                       "mode": "codex-only", "connections": {"codex": codex["name"], "claude": claude["name"]}}}}
        result = {"status": "succeeded", "output": {}}
        with patch.object(broker, "ensure_source", return_value=None), patch.object(broker, "job", return_value=result) as job:
            self.assertEqual(broker.execute(request), result)
            self.assertIn(self.volume, job.call_args.kwargs["account_mount"])
            grant, = job.call_args.args[0]["connections"]
            self.assertEqual(grant, dict(codex, version=broker.grant_version(codex)))
            self.assertNotIn(claude["secret"], json.dumps(job.call_args.args[0]))

    def test_bundled_codex_preserves_the_link_chain_when_committing_credentials(self):
        script = """
import json
import os
from pathlib import Path
import subprocess
import tempfile

with tempfile.TemporaryDirectory() as directory:
    base = Path(directory)
    grant, home, execution = (base / name for name in ("grant", "home", "execution"))
    for path in (grant, home, execution):
        path.mkdir()
    target = grant / "auth.json"
    target.write_text('{"OPENAI_API_KEY":"fixture-old","auth_mode":"apikey"}')
    previous_inode = target.stat().st_ino
    (home / "auth.json").symlink_to(target)
    (execution / "auth.json").symlink_to(home / "auth.json")
    result = subprocess.run(["codex", "login", "--with-api-key"], input=b"fixture-updated\\n",
                            env=dict(os.environ, CODEX_HOME=str(execution)), cwd=base, capture_output=True, timeout=10)
    assert result.returncode == 0
    assert target.stat().st_ino != previous_inode
    assert json.loads(target.read_bytes())["OPENAI_API_KEY"] == "fixture-updated"
    assert (home / "auth.json").is_symlink() and (execution / "auth.json").is_symlink()
"""
        result = subprocess.run([*DOCKER, "run", "--rm", "--network", "none",
                                 "--entrypoint", "/usr/bin/python3", self.image, "-c", script],
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode())


if __name__ == "__main__":
    unittest.main()
