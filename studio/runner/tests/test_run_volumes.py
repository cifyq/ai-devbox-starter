from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker, Handler, docker
from common import JobError


class CapturedCheckout(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, {"STUDIO_RUNNER_TOKEN": "x" * 32, "STUDIO_JOB_IMAGE": "fixture"}, clear=True):
            with patch("broker.docker", return_value=subprocess.CompletedProcess([], 0, b"sha256:" + b"0" * 64, b"")):
                self.broker = Broker()
        self.request = {
            "projectId": str(uuid.uuid4()), "runId": str(uuid.uuid4()), "reuseLocalSource": True,
            "source": {"kind": "local", "location": "fixture"}, "node": {"id": "test", "type": "test"},
        }

    def test_missing_captured_local_checkout_is_never_recreated(self):
        volume = self.broker.volume_name(self.request["projectId"], self.request["runId"])
        missing = subprocess.CompletedProcess([], 1, b"", f"get {volume}: no such volume".encode())
        with patch("broker.docker", return_value=missing) as runtime:
            result = self.broker.execute(self.request)
        self.assertEqual("failed", result["status"])
        self.assertIn("captured local checkout is unavailable", result["output"]["summary"])
        self.assertEqual(1, runtime.call_count)
        self.assertEqual(("volume", "inspect"), runtime.call_args.args[:2])
        with self.assertRaisesRegex(JobError, "requires a local project source"):
            self.broker.execute(dict(self.request, source={"kind": "empty", "location": ""}))

    def test_captured_checkout_uses_the_same_managed_volume(self):
        labels = {"devbox.studio.run": "true", "devbox.studio.deployment": self.broker.namespace}
        existing = subprocess.CompletedProcess([], 0, json.dumps(labels).encode(), b"")
        outcome = {"status": "succeeded", "output": {}}
        with patch("broker.docker", return_value=existing) as runtime, patch.object(self.broker, "job", return_value=outcome) as job:
            self.assertEqual(outcome, self.broker.execute(self.request))
        self.assertEqual(1, runtime.call_count)
        self.assertEqual(self.broker.volume_name(self.request["projectId"], self.request["runId"]), job.call_args.kwargs["volume"])

    def test_daemon_failure_does_not_permit_creating_a_checkout(self):
        request = {key: value for key, value in self.request.items() if key != "reuseLocalSource"}
        with patch("broker.docker", return_value=subprocess.CompletedProcess([], 1, b"", b"Daemon unavailable")) as runtime:
            with self.assertRaises(subprocess.CalledProcessError):
                self.broker.execute(request)
        self.assertEqual(1, runtime.call_count)

    def test_retained_role_retry_uses_existing_volume_only(self):
        snapshot = "a" * 40
        labels = {"devbox.studio.run": "true", "devbox.studio.deployment": self.broker.namespace}
        existing = subprocess.CompletedProcess([], 0, json.dumps(labels).encode(), b"")
        for source in (
            {"kind": "git", "location": "https://github.com/fixture/repository", "ref": "main"},
            self.request["source"],
            {"kind": "empty", "location": ""},
        ):
            with self.subTest(source=source):
                request = dict(self.request, source=source, expectedRetainedSnapshot=snapshot)
                del request["reuseLocalSource"]
                volume = self.broker.volume_name(request["projectId"], request["runId"])
                missing = subprocess.CompletedProcess([], 1, b"", f"get {volume}: no such volume".encode())
                with patch("broker.docker", return_value=missing) as runtime, patch.object(self.broker, "job") as job:
                    result = self.broker.execute(request)
                    self.assertEqual("failed", result["status"])
                    self.assertIn("retained checkout for this retry is unavailable", result["output"]["summary"])
                    self.assertEqual(1, runtime.call_count)
                    self.assertEqual(("volume", "inspect"), runtime.call_args.args[:2])
                    job.assert_not_called()
                with patch("broker.docker", return_value=existing) as runtime, patch.object(
                    self.broker, "job", return_value={"status": "succeeded", "output": {}},
                ) as job:
                    result = self.broker.execute(request)
                    self.assertEqual("succeeded", result["status"])
                    self.assertEqual(1, runtime.call_count)
                    self.assertEqual(volume, job.call_args.kwargs["volume"])
                    self.assertEqual(snapshot, job.call_args.args[0]["expectedRetainedSnapshot"])

    def test_retained_role_retry_rejects_invalid_identity(self):
        for invalid in (None, False, "main", "a" * 39):
            with self.subTest(invalid=invalid), patch.object(self.broker, "run_volume_exists") as inspect:
                with self.assertRaisesRegex(JobError, "valid snapshot"):
                    self.broker.execute(dict(self.request, expectedRetainedSnapshot=invalid))
                inspect.assert_not_called()

    def test_initial_local_import_can_be_retried_after_export_failure(self):
        request = dict(self.request)
        del request["reuseLocalSource"]
        volume = self.broker.volume_name(request["projectId"], request["runId"])
        missing = subprocess.CompletedProcess([], 1, b"", f"get {volume}: no such volume".encode())
        with patch("broker.docker", return_value=missing) as runtime, patch(
            "broker.export_local", side_effect=JobError("The registered local project cannot be read."),
        ), patch.object(self.broker, "job") as job:
            result = self.broker.execute(request)
        self.assertEqual("failed", result["status"])
        self.assertEqual("source_initialization_failed", result["output"]["errorCode"])
        self.assertNotIn("snapshot", result["output"])
        self.assertEqual(1, runtime.call_count)
        job.assert_not_called()


