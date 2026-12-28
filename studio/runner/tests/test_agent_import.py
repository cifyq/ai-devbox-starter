import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import contracts
import job
import repository
import roles
from common import JobError
from test_verification_preflight import patch_for

SECRET = "sk-model-credential-0123456789"
CONFIG = {"agent": "codex", "prompt": "Add a greeting.", "execution": "agent", "interaction": "autonomous"}
OID = "a" * 40


def new_file(path, body="hi\n", mode="100644"):
    lines = body.splitlines()
    return (f"diff --git a/{path} b/{path}\nnew file mode {mode}\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines))


def report(**changes):
    return json.dumps({"summary": "Added hello.txt.", "unsupported": [], "notImplemented": None, "noCodeChange": None,
                       "referenceBranch": None, "testsRun": [{"command": "python3 -m unittest", "exitCode": 0}]} | changes)


class Importer(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.state = state
        self.source = {"kind": "empty", "location": ""}
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": self.source}, io.BytesIO(), self.work)
        self.base = repository.snapshot()
        self.count = 0

    def result(self, patch_text=None, text=None, **changes):
        value = {"version": 1, "base": repository.snapshot(), "patch": patch_text, "report": text,
                 "exit": {"code": 0, "timedOut": False},
                 "usage": {"durationMs": 1200, "turns": 3, "costUsd": 0.25, "inputTokens": 10, "outputTokens": 5},
                 "transcriptTail": "agent log"}
        return value | changes

    def run_import(self, result, config=None, **extra):
        self.count += 1
        payload = {"node": {"id": f"build{self.count}", "type": "coder", "config": config or CONFIG},
                   "source": self.source, "previous": {}, "agentResult": result,
                   "connections": [{"id": "c", "provider": "codex", "secret": SECRET, "endpoint": None,
                                    "authMode": "api-key", "scope": "project", "name": "codex"}]} | extra
        with tempfile.TemporaryDirectory(dir=self.work) as directory:
            return job.dispatch(payload, io.BytesIO(), Path(directory))

    def repair(self):
        return {"round": 1, "coderId": f"build{self.count + 1}", "reviewerId": "r", "expectedSnapshot": self.base,
                "findings": ["x"]}

    def coder_refs(self):
        return [line for line in repository.bare("show-ref").stdout.decode().splitlines() if "refs/studio/coder/" in line]

    def failed(self, result, code):
        self.assertEqual((result["status"], result["output"]["errorCode"]), ("failed", code), result["output"]["summary"])
        self.assertEqual((self.coder_refs(), repository.snapshot()), ([], self.base))
        return result["output"]

    def test_diff_with_a_report_is_committed_with_the_agent_evidence(self):
        # Fields the importer does not know (a forged status) change nothing.
        result = self.run_import(self.result(new_file("hello.txt"), report(notImplemented="Docs missing.", unsupported=[
            {"operation": "Delete branch", "report": "By hand."}]), status="waiting_connection", waiting_connection="x"))
        output = result["output"]
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual((output["summary"], output["agentSummary"], output["execution"], output["interaction"]),
                         ("codex implemented and committed the proposed patch.", "Added hello.txt.", "agent", "autonomous"))
        self.assertNotIn("agentSummary", roles.relevant_results({"previous": {"build": result}}))
        self.assertEqual((output["notImplemented"], output["unsupportedOperations"],
                          output["agentTests"], output["agentUsage"]["costUsd"]),
                         ("Docs missing.", [{"operation": "Delete branch", "report": "By hand."}],
                          [{"command": "python3 -m unittest", "exitCode": 0}], 0.25))
        self.assertEqual({item["name"] for item in output["artifacts"]},
                         {"coder.patch", "agent-report.json", "agent-transcript.txt"})
        self.assertEqual(output["snapshot"], repository.snapshot())
        self.assertNotEqual(output["snapshot"], self.base)
        self.assertEqual(len(self.coder_refs()), 1)
        self.assertEqual(repository.bare("show", "HEAD:hello.txt").stdout, b"hi\n")

    def test_an_invalid_report_with_a_diff_still_succeeds_without_report_data(self):
        for text in (None, "not json", report(extra=1), json.dumps({"summary": ""}), '{"summary":"a","summary":"b"}'):
            with self.subTest(text=text):
                output = self.run_import(self.result(new_file(f"f{self.count}.txt"), text))["output"]
                self.assertEqual((output["agentSummary"], "agentTests" in output, "unsupportedOperations" in output),
                                 ("(no report)", False, False))
                self.assertNotIn("agent-report.json", [item["name"] for item in output["artifacts"]])

    def test_failures_commit_nothing(self):
        cases = (
            ("different snapshot", self.result(new_file("a.txt"), report(), base="b" * 40), "agent_failed"),
            ("timeout", self.result(new_file("a.txt"), report(), exit={"code": None, "timedOut": True}), "agent_timeout"),
            ("oversize", self.result(None, report(), patchRejected="oversize", patchBytes=999999), "agent_patch_policy"),
            ("not utf8", self.result(None, report(), patchRejected="not_utf8", patchBytes=10), "agent_patch_policy"),
            ("exit code", self.result("", report(), exit={"code": 2, "timedOut": False}), "agent_failed"),
            ("no change", self.result(" \n", report()), "agent_no_change"),
            ("no change, no report", self.result(None, None), "agent_no_change"),
            ("malformed", {"version": 1, "base": self.base}, "agent_failed"),
            ("noCodeChange outside a correction", self.result(None, report(noCodeChange="fine")), "agent_no_change"),
        )
        for name, value, code in cases:
            with self.subTest(name=name):
                output = self.failed(self.run_import(value), code)
                self.assertEqual(output["snapshot"], self.base)

    def test_unsupported_or_unimplemented_report_without_a_diff_maps_to_the_existing_failures(self):
        output = self.failed(self.run_import(self.result(None, report(unsupported=[
            {"operation": "Delete branch", "report": "By hand."}]))), "unsupported_operation")
        self.assertEqual((output["reason"], output["report"]), ("Delete branch", "By hand."))
        output = self.failed(self.run_import(self.result(None, report(notImplemented="No API."))), "coder_cannot_implement")
        self.assertEqual(output["reason"], "No API.")

    def test_timeout_reports_the_discarded_work_and_keeps_usage_and_transcript(self):
        output = self.run_import(self.result(new_file("a.txt"), None, exit={"code": None, "timedOut": True}))["output"]
        self.assertEqual((output["agentUsage"]["turns"], [item["name"] for item in output["artifacts"]]),
                         (3, ["agent-transcript.txt"]))

    def test_agent_trace_is_stored_on_every_outcome_and_never_reaches_the_evidence_prompt_lines(self):
        stderr = f"2026-12-28T06:53:20Z ERROR codex_core::tools::router: error=boom {SECRET}"
        capture = {"version": 1, "omitted": 0, "entries": [
            {"t": 1, "s": "o", "j": {"type": "item.completed", "item": {"id": "a", "type": "command_execution", "command": "ls", "exit_code": 0, "status": "completed"}}},
            {"t": 2, "s": "o", "j": {"type": "item.completed", "item": {"id": "b", "type": "file_change", "changes": [{"path": "a.txt", "kind": "add"}], "status": "completed"}}},
            {"t": 3, "s": "e", "x": stderr}]}
        cases = (("timeout", lambda: self.result(None, None, capture=capture, exit={"code": None, "timedOut": True}), "agent_timeout"),
                 ("policy", lambda: self.result(None, report(), capture=capture, patchRejected="oversize", patchBytes=9), "agent_patch_policy"),
                 ("no change", lambda: self.result(None, None, capture=capture), "agent_no_change"),
                 ("success", lambda: self.result(new_file("t.txt"), report(), capture=capture), None))
        for name, make, code in cases:
            with self.subTest(name=name):
                result = self.run_import(make())
                output = result["output"]
                self.assertEqual(code, output.get("errorCode"))
                trace = output["agentTrace"]
                self.assertEqual((1, 1, 3), (trace["totals"]["commands"], trace["totals"]["filesChanged"], len(trace["events"])))
                self.assertNotIn(SECRET, json.dumps(output))
                # The prompt evidence picks named fields only, so the trace can never reach a prompt.
                self.assertNotIn("agentTrace", roles.relevant_results({"previous": {"build": result}}))
        self.assertNotIn("agentTrace", self.run_import(self.result(new_file("u.txt"), report(), capture="junk"))["output"])

    def test_files_changed_comes_from_the_imported_diff_not_from_the_agents_events(self):
        capture = {"version": 1, "omitted": 0, "entries": [{"t": 1, "s": "o", "j": {"type": "item.completed", "item": {
            "id": "a", "type": "command_execution", "command": "python3 edit.py", "exit_code": 0, "status": "completed"}}}]}
        two = new_file("a.txt") + new_file("b.txt")
        output = self.run_import(self.result(two, report(), capture=capture))["output"]
        self.assertEqual((0, 1), (len([e for e in output["agentTrace"]["events"] if e["kind"] == "file"]),
                                  output["agentTrace"]["totals"]["commands"]))
        self.assertEqual(2, output["agentTrace"]["totals"]["filesChanged"])
        # Nothing imported on a failure: the figure stays the event-based count.
        failed = self.run_import(self.result(None, None, capture=capture))["output"]
        self.assertEqual(0, failed["agentTrace"]["totals"]["filesChanged"])

    def test_evidence_only_correction_uses_the_existing_unchanged_path(self):
        repair = self.repair()
        result = self.run_import(self.result(None, report(noCodeChange="Retest only.")), repair=repair)
        output = result["output"]
        self.assertEqual((result["status"], output["snapshot"], output["changed"]), ("succeeded", self.base, False))
        self.assertEqual(output["artifacts"][0]["content"], "Retest only.")
        self.assertEqual(output["execution"], "agent")

    def test_correction_with_a_diff_commits_on_the_rejected_snapshot(self):
        repair = self.repair()
        output = self.run_import(self.result(new_file("fix.txt"), report()), repair=repair)["output"]
        self.assertEqual((output["changed"], repository.bare("rev-parse", f"{output['snapshot']}^").stdout.decode().strip()),
                         (True, self.base))

    def test_patch_policy_rejects_links_submodules_gitmodules_git_paths_and_large_files(self):
        gitlink = (f"diff --git a/vendor b/vendor\nnew file mode 160000\nindex 0000000..{OID}\n"
                   f"--- /dev/null\n+++ b/vendor\n@@ -0,0 +1 @@\n+Subproject commit {OID}\n")
        cases = {
            "symlink": (new_file("link", "target", "120000"), "link"),
            "submodule": (gitlink, "vendor"),
            ".gitmodules": (new_file(".gitmodules", "[submodule]\n"), ".gitmodules"),
            "nested .gitmodules": (new_file("a/.GITMODULES", "x\n"), "a/.GITMODULES"),
        }
        for name, (text, path) in cases.items():
            with self.subTest(name=name):
                output = self.failed(self.run_import(self.result(text, report())), "agent_patch_policy")
                self.assertEqual(output["paths"], [path])
        # Git itself refuses .git paths; the importer reports it as a failed agent session.
        self.failed(self.run_import(self.result(new_file("sub/.git/config", "x\n"), report())), "agent_failed")
        with patch.object(roles, "AGENT_FILE_LIMIT", 20):
            output = self.failed(self.run_import(self.result(new_file("big.txt", "x" * 50 + "\n"), report())),
                                 "agent_patch_policy")
            self.assertIn("big.txt", output["paths"])
        with patch.object(roles, "ARTIFACT_LIMIT", 100):
            output = self.failed(self.run_import(self.result(new_file("long.txt", "y" * 300 + "\n"), report())),
                                 "agent_patch_policy")
            self.assertIn("larger than the limit", output["summary"])

    def test_a_credential_in_the_patch_fails_and_report_and_transcript_are_redacted(self):
        self.failed(self.run_import(self.result(new_file("k.txt", f"key={SECRET}\n"), report())), "agent_patch_policy")
        output = self.run_import(self.result(new_file("ok.txt"), report(summary=f"Used {SECRET}."),
                                             transcriptTail=f"log {SECRET}"))["output"]
        self.assertEqual(output["agentSummary"], "Used [redacted].")
        self.assertNotIn(SECRET, json.dumps(output))

    def test_staged_files_are_scanned_for_encoded_credentials(self):
        raw = SECRET.encode()
        for name, form in (("raw", raw), ("base64", base64.b64encode(raw)), ("base64url", base64.urlsafe_b64encode(raw)),
                           ("hex", raw.hex().encode()), ("HEX", raw.hex().upper().encode())):
            with self.subTest(name=name):
                text = new_file("note.txt", "x=" + form.decode() + "\n")
                result = self.run_import(self.result(text, report()))
                self.assertEqual((result["status"], result["output"]["errorCode"]), ("failed", "agent_patch_policy"))
        # A binary patch hides the bytes from the text scan; the staged blob is read instead.
        scratch = self.work / "binary"
        scratch.mkdir()
        (scratch / "blob.bin").write_bytes(b"\0\1" + raw.hex().encode() + b"\0")
        found = subprocess.run(["git", "diff", "--no-index", "--binary", "--", "/dev/null", "blob.bin"], cwd=scratch,
                               capture_output=True, env={"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": "/dev/null"})
        patch_text = found.stdout.decode()
        self.assertIn("GIT binary patch", patch_text)
        self.assertNotIn(raw.hex(), patch_text)
        output = self.failed(self.run_import(self.result(patch_text, report())), "agent_patch_policy")
        self.assertEqual(output["paths"], ["blob.bin"])

    def test_a_device_account_token_is_withheld_from_patch_report_and_transcript(self):
        account = "11111111-2222-3333-4444-555555555555"
        mounts = self.work / "auth"
        (mounts / account).mkdir(parents=True)
        token = "device-access-token-0123456789"
        (mounts / account / "auth.json").write_text(json.dumps(
            {"tokens": {"access_token": token, "refresh_token": "device-refresh-0123456789", "account_id": "a"}}))
        (mounts / account / ".studio-linked").write_text("codex")
        grant = {"id": account, "secret": account, "provider": "codex", "authMode": "device", "scope": "personal",
                 "endpoint": None, "name": "me"}
        with patch.object(roles, "ACCOUNT_MOUNTS", mounts):
            self.failed(self.run_import(self.result(new_file("t.txt", f"t={token}\n"), report()), connections=[grant]),
                        "agent_patch_policy")
            encoded = base64.b64encode(b"device-refresh-0123456789").decode()
            self.failed(self.run_import(self.result(new_file("t.txt", f"t={encoded}\n"), report()), connections=[grant]),
                        "agent_patch_policy")
            output = self.run_import(self.result(new_file("ok.txt"), report(summary=f"found {token}"),
                                                 transcriptTail=f"cat auth.json {token}"), connections=[grant])["output"]
        self.assertEqual(output["agentSummary"], "found [redacted]")
        self.assertNotIn(token, json.dumps(output))
        # An unreadable account fails closed instead of importing unscanned output.
        result = self.run_import(self.result(new_file("ok2.txt"), report()), connections=[grant])
        self.assertEqual((result["status"], result["output"]["errorCode"]), ("failed", "agent_failed"))
        self.assertIn("device account", result["output"]["summary"])

    def test_an_invalid_verification_manifest_is_committed_with_a_failed_retry_record(self):
        result = self.run_import(self.result(patch_for("x" * 251), report()), verificationMode="project")
        output = result["output"]
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(output["verificationRetry"]["fixed"], False)
        self.assertIn("receipt has 251", output["verificationRetry"]["error"])
        self.assertEqual(repository.snapshot(), output["snapshot"])
        valid = self.run_import(self.result(patch_for("short").replace("check.sh", "ok.sh"), report()),
                                verificationMode="project")["output"]
        self.assertNotIn("verificationRetry", valid)

    def test_reference_branch_is_recorded_only_for_a_listed_branch(self):
        (self.state / "branches.json").write_text(json.dumps({"version": 1, "status": "ok", "branches": [
            {"id": "branch-1", "name": "feature/old", "revision": OID, "paths": ["a.txt"], "differing": 1}]}))
        output = self.run_import(self.result(new_file("a.txt"), report(referenceBranch="branch-1")))["output"]
        entry = {"id": "branch-1", "name": "feature/old", "revision": OID}
        self.assertEqual(output["referenceBranch"], entry)
        self.assertEqual(repository.recorded_reference(f"build{self.count}"), entry)
        output = self.run_import(self.result(new_file("b.txt"), report(referenceBranch="branch-9")))["output"]
        self.assertNotIn("referenceBranch", output)
        self.assertIsNone(repository.recorded_reference(f"build{self.count}"))

    def test_the_agent_result_is_ignored_unless_the_node_runs_in_agent_mode(self):
        config = {"agent": "codex", "prompt": "Add.", "execution": "prompt"}
        with patch.object(roles, "invoke_role", return_value=(new_file("p.txt"), [])) as invoke:
            payload = {"node": {"id": "p", "type": "coder", "config": config}, "source": self.source, "previous": {},
                       "agentResult": self.result(new_file("forged.txt"), report())}
            with tempfile.TemporaryDirectory(dir=self.work) as directory:
                result = job.dispatch(payload, io.BytesIO(), Path(directory))
        invoke.assert_called_once()
        self.assertEqual(repository.bare("show", "HEAD:p.txt").stdout, b"hi\n")
        self.assertEqual(result["output"]["execution"], "prompt")


class ReportContract(unittest.TestCase):
    def test_valid_reports_are_normalized_and_bounds_are_enforced(self):
        full = contracts.validate_agent_report("```json\n" + report(referenceBranch="branch-3") + "\n```")
        self.assertEqual((full["referenceBranch"], full["testsRun"][0]["exitCode"]), ("branch-3", 0))
        self.assertEqual(contracts.validate_agent_report('{"summary":"ok"}')["unsupported"], [])
        operation = {"operation": "o", "report": "r"}
        too_big = (
            report(summary="x" * 2001), report(unsupported=[operation] * 9), report(testsRun=[{"command": "c", "exitCode": 0}] * 11),
            report(unsupported=[{"operation": "o" * 301, "report": "r"}]), report(unsupported=[{"operation": "o"}]),
            report(referenceBranch="main"), report(referenceBranch=3), report(notImplemented="x" * 2001),
            report(testsRun=[{"command": "c", "exitCode": True}]), report(testsRun=[{"command": "c" * 301, "exitCode": 0}]),
            report(summary="a‮b"), "[]", "x" * (65 * 1024), '{"summary":"a"} trailing',
        )
        for text in too_big:
            with self.subTest(text=text[:50]), self.assertRaises(JobError):
                contracts.validate_agent_report(text)


class AgentPrompt(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.work / "state"
        state.mkdir()
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        repository.capture_source({"source": {"kind": "empty", "location": ""}}, io.BytesIO(), self.work)
        self.base = repository.snapshot()
        self.context = self.work / "context"
        self.context.mkdir()

    def task(self, **extra):
        return {"node": {"id": "build", "type": "coder", "config": CONFIG}, "previous": {}, "input": {"k": "v"}} | extra

    def test_prompt_carries_task_rules_report_schema_and_pointers(self):
        prompt = roles.agent_prompt(self.task(verificationMode="project"), self.base, self.context)
        for text in ("Add a greeting.", f"snapshot {self.base}", "verification_cli.py check --run", "at most 240",
                     "git --git-dir=/state/branches.git show", "/state/branches.json", "over 64 KiB", "`unsupported`",
                     "notImplemented", '"testsRun"', "Studio only delivers file changes", ".studio/verification.json"):
            self.assertIn(text, prompt)
        self.assertNotIn("findings.json", prompt)

    def test_correction_points_at_the_context_files_and_conflicts_at_the_merge_base(self):
        (self.context / "findings.json").write_text("{}")
        (self.context / "answers.json").write_text("{}")
        repair = {"round": 2, "coderId": "build", "reviewerId": "r", "expectedSnapshot": self.base, "findings": ["x"]}
        prompt = roles.agent_prompt(self.task(repair=repair), self.base, self.context)
        self.assertIn(f"{self.context}/findings.json", prompt)
        self.assertIn(f"{self.context}/answers.json", prompt)
        self.assertIn('set "noCodeChange"', prompt)
        reviewed = "c" * 40
        conflict = dict(repair, mergeConflict={"reviewedSnapshot": reviewed, "targetSnapshot": self.base})
        prompt = roles.agent_prompt(self.task(repair=conflict), self.base, self.context)
        self.assertIn(f"git merge-base HEAD {reviewed}", prompt)
        self.assertNotIn('set "noCodeChange"', prompt)
        (self.context / "findings.json").unlink()
        self.assertIn('["x"]', roles.agent_prompt(self.task(repair=repair), self.base, self.context))


if __name__ == "__main__":
    unittest.main()
