import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import broker
from broker import Broker, JobCancelled, agent_hosts, docker_version_allows_internal_networks, job_arguments
from common import JobError, outcome

MODEL = "sk-model-credential-0123456789"
GITHUB = "ghp_repository_secret_0123456789"
RESULT = {"version": 1, "base": "a" * 40, "patch": "diff --git a/x b/x\n", "report": "{}", "exit": {"code": 0, "timedOut": False},
          "usage": {}, "transcriptTail": ""}


class Docker:
    def __init__(self):
        self.calls = []
        self.version = b"27.0.1\n"
        self.importer = 0

    def __call__(self, *args, check=True, timeout=30):
        self.calls.append(args)
        listing = b"abcdef0123456789\n" if args[:2] in (("container", "ls"), ("network", "ls")) else b"sha256:" + b"0" * 64
        if args[0] == "version":
            listing = self.version
        code = self.importer if args[0] == "run" else 0
        return subprocess.CompletedProcess(args, code, listing, b"")


class AgentCoder(unittest.TestCase):
    def setUp(self):
        self.docker = Docker()
        with patch.dict(os.environ, {"STUDIO_RUNNER_TOKEN": "x" * 32, "STUDIO_JOB_IMAGE": "fixture", "STUDIO_SERVICES": "",
                                     "STUDIO_HTTP_TARGETS": "https://gateway.example"}, clear=True):
            with patch("broker.docker", self.docker):
                self.broker = Broker()
        self.docker.calls.clear()
        self.jobs = []
        self.request = {
            "projectId": str(uuid.uuid4()), "runId": str(uuid.uuid4()), "source": {"kind": "empty", "location": ""},
            "node": {"id": "coder", "type": "coder", "config": {"agent": "codex", "execution": "agent", "prompt": "do it"}},
            "connections": [{"id": "a", "name": "model", "provider": "codex", "secret": MODEL, "endpoint": None, "authMode": "key", "scope": "project"},
                            {"id": "b", "name": "git", "provider": "github", "secret": GITHUB, "endpoint": None, "authMode": "key", "scope": "project"}],
        }

    def execute(self, request=None, session_error=None):
        def job(payload, **kwargs):
            self.jobs.append((payload, kwargs))
            if kwargs.get("agent_seconds") is not None and session_error:
                raise session_error
            if kwargs.get("agent_seconds") is not None:
                return outcome("succeeded", "ok", agentResult=RESULT)
            return outcome("succeeded", "imported")
        with patch("broker.docker", self.docker), patch.object(Broker, "job", side_effect=job), \
                patch.object(Broker, "run_volume_exists", return_value=True):
            return self.broker.execute(request or self.request)

    def names(self, *prefix):
        return [call for call in self.docker.calls if call[:len(prefix)] == prefix]

    def test_the_session_container_gets_only_the_model_credential_and_a_read_only_state(self):
        result = self.execute()
        self.assertEqual("succeeded", result["status"])
        (session, options), (importer, import_options) = self.jobs
        self.assertEqual(MODEL, session["connection"]["secret"])
        self.assertNotIn(GITHUB, json.dumps(session))
        self.assertNotIn("connections", session["task"])
        self.assertFalse(options["writable"])
        self.assertTrue(options["network"].startswith("studio-agent-"))
        self.assertEqual(900, options["agent_seconds"])
        # The importer is the ordinary coder job: writable state, no network, and it receives the untrusted result.
        self.assertEqual(RESULT, importer["agentResult"])
        self.assertEqual((True, "none"), (import_options["writable"], import_options["network"]))
        self.assertIsNone(import_options.get("agent_seconds"))

    def test_session_container_arguments_are_confined(self):
        args = job_arguments("job", "ns", "studio-agent-1", volume="vol", writable=False, agent=True)
        text = " ".join(args)
        self.assertIn("type=volume,source=vol,target=/state,readonly", args)
        self.assertEqual("studio-agent-1", args[args.index("--network") + 1])
        for fragment in ("--cap-drop ALL", "--security-opt no-new-privileges", "--read-only", "--pids-limit 512", "--memory 4g",
                         "size=4g", "--entrypoint /usr/bin/python3", "--label devbox.studio.agent=true"):
            self.assertIn(fragment, text)
        self.assertNotIn("--env", args)
        self.assertNotIn("-e", args)
        ordinary = job_arguments("job", "ns", "bridge", volume="vol", writable=True)
        self.assertNotIn("devbox.studio.agent=true", ordinary)
        self.assertIn("type=volume,source=vol,target=/state", ordinary)

    def test_the_sidecar_is_the_only_route_out_and_allows_only_the_provider_hosts(self):
        self.execute()
        create_network, = self.names("network", "create")
        self.assertIn("--internal", create_network)
        sidecar = next(call for call in self.names("create") if "studio-egress-" in " ".join(call))
        for host in ("api.openai.com", "chatgpt.com", "auth.openai.com"):
            self.assertIn(host, sidecar)
        self.assertNotIn("api.anthropic.com", sidecar)
        self.assertEqual("bridge", sidecar[sidecar.index("--network") + 1])
        connect, = self.names("network", "connect")
        self.assertEqual(("--alias", "egress"), connect[2:4])

    def test_resources_are_removed_after_success_and_after_failure(self):
        for error in (None, JobError("boom"), JobCancelled()):
            with self.subTest(error=error):
                self.docker.calls.clear()
                try:
                    self.execute(session_error=error)
                except (JobError, JobCancelled):
                    pass
                created = self.names("network", "create")[0][-1]
                self.assertIn(("network", "rm", created), self.docker.calls)
                sidecar = next(call[call.index("--name") + 1] for call in self.names("create") if "--name" in call)
                self.assertIn(("container", "rm", "--force", sidecar), self.docker.calls)

    def test_startup_prunes_labelled_containers_and_networks(self):
        self.docker.calls.clear()
        with patch("broker.docker", self.docker):
            self.broker.reconcile()
        listing = [call for call in self.docker.calls if "label=devbox.studio.agent=true" in call]
        self.assertEqual({("container", "ls"), ("network", "ls")}, {call[:2] for call in listing})
        self.assertIn(("container", "rm", "--force", "abcdef0123456789"), self.docker.calls)
        self.assertIn(("network", "rm", "abcdef0123456789"), self.docker.calls)

    def test_endpoint_connections_are_confined_to_their_own_host(self):
        origins = {"https://gateway.example"}
        self.assertEqual(["gateway.example!private"], agent_hosts("codex", {"endpoint": "https://gateway.example/v1"}, origins))
        self.assertEqual(["api.anthropic.com"], agent_hosts("claude", {"endpoint": None}, origins))
        with self.assertRaises(JobError):
            agent_hosts("codex", {"endpoint": "https://other.example"}, origins)

    def test_ipv6_endpoint_hosts_are_bracketed(self):
        hosts = agent_hosts("codex", {"endpoint": "https://[fd00::5]:8443/v1"}, {"https://[fd00::5]:8443"})
        self.assertEqual(["[fd00::5]:8443!private"], hosts)

    def test_docker_versions_without_the_internal_network_fix_are_refused(self):
        for version, allowed in (("26.0.0", True), ("27.3.1+ds1", True), ("25.0.4", True), ("25.0.3", False), ("25.1.0", True),
                                 ("24.0.9", False), ("23.0.11", True), ("23.0.10", False), ("26.0.0-rc1", False),
                                 ("20.10.24", False), ("", False), ("garbage", False)):
            self.assertEqual(allowed, docker_version_allows_internal_networks(version), version)

    def test_agent_mode_is_refused_on_an_old_docker_or_before_the_importer_exists(self):
        for attribute, value, message in (("version", b"24.0.9", "CVE-2024-29018"), ("importer", 3, "cannot import")):
            with self.subTest(attribute=attribute):
                self.docker = Docker()
                setattr(self.docker, attribute, value)
                self.jobs.clear()
                with self.assertRaisesRegex(JobError, message):
                    self.execute()
                self.assertEqual([], self.jobs)
                self.assertEqual([], self.names("network", "create"))

    def test_a_device_account_changed_by_the_session_is_dropped_and_the_step_fails(self):
        grant = {"id": str(uuid.uuid4()), "name": "me", "provider": "codex", "authMode": "device", "scope": "personal",
                 "endpoint": None}
        grant["secret"] = grant["id"]
        request = dict(self.request, connections=[grant])
        accounts = self.broker.accounts
        for after, invalidated in (("same", False), ("other", True)):
            with self.subTest(after=after), \
                    patch.object(accounts, "job_mount", return_value="type=volume,source=a,target=/run/studio-auth/x"), \
                    patch.object(accounts, "inspect", side_effect=[(True, "same"), (True, after)]), \
                    patch.object(accounts, "invalidate") as invalidate:
                self.jobs.clear()
                result = self.execute(request)
                self.assertEqual(invalidated, invalidate.called)
                self.assertEqual("failed" if invalidated else "succeeded", result["status"])
                self.assertEqual(1 if invalidated else 2, len(self.jobs))
                if invalidated:
                    self.assertEqual("agent_failed", result["output"]["errorCode"])
                else:
                    # The importer reads the same account, read-only (AR-1).
                    self.assertEqual("type=volume,source=a,target=/run/studio-auth/x,readonly",
                                     self.jobs[1][1]["account_mount"])

    def test_a_failed_inspection_after_the_session_leaves_the_account_in_place(self):
        grant = {"id": str(uuid.uuid4()), "name": "me", "provider": "codex", "authMode": "device", "scope": "personal",
                 "endpoint": None}
        grant["secret"] = grant["id"]
        accounts = self.broker.accounts
        for outcome_ in (JobError("helper failed"), subprocess.SubprocessError(), (False, None)):
            with self.subTest(outcome=outcome_), \
                    patch.object(accounts, "job_mount", return_value="type=volume,source=a,target=/run/studio-auth/x"), \
                    patch.object(accounts, "inspect", side_effect=[(True, "same"), outcome_]), \
                    patch.object(accounts, "invalidate") as invalidate:
                self.jobs.clear()
                result = self.execute(dict(self.request, connections=[grant]))
                self.assertEqual("agent_failed", result["output"]["errorCode"])
                # Only a positive finding (credential gone or unreadable) removes the owner's tokens.
                self.assertEqual(outcome_ == (False, None), invalidate.called)

    def test_the_pre_session_identity_comes_from_the_mount_check(self):
        accounts = self.broker.accounts
        grant = {"id": str(uuid.uuid4()), "name": "me", "provider": "codex", "authMode": "device", "scope": "personal",
                 "endpoint": None}
        grant["secret"] = grant["id"]
        key = accounts.key(self.request["projectId"], grant["id"], "codex")
        with patch.object(accounts, "inspect", side_effect=[(True, "same"), (True, "same")]) as inspect:
            accounts.owned = lambda *_: True
            accounts.job_mount(self.request["projectId"], grant)
            self.assertEqual("same", accounts.identities[key])
            self.assertEqual(1, inspect.call_count)

    def test_agent_execution_rejects_profiles_unsupported_clis_and_out_of_range_limits(self):
        for config in ({"agent": "copilot", "execution": "agent", "prompt": "p"},
                       {"agent": "codex", "execution": "agent", "prompt": "p", "profile": "p"},
                       {"agent": "codex", "execution": "agent", "prompt": "p", "agentLimits": {"timeoutSeconds": 5}}):
            with self.subTest(config=config), self.assertRaises(JobError):
                request = dict(self.request, node={"id": "coder", "type": "coder", "config": config})
                self.execute(request)