@unittest.skipUnless(os.environ.get("STUDIO_TEST_JOB_IMAGE"), "set STUDIO_TEST_JOB_IMAGE for the Docker smoke")
class DockerVolumeRelease(unittest.TestCase):
    def setUp(self):
        self.project, self.run = str(uuid.uuid4()), str(uuid.uuid4())
        self.namespace = "volume-fixture-" + uuid.uuid4().hex
        with patch.dict(os.environ, {"STUDIO_RUNNER_TOKEN": uuid.uuid4().hex, "STUDIO_JOB_NAMESPACE": self.namespace,
                                    "STUDIO_JOB_IMAGE": os.environ["STUDIO_TEST_JOB_IMAGE"]}, clear=True):
            self.broker = Broker()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.broker = self.broker
        worker = threading.Thread(target=self.server.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def volume(self, storage_run, deployment=None, managed=True):
        name = self.broker.volume_name(self.project, storage_run)
        labels = ["--label", f"devbox.studio.deployment={deployment or self.namespace}"]
        if managed:
            labels.extend(("--label", "devbox.studio.run=true"))
        docker("volume", "create", *labels, name)
        self.addCleanup(docker, "volume", "rm", name, check=False)
        return name

    def exists(self, name):
        return docker("volume", "inspect", name, check=False).returncode == 0

    def release(self, token=None, **extra):
        data = json.dumps(dict(projectId=self.project, runId=self.run, **extra)).encode()
        headers = {"Authorization": "Bearer " + (token if token is not None else self.broker.token),
                   "Content-Type": "application/json"}
        request = Request(f"http://127.0.0.1:{self.server.server_port}/run-volumes/release", data, headers)
        try:
            with urlopen(request, timeout=10) as response:
                return response.status
        except HTTPError as error:
            with error:
                return error.code

    def test_releases_legacy_base_and_staging_volumes_and_is_idempotent(self):
        volumes = [self.volume(self.run)] + [self.volume(f"{self.run}\0staging\0{cycle}") for cycle in (1, 2)]
        unrelated = self.volume(str(uuid.uuid4()))
        self.assertEqual(401, self.release(token="invalid"))
        self.assertEqual(409, self.release(volume=unrelated))
        self.assertTrue(all(self.exists(name) for name in volumes))
        self.assertEqual(204, self.release())
        self.assertEqual(204, self.release())
        self.assertTrue(self.exists(unrelated))
        self.assertTrue(all(not self.exists(name) for name in volumes))

    def test_refuses_foreign_unmanaged_and_mounted_volumes(self):
        for name in (self.volume(self.run, deployment=self.namespace + "-other"),
                     self.volume(f"{self.run}\0staging\0{1}", managed=False)):
            self.assertEqual(409, self.release())
            self.assertTrue(self.exists(name))
            docker("volume", "rm", name)
        mounted = self.volume(self.run)
        container = docker("container", "create", "--mount", f"type=volume,source={mounted},target=/state",
                           self.broker.image).stdout.decode().strip()
        self.addCleanup(docker, "container", "rm", container, check=False)
        self.assertEqual(503, self.release())
        self.assertTrue(self.exists(mounted))
        docker("container", "rm", container)
        self.assertEqual(204, self.release())
