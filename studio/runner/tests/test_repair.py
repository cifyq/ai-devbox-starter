import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import DEFAULT, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker
from common import ARTIFACT_LIMIT, JobError, outcome
import job
import repository
import roles


def added_file(name, content):
    return (f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
            f"@@ -0,0 +1 @@\n+{content}\n")


def replace_file(name, old, new):
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-{old}\n+{new}\n"


class ReviewCorrection(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        empty = repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        initial = repository.checkout(self.work / "initial")
        self.rejected = repository.record_patch("build", added_file("example.txt", "old"), initial)
        self.assertNotEqual(empty, self.rejected)
        self.repair = {"round": 1, "coderId": "build", "reviewerId": "review", "expectedSnapshot": self.rejected,
                       "findings": ["The POST method is missing from the acceptance evidence."]}
        self.payload = {"node": {"id": "build", "type": "coder", "config": {"agent": "codex", "prompt": "Implement the API."}},
                        "source": self.source, "previous": {}, "repair": self.repair}

    def dispatch(self, payload=None):
        with tempfile.TemporaryDirectory(dir=self.work) as directory:
            return job.dispatch(self.payload if payload is None else payload, io.BytesIO(), Path(directory))

    def test_correction_uses_distinct_coder_ref_and_rejects_stale_replay(self):
        with patch.object(roles, "invoke_role", return_value=(added_file("second.txt", "new"), [])) as invoke:
            first = self.dispatch()
            self.assertIn(self.repair["findings"][0], invoke.call_args.args[1])
            self.assertIn(self.rejected, invoke.call_args.args[1])
            replay = self.dispatch()
            invoke.assert_called_once()

        revision = first["output"]["snapshot"]
        self.assertEqual(first, replay)
        self.assertTrue(first["output"]["changed"])
        self.assertNotEqual(self.rejected, revision)
        self.assertEqual(repository.was_coded("build"), self.rejected)
        self.assertNotEqual(repository.coder_ref("build"), repository.coder_ref("build", self.repair))
        with patch.object(roles, "invoke_role", return_value=(added_file("third.txt", "next"), [])):
            second_repair = dict(self.repair, round=2, expectedSnapshot=revision)
            second = self.dispatch(dict(self.payload, repair=second_repair))
            self.assertNotEqual(second["output"]["snapshot"], revision)
        with patch.object(roles, "invoke_role") as invoke:
            with self.assertRaisesRegex(JobError, "no longer matches"):
                self.dispatch()
            with self.assertRaisesRegex(JobError, "does not start from the rejected snapshot"):
                self.dispatch(dict(self.payload, repair=dict(second_repair, expectedSnapshot=self.rejected)))
            with self.assertRaisesRegex(JobError, "does not start from the rejected snapshot"):
                self.dispatch(dict(self.payload, repair=dict(second_repair, expectedSnapshot=second["output"]["snapshot"])))
            invoke.assert_not_called()

    def test_rejected_patch_leaves_checkout_and_refs_unchanged(self):
        refs = repository.bare("show-ref").stdout
        corrupt = ("diff --git a/example.txt b/example.txt\n--- a/example.txt\n+++ b/example.txt\n"
                   "@@ -1 +1 @@\n?untrusted-patch-content\n")
        add_from_old = ("diff --git a/untrusted-patch-content.txt b/untrusted-patch-content.txt\n"
                        "new file mode 100644\n--- /dev/null\n+++ b/untrusted-patch-content.txt\n"
                        "@@ -1 +1 @@\n-old\n+new\n")
        delete_with_new = ("diff --git a/example.txt b/example.txt\ndeleted file mode 100644\n"
                           "--- a/example.txt\n+++ /dev/null\n@@ -1 +1 @@\n-old\n+untrusted-patch-content\n")
        for name, candidate, detail in (
            ("context", replace_file("example.txt", "untrusted-patch-content", "new"), "diff hunk does not match"),
            ("missing", replace_file("untrusted-patch-content.txt", "old", "new"), "file path or file operation"),
            ("corrupt", corrupt, "malformed header or hunk"),
            ("new file", add_from_old, "hunk for a new file references old contents"),
            ("deleted file", delete_with_new, "hunk for a deleted file leaves contents behind"),
        ):
            with self.subTest(name=name):
                work = self.work / name
                work.mkdir()
                reply = added_file("partial.txt", "new") + candidate
                with patch.object(roles, "invoke_role", return_value=(reply, [])) as invoke:
                    failed = job.dispatch(self.payload, io.BytesIO(), work)
                    invoke.assert_called_once()

                self.assertEqual(failed["status"], "failed")
                output = failed["output"]
                self.assertEqual(output["errorCode"], "patch_apply_failed")
                self.assertEqual(output["snapshot"], self.rejected)
                self.assertIs(output["changed"], False)
                self.assertEqual(output["artifacts"], [])
                self.assertIn(detail, output["summary"])
                self.assertIn("Generate a fresh unified Git diff", output["summary"])
                self.assertNotIn("untrusted-patch-content", str(output))
                self.assertNotIn("example.txt", str(output))
                self.assertEqual(repository.bare("show-ref").stdout, refs)
                checkout = work / "checkout"
                self.assertEqual(repository.git("status", "--porcelain", cwd=checkout).stdout, b"")
                self.assertEqual((checkout / "example.txt").read_text(), "old\n")
                self.assertFalse((checkout / "partial.txt").exists())

    def test_next_correction_regenerates_diff_with_current_evidence(self):
        test_result = outcome("failed", "Expected API evidence was not recorded.", snapshot=self.rejected)
        previous = {"test": test_result}
        replies = [(replace_file("example.txt", "wrong", "new"), []), (replace_file("example.txt", "old", "new"), [])]
        with patch.object(roles, "invoke_role", side_effect=replies) as invoke:
            failed = self.dispatch(dict(self.payload, previous=previous))
            self.assertEqual(failed["output"]["errorCode"], "patch_apply_failed")
            self.assertIsNone(repository.was_coded("build", self.repair))
            second_repair = dict(self.repair, round=2)
            second = self.dispatch(dict(self.payload, repair=second_repair,
                                        previous={**previous, "Previous patch application": failed}))

        self.assertEqual(invoke.call_count, 2)
        second_prompt = invoke.call_args.args[1]
        for evidence in (failed["output"]["summary"], test_result["output"]["summary"], self.rejected,
                         self.repair["findings"][0], "Review correction round 2"):
            self.assertIn(evidence, second_prompt)
        self.assertEqual(second["status"], "succeeded")
        self.assertIs(second["output"]["changed"], True)
        revision = second["output"]["snapshot"]
        self.assertEqual(repository.snapshot(), revision)
        self.assertEqual(repository.snapshot(repository.coder_ref("build", second_repair) + "-base"), self.rejected)
        self.assertEqual(repository.bare("show", f"{revision}:example.txt").stdout, b"new\n")

    def test_malformed_correction_returns_safe_feedback_without_changing_the_snapshot(self):
        refs = repository.bare("show-ref").stdout
        untrusted = "private-candidate-content"
        for reply in (
            f"Here is an explanation instead of a patch: {untrusted}",
            '{"no_code_change":"private-candidate-content","extra":true}',
            '{"no_code_change":"private-candidate-content","no_code_change":"duplicate"}',
            '{"no_code_change":"  "}',
            'diff --git a/example.txt b/example.txt\n' + untrusted + "x" * ARTIFACT_LIMIT,
        ):
            with self.subTest(example=reply[:90]), patch.object(roles, "invoke_role", return_value=(reply, [])), patch.object(
                repository, "checkout", side_effect=AssertionError("Malformed input must not reach a writable checkout"),
            ):
                failed = self.dispatch()
                output = failed["output"]
                self.assertEqual("failed", failed["status"])
                self.assertEqual("correction_format_invalid", output["errorCode"])
                self.assertEqual(self.rejected, output["snapshot"])
                self.assertIs(False, output["changed"])
                self.assertEqual([], output["artifacts"])
                self.assertIn("bounded unified Git diff", output["summary"])
                self.assertIn("no_code_change", output["summary"])
                self.assertNotIn(untrusted, str(failed))
                self.assertEqual(refs, repository.bare("show-ref").stdout)

        next_payload = dict(self.payload, repair=dict(self.repair, round=2),
                            previous={"Previous correction format": failed})
        with patch.object(roles, "invoke_role", return_value=(replace_file("example.txt", "old", "new"), [])) as invoke:
            fixed = self.dispatch(next_payload)
        self.assertEqual("succeeded", fixed["status"])
        prompt = invoke.call_args.args[1]
        self.assertIn("previous correction", prompt)
        self.assertIn("without narration", prompt)
        self.assertIn(self.repair["findings"][0], prompt)
        self.assertNotIn(untrusted, prompt)

    def test_malformed_response_after_mcp_call_or_uncertain_failure_stops_generically(self):
        for invoke_result in (
            {"return_value": ("malformed response", [{"server": "fixture", "name": "fixture-tool"}])},
            {"side_effect": JobError("The service did not return a completed response.")},
        ):
            with self.subTest(invoke_result=invoke_result), patch.object(roles, "invoke_role", **invoke_result):
                with self.assertRaises(JobError) as failed:
                    self.dispatch()
            self.assertIs(type(failed.exception), JobError)
            self.assertEqual(self.rejected, repository.snapshot())
            self.assertIsNone(repository.was_coded("build", self.repair))

    def test_initial_coder_malformed_reply_retains_the_captured_snapshot_for_retry(self):
        node = dict(self.payload["node"], id="initial-coder")
        payload = {"node": node, "source": self.source, "previous": {}}
        refs = repository.bare("show-ref").stdout
        with patch.object(roles, "invoke_role", return_value=("private malformed content", [])), patch.object(
            repository, "checkout", side_effect=AssertionError("Malformed input must not reach a writable checkout"),
        ):
            failed = self.dispatch(payload)
        output = failed["output"]
        self.assertEqual(("failed", "coder_format_invalid", self.rejected, False),
                         (failed["status"], output["errorCode"], output["snapshot"], output["changed"]))
        self.assertIn("complete, bounded unified Git diff", output["summary"])
        self.assertEqual(["coder-reply-1.txt", "coder-reply-2.txt"], [item["name"] for item in output["artifacts"]])
        self.assertEqual(refs, repository.bare("show-ref").stdout)
        self.assertIsNone(repository.was_coded("initial-coder"))

        with patch.object(roles, "invoke_role", return_value=(replace_file("example.txt", "old", "new"), [])):
            retried = self.dispatch(dict(payload, expectedRetainedSnapshot=failed["output"]["snapshot"]))
        self.assertEqual("succeeded", retried["status"])
        self.assertNotEqual(self.rejected, retried["output"]["snapshot"])
        self.assertEqual(self.rejected, repository.snapshot(repository.HEAD + "^"))

    def test_initial_coder_does_not_prove_unchanged_snapshot_after_mcp_or_stale_head(self):
        payload = {"node": dict(self.payload["node"], id="initial-coder"), "source": self.source, "previous": {}}
        with patch.object(roles, "invoke_role", return_value=("malformed", [{"server": "fixture", "name": "record"}])):
            with self.assertRaisesRegex(JobError, "bounded unified Git diff"):
                self.dispatch(payload)

        def stale_reply(_payload, _prompt):
            if repository.snapshot() == self.rejected:
                repository.bare("update-ref", repository.HEAD, repository.snapshot(repository.BASE), self.rejected)
            return "malformed", []

        with patch.object(roles, "invoke_role", side_effect=stale_reply):
            with self.assertRaisesRegex(JobError, "no longer matches"):
                self.dispatch(payload)
        self.assertIsNone(repository.was_coded("initial-coder"))

    def test_snapshot_changed_while_coder_returns_malformed_response_stops_generically(self):
        new_head = repository.snapshot(repository.BASE)

        def malformed_response(_payload, _prompt):
            repository.bare("update-ref", repository.HEAD, new_head, self.rejected)
            return "malformed response", []

        with patch.object(roles, "invoke_role", side_effect=malformed_response):
            with self.assertRaisesRegex(JobError, "no longer matches"):
                self.dispatch()
        self.assertEqual(new_head, repository.snapshot())
        self.assertIsNone(repository.was_coded("build", self.repair))

    def test_rejected_patch_remains_generic_outside_standard_correction_or_after_mcp_calls(self):
        repair = dict(self.repair, mergeConflict={"reviewedSnapshot": repository.snapshot(repository.BASE),
                                                "targetSnapshot": self.rejected})
        reply = replace_file("example.txt", "wrong", "new")
        for name, payload, calls in (
            ("target conflict", dict(self.payload, repair=repair), []),
            ("staging", dict(self.payload, stagingCorrection={"cycle": 1, "baseSnapshot": self.rejected}), []),
            ("MCP effects", self.payload, [{"server": "fixture", "name": "fixture-tool"}]),
        ):
            with self.subTest(name=name), patch.object(roles, "invoke_role", return_value=(reply, calls)), patch.object(
                repository, "conflict_evidence", return_value=("main", "reviewed patch", []),
            ):
                with self.assertRaisesRegex(JobError, "did not apply as a Git diff"):
                    self.dispatch(payload)
                self.assertEqual(repository.snapshot(), self.rejected)

    def test_unrecognized_preflight_failure_remains_generic(self):
        checkout = repository.checkout

        def checkout_with_corrupt_index(destination):
            directory = checkout(destination)
            (directory / ".git" / "index").write_bytes(b"corrupt Git index")
            return directory

        with patch.object(repository, "checkout", side_effect=checkout_with_corrupt_index), patch.object(
            roles, "invoke_role", return_value=(replace_file("example.txt", "old", "new"), []),
        ):
            with self.assertRaisesRegex(JobError, "did not apply as a Git diff") as failed:
                self.dispatch()
        self.assertIs(type(failed.exception), JobError)
        self.assertIsNone(repository.was_coded("build", self.repair))

    def test_snapshot_changed_during_preflight_is_not_recoverable(self):
        git = repository.git
        new_head = repository.snapshot(repository.BASE)

        def advance_head_after_check(*args, **kwargs):
            result = git(*args, **kwargs)
            if args[0] == "apply" and "--check" in args:
                repository.bare("update-ref", repository.HEAD, new_head, self.rejected)
            return result

        with patch.object(repository, "git", side_effect=advance_head_after_check), patch.object(
            roles, "invoke_role", return_value=(replace_file("example.txt", "wrong", "new"), []),
        ):
            with self.assertRaisesRegex(JobError, "no longer matches"):
                self.dispatch()
        self.assertEqual(repository.snapshot(), new_head)
        self.assertIsNone(repository.was_coded("build", self.repair))

    def test_evidence_only_correction_preserves_snapshot_and_is_idempotent(self):
        reply = '```json\n{"no_code_change":"Re-run the approved test with the HTTP evidence recipe."}\n```'
        with patch.object(roles, "invoke_role", return_value=(reply, [])) as invoke:
            initial = self.dispatch()
            replay = self.dispatch()
            invoke.assert_called_once()
        for result in (initial, replay):
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["output"]["snapshot"], self.rejected)
            self.assertIs(result["output"]["changed"], False)
        self.assertEqual(repository.snapshot(), self.rejected)
        self.assertEqual(repository.was_coded("build", self.repair), self.rejected)
        ordinary_coder = dict(self.payload["node"], id="another-coder")
        with patch.object(roles, "invoke_role", return_value=(reply, [])):
            failed = self.dispatch({"node": ordinary_coder, "previous": {}, "source": self.source})
        self.assertEqual("failed", failed["status"])
        self.assertIn("complete, bounded unified Git diff", failed["output"]["summary"])
        self.assertEqual(self.rejected, failed["output"]["snapshot"])

    def test_mismatched_snapshot_blocks_all_correction_jobs_before_dispatch(self):
        for node_type, node_id in (("coder", "build"), ("test", "test"), ("reviewer", "review")):
            with self.subTest(node_type=node_type):
                node = dict(self.payload["node"], type=node_type, id=node_id)
                payload = dict(self.payload, node=node, repair=dict(self.repair, expectedSnapshot="0" * 40))
                with patch.object(roles, "invoke_role") as invoke, patch.object(job, "test_node") as test:
                    with self.assertRaisesRegex(JobError, "no longer matches"):
                        self.dispatch(payload)
                    invoke.assert_not_called()
                    test.assert_not_called()

    def test_retained_git_retry_requires_expected_snapshot_before_role_dispatch(self):
        source = {"kind": "git", "location": "https://github.com/fixture/repository", "ref": "main"}
        (repository.STATE / "source.json").write_text(json.dumps(source))
        payload = dict(self.payload, source=source, expectedRetainedSnapshot=self.rejected)
        del payload["repair"]
        targets = (("coder", "build"), ("test", "test"), ("reviewer", "review"))
        for node_type, node_id in targets:
            with self.subTest(node_type=node_type), patch.multiple(job, coder=DEFAULT, test_node=DEFAULT, reviewer=DEFAULT) as roles:
                self.dispatch(dict(payload, node=dict(self.payload["node"], type=node_type, id=node_id)))
                selected = roles["test_node" if node_type == "test" else node_type]
                selected.assert_called_once()

        current = repository.snapshot(repository.BASE)
        repository.bare("update-ref", repository.HEAD, current, self.rejected)
        for node_type, node_id in targets:
            with self.subTest(node_type=node_type), patch.multiple(job, coder=DEFAULT, test_node=DEFAULT, reviewer=DEFAULT) as roles:
                with self.assertRaisesRegex(JobError, "retained checkout no longer matches"):
                    self.dispatch(dict(payload, node=dict(self.payload["node"], type=node_type, id=node_id)))
                for role in roles.values():
                    role.assert_not_called()
                self.assertEqual(current, repository.snapshot())

    def test_review_receives_current_test_evidence_and_prior_finding(self):
        node = {"id": "review", "type": "reviewer", "config": {"agent": "claude", "prompt": "Review the API."}}
        evidence = {"test": {"status": "succeeded", "output": {
            "snapshot": self.rejected, "checks": [{"method": "POST", "status": 405, "allow": ["GET"]}],
        }}}
        reply = '{"verdict":"approve","summary":"The new evidence addresses the finding.","findings":[]}'
        with patch.object(roles, "invoke_role", return_value=(reply, [])) as invoke:
            result = self.dispatch(dict(self.payload, node=node, previous=evidence))
        prompt = invoke.call_args.args[1]
        self.assertIn(self.repair["findings"][0], prompt)
        self.assertIn('"status": 405', prompt)
        self.assertEqual(result["output"]["snapshot"], self.rejected)
        self.assertTrue(repository.has_review(self.rejected))

    def test_project_coder_receives_the_original_brief_and_manifest_requirements(self):
        payload = dict(self.payload, verificationMode="project")
        payload["node"] = dict(self.payload["node"], config=dict(self.payload["node"]["config"],
                               taskBrief="Keep both receipt totals and zero amounts in the output."))
        with patch.object(roles, "invoke_role", return_value=(added_file("more.txt", "value"), [])) as invoke:
            self.assertEqual(self.dispatch(payload)["status"], "succeeded")
        prompt = invoke.call_args.args[1]
        self.assertIn("Commit .studio/verification.json", prompt)
        self.assertIn("Keep both receipt totals and zero amounts in the output.", prompt)
        self.assertIn(".studio/acceptance/Acceptance.csproj", prompt)

    def test_weatherforecast_publish_exit_carries_compiler_evidence_for_repair(self):
        node = {"id": "test", "type": "test", "config": {"recipe": "weatherforecast"}}
        payload = dict(self.payload, node=node)
        diagnostic = "Program.cs(1,1): error CS1002: ; expected"

        def publish_error(_argv, _directory, log, _timeout):
            log.write(diagnostic.encode())
            return 1

        with patch.object(job.ctypes, "CDLL") as libc, patch.object(
            job, "recipe_project", return_value=self.work / "WeatherForecast.csproj",
        ), patch.object(job, "run_command", side_effect=publish_error) as publish, patch.object(job, "check_weatherforecast") as check:
            libc.return_value.prctl.return_value = 0
            failed = self.dispatch(payload)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["output"]["exitCode"], 1)
            self.assertEqual(failed["output"]["snapshot"], self.rejected)
            self.assertEqual(failed["output"]["artifacts"], [{
                "type": "logs", "name": "release-publish.log", "content": diagnostic,
            }])
            check.assert_not_called()

            publish.side_effect = JobError("The test command exceeded its execution time limit.")
            timeout = self.dispatch(payload)
            self.assertEqual(timeout["status"], "failed")
            self.assertIn("time limit", timeout["output"]["summary"])
            self.assertNotIn("exitCode", timeout["output"])

            publish.side_effect = None
            publish.return_value = -9
            killed = self.dispatch(payload)
            self.assertEqual(killed["status"], "failed")
            self.assertIn("terminated by signal 9", killed["output"]["summary"])
            self.assertNotIn("exitCode", killed["output"])

    def weatherforecast_startup_fixture(self):
        def publish(argv, _directory, log, _timeout):
            published = Path(argv[argv.index("-o") + 1])
            published.mkdir()
            (published / "WeatherForecast.runtimeconfig.json").touch()
            (published / "WeatherForecast.dll").touch()
            log.write(b"Release publish completed.\n")
            log.flush()
            return 0

        libc = self.enterContext(patch.object(job.ctypes, "CDLL"))
        libc.return_value.prctl.return_value = 0
        self.enterContext(patch.object(job, "recipe_project", return_value=self.work / "WeatherForecast.csproj"))
        self.enterContext(patch.object(job, "run_command", side_effect=publish))
        self.enterContext(patch.object(job, "query", side_effect=AssertionError("Startup failure cannot produce HTTP observations.")))
        node = {"id": "test", "type": "test", "config": {"recipe": "weatherforecast"}}
        return dict(self.payload, node=node)

    def weatherforecast_process(self, script):
        popen = subprocess.Popen
        processes = []

        def launch(argv, **kwargs):
            if argv[0] != "dotnet":
                return popen(argv, **kwargs)
            process = popen([sys.executable, "-c", script], **kwargs)
            processes.append(process)
            return process

        return patch.object(job.subprocess, "Popen", side_effect=launch), processes

    def test_weatherforecast_early_exit_records_actual_process_status_and_log(self):
        payload = self.weatherforecast_startup_fixture()
        diagnostic = "Unhandled exception. System.DllNotFoundException: Unable to load shared library 'sample'."
        for return_code, action, crash_signal in (
            (0, "sys.exit(0)", None), (7, "sys.exit(7)", None), (-signal.SIGABRT, "os.abort()", "SIGABRT"),
        ):
            with self.subTest(return_code=return_code):
                script = ("import os, resource, sys\nresource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
                          f"sys.stderr.write('A' * 100_000 + '\\n' + {diagnostic!r} + '\\n')\n"
                          f"sys.stderr.flush()\n{action}")
                launch, processes = self.weatherforecast_process(script)
                with launch:
                    failed = self.dispatch(payload)
                self.assertEqual(failed["status"], "failed")
                output = failed["output"]
                self.assertEqual(output["snapshot"], self.rejected)
                self.assertIn("before it was ready on its isolated HTTP port", output["summary"])
                self.assertNotIn("exitCode", output)
                check = {"id": "weatherforecast-startup", "kind": "process-exit", "passed": False, "returnCode": return_code}
                if crash_signal:
                    check["signal"] = crash_signal
                    self.assertIn(crash_signal, output["summary"])
                else:
                    self.assertIn(f"code {return_code}", output["summary"])
                self.assertEqual(output["checks"], [check])
                self.assertEqual(processes[0].returncode, return_code)
                self.assertEqual([item["type"] for item in output["artifacts"]], ["logs"])
                log = output["artifacts"][0]["content"]
                self.assertTrue(log.startswith("[Earlier output truncated.]"))
                self.assertTrue(log.endswith(diagnostic + "\n"))

    def test_weatherforecast_startup_timeout_and_external_termination_have_no_process_check(self):
        payload = self.weatherforecast_startup_fixture()
        for terminating_signal in (signal.SIGKILL, signal.SIGTERM):
            with self.subTest(terminating_signal=terminating_signal):
                launch, processes = self.weatherforecast_process(f"import os; os.kill(os.getpid(), {int(terminating_signal)})")
                with launch:
                    terminated = self.dispatch(payload)
                self.assertEqual(terminated["status"], "failed")
                self.assertNotIn("checks", terminated["output"])
                self.assertNotIn("exitCode", terminated["output"])
                self.assertIn(f"signal {int(terminating_signal)}", terminated["output"]["summary"])
                self.assertEqual(processes[0].returncode, -terminating_signal)

        launch, processes = self.weatherforecast_process("import time; time.sleep(60)")
        with launch, patch.object(job, "WEATHERFORECAST_STARTUP_TIMEOUT", 0):
            timeout = self.dispatch(payload)
        self.assertEqual(timeout["status"], "failed")
        self.assertIn("startup time limit", timeout["output"]["summary"])
        self.assertNotIn("checks", timeout["output"])
        self.assertNotIn("exitCode", timeout["output"])
        self.assertEqual(processes[0].returncode, -signal.SIGKILL)

    def test_weatherforecast_checks_for_process_exit_at_startup_deadline(self):
        for return_code in (7, None):
            with self.subTest(return_code=return_code):
                now = 0.0
                process = SimpleNamespace(poll=lambda: return_code if now >= 0.09375 else None)

                def refuse_connection(*_args, **_kwargs):
                    nonlocal now
                    now += 0.0625
                    raise ConnectionRefusedError

                def advance_clock(duration):
                    nonlocal now
                    now += duration

                with patch.object(job, "WEATHERFORECAST_STARTUP_TIMEOUT", 0.125), patch.object(
                    job.time, "monotonic", side_effect=lambda: now,
                ), patch.object(job.time, "sleep", side_effect=advance_clock) as sleep, patch.object(
                    job.socket, "create_connection", side_effect=refuse_connection,
                ) as connect, self.assertRaises(JobError) as failed:
                    job.wait_ready(process, 8080)

                if return_code is None:
                    self.assertIs(type(failed.exception), JobError)
                    self.assertIn("startup time limit", str(failed.exception))
                else:
                    self.assertIsInstance(failed.exception, job.WeatherForecastStartupExit)
                    self.assertEqual(failed.exception.check["returnCode"], return_code)
                connect.assert_called_once_with(("127.0.0.1", 8080), timeout=0.125)
                sleep.assert_called_once_with(0.0625)

    def test_weatherforecast_startup_readiness_permission_failure_is_not_a_process_exit(self):
        payload = self.weatherforecast_startup_fixture()
        launch, processes = self.weatherforecast_process("import time; time.sleep(60)")
        with launch, patch.object(job.socket, "create_connection", side_effect=PermissionError):
            failed = self.dispatch(payload)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("could not check", failed["output"]["summary"])
        self.assertNotIn("checks", failed["output"])
        self.assertNotIn("exitCode", failed["output"])
        self.assertEqual(processes[0].returncode, -signal.SIGKILL)

    def test_broker_forwards_bounded_correction_and_rejects_invalid_context(self):
        def docker_fixture(*args, **kwargs):
            sha = ("sha256:" + "f" * 64).encode()
            return SimpleNamespace(stdout=sha if args[:2] == ("image", "inspect") else b"")

        with patch.dict(os.environ, {"STUDIO_RUNNER_TOKEN": "fixture-" + ("r" * 40), "STUDIO_JOB_IMAGE": "fixture"}), patch(
            "broker.docker", side_effect=docker_fixture,
        ):
            broker = Broker()
        node = {"id": "test", "type": "test", "config": {"command": ["true"]}}
        request = dict(self.payload, node=node, runId="run", projectId="project")
        with patch.object(broker, "run_volume_exists", return_value=True), patch.object(
            broker, "job", return_value=outcome("succeeded", "test finished", snapshot=self.rejected),
        ) as execute:
            result = broker.execute(request)
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(execute.call_args_list[0].args[0]["repair"], self.repair)
            self.assertEqual(execute.call_args_list[1].args[0]["snapshot"], self.rejected)
            self.assertEqual(execute.call_args_list[1].args[0]["nodeId"], "test")
            execute.reset_mock()
            extended = dict(self.repair, round=10)
            broker.execute(dict(request, repair=extended))
            self.assertEqual(extended, execute.call_args_list[0].args[0]["repair"])
            execute.reset_mock()
            for field, invalid in (("round", 0), ("round", 11), ("round", True), ("findings", []), ("findings", ["é" * 2000] * 5),
                                   ("expectedSnapshot", "refs/heads/studio")):
                with self.subTest(field=field):
                    with self.assertRaises(JobError):
                        broker.execute(dict(request, repair=dict(self.repair, **{field: invalid})))
            with self.assertRaisesRegex(JobError, "from 1 to 2"):
                broker.execute(dict(request, repair=dict(self.repair, round=3, mergeConflict={
                    "reviewedSnapshot": "a" * 40, "targetSnapshot": "b" * 40,
                })))
            execute.assert_not_called()

    def test_ordinary_repair_requires_existing_volume_for_every_source(self):
        def docker_fixture(*args, **kwargs):
            return SimpleNamespace(stdout=b"sha256:" + b"f" * 64)

        with patch.dict(os.environ, {
            "STUDIO_RUNNER_TOKEN": "fixture-" + ("r" * 40), "STUDIO_JOB_IMAGE": "fixture",
            "STUDIO_GIT_TARGETS": "https://github.com",
        }), patch("broker.docker", side_effect=docker_fixture):
            broker = Broker()
        node = {"id": "test", "type": "test", "config": {"command": ["true"]}}
        run = dict(self.payload, node=node, runId="run", projectId="project")
        for source in (self.source, {"kind": "local", "location": "fixture"},
                       {"kind": "git", "location": "https://github.com/fixture/repository", "ref": "main"}):
            with self.subTest(source=source), patch.object(broker, "run_volume_exists", return_value=False) as exists, patch.object(
                broker, "ensure_source",
            ) as initialize, patch.object(broker, "job") as execute:
                result = broker.execute(dict(run, source=source))
                self.assertEqual("failed", result["status"])
                self.assertIn("saved correction checkout is unavailable", result["output"]["summary"])
                exists.assert_called_once_with(broker.volume_name("project", "run"))
                initialize.assert_not_called()
                execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