class PackageRestore(unittest.TestCase):
    def broker(self, registries=None):
        env = {"STUDIO_RUNNER_TOKEN": "x" * 32, "STUDIO_JOB_IMAGE": "fixture", "STUDIO_SERVICES": ""}
        if registries is not None:
            env["STUDIO_PACKAGE_REGISTRIES"] = registries
        with patch.dict(os.environ, env, clear=True), patch("broker.docker", Docker()):
            return Broker()

    def setUp(self):
        self.docker = Docker()
        self.broker_ = self.broker()
        self.jobs = []
        self.request = {"projectId": str(uuid.uuid4()), "runId": str(uuid.uuid4()), "source": {"kind": "empty", "location": ""},
                        "node": {"id": "test", "type": "test", "config": {"recipe": "project"}}, "connections": []}
        self.restore = outcome("succeeded", "Restored", [{"type": "logs", "name": "package-restore.log", "content": "log"}],
                               snapshot="a" * 40, packageRestore={"status": "restored", "packages": 2})

    def execute(self, restore=None, broker=None, restore_error=None):
        def job(payload, **kwargs):
            self.jobs.append((payload, kwargs))
            if payload.get("operation") == "restore_packages":
                if restore_error:
                    raise restore_error
                return restore or self.restore
            if payload.get("operation") == "record_test":
                return outcome("succeeded", "recorded")
            return outcome("succeeded", "tested", snapshot="a" * 40)
        broker = broker or self.broker_
        with patch("broker.docker", self.docker), patch.object(Broker, "job", side_effect=job), \
                patch.object(Broker, "run_volume_exists", return_value=True), \
                patch.object(Broker, "package_volume_exists", return_value=False):
            return broker.execute(self.request)

    def test_restore_is_fenced_then_the_tests_run_offline_on_a_read_only_cache(self):
        result = self.execute()
        restore, test, record = self.jobs
        package = self.broker_.package_volume_name(self.request["projectId"], self.request["runId"])
        self.assertEqual(["nuget"], restore[0]["registries"])
        self.assertEqual([], restore[0]["connections"])
        self.assertTrue(restore[1]["network"].startswith("studio-agent-"))
        self.assertEqual((False, package, True), (restore[1]["writable"], restore[1]["package_volume"], restore[1]["package_writable"]))
        create, = self.names("volume", "create")
        self.assertIn("devbox.studio.packages=true", create)
        sidecar = next(call for call in self.names("create") if "studio-egress-" in " ".join(call))
        self.assertEqual(["api.nuget.org", "globalcdn.nuget.org"],
                         [sidecar[index + 1] for index, item in enumerate(sidecar) if item == "--allow"])
        self.assertTrue(test[0]["packageCache"])
        self.assertEqual(("none", package, False), (test[1]["network"], test[1]["package_volume"], test[1].get("package_writable", False)))
        self.assertEqual("record_test", record[0]["operation"])
        self.assertEqual({"status": "restored", "packages": 2, "testsOffline": True}, result["output"]["packageRestore"])
        self.assertEqual(["package-restore.log"], [item["name"] for item in result["output"]["artifacts"]])
        self.assertIn(("container", "rm", "--force", sidecar[sidecar.index("--name") + 1]), self.docker.calls)

    def names(self, *prefix):
        return [call for call in self.docker.calls if call[:len(prefix)] == prefix]

    def test_sidecar_and_network_are_removed_when_the_restore_job_raises(self):
        with self.assertRaises(JobError):
            self.execute(restore_error=JobError("boom"))
        network = self.names("network", "create")[0][-1]
        self.assertIn(("network", "rm", network), self.docker.calls)
        self.assertEqual(1, len(self.jobs))

    def test_a_failed_restore_skips_the_test_job_but_records_the_snapshot(self):
        failed = outcome("failed", "NuGet restore failed", snapshot="a" * 40, errorCode="package_restore_failed", exitCode=1,
                         packageRestore={"status": "failed"})
        result = self.execute(failed)
        self.assertEqual(["restore_packages", "record_test"], [payload["operation"] for payload, _ in self.jobs])
        self.assertEqual(("failed", "package_restore_failed"), (result["status"], result["output"]["errorCode"]))

    def test_weatherforecast_restores_too_but_its_tests_are_not_offline(self):
        self.request["node"]["config"] = {"recipe": "weatherforecast"}
        supplements = []
        with patch.object(Broker, "supplement_weatherforecast",
                          side_effect=lambda baseline, *args: supplements.append(args) or baseline):
            result = self.execute()
        package = self.broker_.package_volume_name(self.request["projectId"], self.request["runId"])
        self.assertEqual(package, self.jobs[1][1]["package_volume"])
        self.assertEqual("bridge", self.jobs[1][1]["network"])
        self.assertEqual(package, supplements[0][-1])
        self.assertFalse(result["output"]["packageRestore"]["testsOffline"])

    def test_a_skipped_restore_mounts_nothing(self):
        skipped = outcome("succeeded", "none", snapshot="a" * 40, packageRestore={"status": "skipped"})
        result = self.execute(skipped)
        test = self.jobs[1]
        self.assertNotIn("packageCache", test[0])
        self.assertIsNone(test[1]["package_volume"])
        self.assertEqual("skipped", result["output"]["packageRestore"]["status"])
        self.assertEqual([], result["output"]["artifacts"])

    def test_disabled_registries_restore_nothing_and_leave_the_agent_allowlist_alone(self):
        off = self.broker("")
        self.execute(broker=off)
        self.assertEqual(["test", "record_test"], [payload.get("operation", "test") for payload, _ in self.jobs])
        self.assertEqual({None}, {kwargs.get("package_volume") for _, kwargs in self.jobs})
        self.assertEqual([], self.names("volume", "create"))
        self.assertEqual((), off.registries)

    def test_the_agent_sidecar_allows_the_registries_only_when_enabled(self):
        for registries, expected in (("nuget", ["api.nuget.org", "globalcdn.nuget.org"]), ("", [])):
            with self.subTest(registries=registries):
                broker = self.broker(registries)
                self.docker.calls.clear()
                with patch("broker.docker", self.docker), patch.object(Broker, "job", return_value=outcome("failed", "x")), \
                        patch.object(Broker, "run_volume_exists", return_value=True):
                    broker.execute({"projectId": str(uuid.uuid4()), "runId": str(uuid.uuid4()), "source": {"kind": "empty", "location": ""},
                                    "node": {"id": "coder", "type": "coder", "config": {"agent": "codex", "execution": "agent", "prompt": "p"}},
                                    "connections": [{"id": "a", "name": "model", "provider": "codex", "secret": MODEL, "endpoint": None,
                                                     "authMode": "key", "scope": "project"}]})
                sidecar = next(call for call in self.names("create") if "studio-egress-" in " ".join(call))
                allowed = [sidecar[index + 1] for index, item in enumerate(sidecar) if item == "--allow"]
                self.assertEqual(["api.openai.com", "chatgpt.com", "auth.openai.com"] + expected, allowed)

    def test_release_removes_the_package_volumes_of_all_three_storage_runs(self):
        project, run = str(uuid.uuid4()), str(uuid.uuid4())
        labels = {"devbox.studio.run": "true", "devbox.studio.packages": "true", "devbox.studio.deployment": self.broker_.namespace}
        existing = subprocess.CompletedProcess([], 0, json.dumps(labels).encode(), b"")
        with patch("broker.docker", return_value=existing) as runtime:
            self.broker_.release_run_volumes({"projectId": project, "runId": run})
        removed = [call.args[2] for call in runtime.call_args_list if call.args[:2] == ("volume", "rm")]
        runs = (run, Broker.staging_storage_run(run, 1), Broker.staging_storage_run(run, 2))
        self.assertEqual({self.broker_.package_volume_name(project, item) for item in runs}
                         | {self.broker_.volume_name(project, item) for item in runs}, set(removed))
        off = self.broker("")
        with patch("broker.docker", return_value=existing) as runtime:
            off.release_run_volumes({"projectId": project, "runId": run})
        # Turning the feature off later must not orphan the package volumes.
        self.assertEqual({off.volume_name(project, item) for item in runs} | {off.package_volume_name(project, item) for item in runs},
                         {call.args[2] for call in runtime.call_args_list if call.args[:2] == ("volume", "rm")})
        foreign = subprocess.CompletedProcess([], 0, json.dumps(dict(labels, **{"devbox.studio.deployment": "other"})).encode(), b"")
        with patch("broker.docker", return_value=foreign), self.assertRaisesRegex(JobError, "does not belong"):
            self.broker_.release_run_volumes({"projectId": project, "runId": run})

    def test_package_mounts_are_read_write_only_for_restore(self):
        for writable, suffix in ((True, ""), (False, ",readonly")):
            args = job_arguments("job", "ns", "none", volume="vol", package_volume="pkg", package_writable=writable)
            self.assertIn(f"type=volume,source=pkg,target=/packages{suffix}", args)
        self.assertFalse([item for item in job_arguments("job", "ns", "none", volume="vol") if "/packages" in item])


if __name__ == "__main__":
    unittest.main()
