import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import DOCKER, select_grants
from common import JobError, MissingConnection
import repository
from roles import council, relevant_results


ADVICE = "Use the existing route with an explicit response contract."
REPLY = json.dumps({"recommendation": ADVICE, "blocking_objections": []})


class SoloCouncilCases(unittest.TestCase):
    def setUp(self):
        self.key = {"id": "key-id", "provider": "codex", "name": "studio-codex", "scope": "project", "authMode": "key",
                    "secret": "fixture-secret-codex", "endpoint": "https://fixture.invalid/v1", "version": "old"}
        self.claude = {"id": "claude-id", "provider": "claude", "name": "studio-claude", "scope": "project", "authMode": "key",
                       "secret": "fixture-secret-claude", "version": "unused"}
        self.config = {"mode": "codex-only", "prompt": "Choose an API contract for the monitored route.",
                       "connections": {"codex": "studio-codex", "claude": "studio-claude"},
                       "codexModel": "selected-codex-model", "claudeModel": "unused-claude-model",
                       "candidate": "Keep the current response schema.", "files": ["README.md"]}
        self.payload = {"node": {"id": "advice", "config": self.config}, "connections": [self.key],
                        "input": {"brief": "Add API monitoring with a stable downstream payload."},
                        "previous": {"research": {"status": "succeeded", "output": {"summary": "An existing monitor expects two responses."}}},
                        "httpOrigins": ["https://fixture.invalid"]}
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(repository, "STATE", self.state))
        self.enterContext(patch.object(repository, "snapshot", return_value="snapshot-a"))
        self.context = self.enterContext(
            patch.object(repository, "repository_context", return_value="README.md: The existing route is /health."))
        self.invoke = self.enterContext(patch("roles.invoke", return_value=REPLY))
        self.legacy_call = self.enterContext(patch("roles.council_call"))
        self.addCleanup(self.legacy_call.assert_not_called)

    def test_only_selects_the_named_codex_key_or_device_grant(self):
        other = dict(self.key, name="codex")
        account = str(uuid4())
        device = dict(self.key, id=account, secret=account, scope="personal", authMode="device", endpoint=None)
        for selected in (self.key, device):
            with self.subTest(auth=selected["authMode"]):
                self.assertEqual(select_grants("council", self.config, [other, self.claude, selected]), [selected])
        with self.assertRaises(MissingConnection):
            select_grants("council", self.config, [other, self.claude])
        with self.assertRaises(MissingConnection):
            select_grants("council", self.config, [dict(self.claude, name=self.key["name"])])
        self.assertEqual(select_grants("council", {"connections": self.config["connections"]}, [self.key, self.claude]),
                         [self.key, self.claude])

    def test_rejects_unknown_explicit_mode_before_any_call(self):
        for invalid in ("claude-only", "", None, ["codex-only"]):
            with self.subTest(mode=invalid):
                self.config["mode"] = invalid
                with self.assertRaisesRegex(JobError, "Unsupported Council mode"):
                    select_grants("council", self.config, [self.key])
                with self.assertRaisesRegex(JobError, "Unsupported Council mode"):
                    council(self.payload)
        self.invoke.assert_not_called()
        self.context.assert_not_called()

    def test_one_turn_uses_the_task_candidate_repository_and_prior_evidence(self):
        result = council(self.payload)
        self.assertEqual(council(self.payload), result)
        self.context.assert_called_once_with("snapshot-a", ["README.md"], budget=30_000)
        self.invoke.assert_called_once()
        cli, connection, prompt, origins, model = self.invoke.call_args.args
        self.assertEqual((cli, connection, origins, model),
                         ("codex", self.key, self.payload["httpOrigins"], "selected-codex-model"))
        for fact in (self.config["prompt"], self.payload["input"]["brief"], self.config["candidate"], "/health",
                     self.payload["previous"]["research"]["output"]["summary"]):
            self.assertIn(fact, prompt)
        self.assertNotIn(self.key["secret"], prompt)
        self.assertNotIn(self.claude["secret"], prompt)
        self.assertNotIn(self.config["claudeModel"], prompt)
        self.assertEqual(result["status"], "succeeded")
        output = result["output"]
        self.assertEqual((output["mode"], output["participant"], output["snapshot"], output["decision"], output["blockingObjections"]),
                         ("codex-only", "codex", "snapshot-a", ADVICE, []))
        self.assertIn(ADVICE, relevant_results({"previous": {"council": result}}))
        self.assertNotIn("votes", output)
        artifacts = {artifact["name"]: artifact["content"] for artifact in output["artifacts"]}
        self.assertEqual(artifacts.keys(), {"codex-recommendation.json"})
        self.assertEqual(json.loads(artifacts["codex-recommendation.json"]), json.loads(REPLY))
        self.assertNotIn(self.config["prompt"], "".join(path.read_text() for path in self.state.rglob("*.json")))

    def test_unresolved_blockers_preserve_the_failed_design_gate(self):
        del self.config["candidate"]
        blockers = ["The API owner must choose a versioning policy."]
        self.invoke.return_value = json.dumps({"recommendation": ADVICE, "blocking_objections": blockers})
        result = council(self.payload)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["output"]["decision"], ADVICE)
        self.assertEqual(result["output"]["blockingObjections"], blockers)
        self.assertNotIn("# Candidate", self.invoke.call_args.args[2])
        self.assertNotIn("votes", result["output"])

    def test_malformed_or_unbounded_reply_does_not_create_a_decision(self):
        for node_id, reply in enumerate((
            "I approve.",
            '{"recommendation":"first","recommendation":"second","blocking_objections":[]}',
            json.dumps({"recommendation": "a" * 4001, "blocking_objections": []}),
            json.dumps({"recommendation": ADVICE, "blocking_objections": [""]}),
            json.dumps({"recommendation": ADVICE, "blocking_objections": [], "votes": ["codex"]}),
        )):
            with self.subTest(node_id=node_id):
                self.payload["node"]["id"] = f"advice-{node_id}"
                self.invoke.return_value = reply
                result = council(self.payload)
                self.assertEqual(result["status"], "failed")
                self.assertNotIn("decision", result["output"])
                self.assertIn("bounded recommendation", result["output"]["summary"])

    def test_only_a_fresh_grant_retries_the_same_frozen_packet(self):
        self.invoke.side_effect = [MissingConnection("rejected"), REPLY]
        rejected = council(self.payload)
        self.assertEqual(rejected["status"], "waiting_connection")
        self.assertEqual(rejected["output"]["aliases"], ["studio-codex"])
        self.assertEqual(council(self.payload), rejected)
        self.invoke.assert_called_once()

        original = self.payload["input"]
        self.payload["input"] = "changed"
        self.payload["connections"] = [dict(self.key, secret="fixture-corrected-key", version="new")]
        with self.assertRaisesRegex(JobError, "inputs changed"):
            council(self.payload)
        self.payload["input"] = original
        evidence = self.context.return_value
        self.context.return_value = "The evidence changed."
        with self.assertRaisesRegex(JobError, "packet changed"):
            council(self.payload)
        self.context.return_value = evidence
        self.assertEqual(council(self.payload)["status"], "succeeded")
        rejected_call, retried_call = [call.args for call in self.invoke.call_args_list]
        self.assertEqual(rejected_call[2], retried_call[2])
        self.assertEqual(retried_call[1]["version"], "new")
        self.assertEqual(self.context.call_count, 3)

    def test_interrupted_dispatch_cannot_replay_even_after_a_fresh_grant(self):
        self.invoke.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            council(self.payload)
        self.payload["connections"] = [dict(self.key, secret="fixture-corrected-key", version="new")]
        with self.assertRaisesRegex(JobError, "uncertain effects"):
            council(self.payload)
        self.invoke.assert_called_once()

    def test_packet_with_the_selected_key_fails_before_dispatch(self):
        self.config["candidate"] = self.key["secret"]
        with self.assertRaisesRegex(JobError, "contains a connection credential"):
            council(self.payload)
        self.invoke.assert_not_called()

    def test_preliminary_solo_journal_cannot_return_a_cached_packet(self):
        self.invoke.side_effect = MissingConnection("rejected")
        council(self.payload)
        turn_file, = self.state.rglob("codex-advisory-turn.json")
        turn = json.loads(turn_file.read_text())
        turn["packet"] = turn.pop("packetDigest")
        turn_file.write_text(json.dumps(turn))
        turn_file.with_name("result.json").write_text(json.dumps({"packet": "synthetic credential"}))
        with self.assertRaisesRegex(JobError, "journal is incompatible"):
            council(self.payload)
        self.invoke.assert_called_once()


@unittest.skipUnless(os.environ.get("STUDIO_TEST_JOB_IMAGE"), "set STUDIO_TEST_JOB_IMAGE for the Docker smoke")
class SoloCouncilDevicePrivacy(unittest.TestCase):
    def test_device_account_credentials_are_excluded_from_packets_and_results(self):
        fixture = Path(__file__).with_name("codex_advisory_device_fixture.py")
        result = subprocess.run([*DOCKER, "run", "--rm", "-i", "--network", "none", "--entrypoint", "/usr/bin/python3",
                                 os.environ["STUDIO_TEST_JOB_IMAGE"], "-"], input=fixture.read_bytes(), capture_output=True,
                                timeout=25)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
