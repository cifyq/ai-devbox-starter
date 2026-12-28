import io
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker
from common import JobError, MissingConnection, outcome
import job
import repository
import roles


class StaffRunnerTests(unittest.TestCase):
    def setUp(self):
        self.model = {"name": "profile-model", "provider": "codex", "scope": "project", "secret": "fixture-model-token"}
        self.config = {"agent": "codex", "connection": "profile-model", "prompt": "Prepare a handoff.",
                       "profile": {"name": "Yayın Ekibi", "roleTitle": "Video editörü", "instructions": "Return a short shot list.",
                                   "skills": [{"name": "Checklist", "content": "Include the recording date."}], "mcpServers": []}}
        self.node = {"id": "edit", "type": "staff", "config": self.config}
        self.scope = {"projectId": "project", "runId": "one-run", "node": self.node,
                      "source": {"kind": "git", "location": "https://github.com/private/missing"},
                      "input": {"title": "Recording 18"}, "previous": {
                          "plan": outcome("succeeded", "Three scenes", text="Scene list: opening, demo, credits."),
                          "skip": outcome("skipped", "Do not include the skipped step."),
                      }, "connections": [self.model]}

    def broker(self):
        broker = Broker.__new__(Broker)
        broker.stopping = threading.Event()
        broker.slots = threading.BoundedSemaphore(4)
        broker.http_origins = set()
        broker.mcp_origins = set()
        broker.source = Mock(side_effect=AssertionError("staff must not inspect a repository"))
        broker.ensure_source = Mock(side_effect=AssertionError("staff must not allocate a checkout"))
        return broker

    def test_staff_reuses_profile_and_passes_only_text_without_repository(self):
        payload = {**self.scope, "httpOrigins": [], "mcpOrigins": []}
        reply = "First cut ready\nOpening, demo, credits."
        with patch.object(repository, "ensure_source") as checkout, patch.object(roles, "invoke", return_value=reply) as model:
            result = job.dispatch(payload, io.BytesIO(), Path("/unused"))
        self.assertEqual(outcome("succeeded", "First cut ready", text=reply), result)
        checkout.assert_not_called()
        _, connection, prompt, *_ = model.call_args.args
        self.assertEqual(self.model, connection)
        for text in ("Video editörü", "Yayın Ekibi", "Recording 18", "Scene list", "Include the recording date"):
            self.assertIn(text, prompt)
        self.assertNotIn("Do not include the skipped step.", prompt)
        self.assertNotIn(self.model["secret"], prompt)

    def test_staff_broker_mounts_and_locks_only_its_personal_device_account(self):
        broker = self.broker()
        device_id = str(uuid4())
        device = dict(self.model, id=device_id, authMode="device", scope="personal", secret=device_id)
        lock = threading.Lock()
        broker.accounts = Mock()
        broker.accounts.key.return_value = ("project", device_id, "codex")
        broker.accounts.usage_lock.return_value = lock
        broker.accounts.job_mount.return_value = "fixture-account-mount"

        def staff_job(payload, **kwargs):
            self.assertTrue(lock.locked())
            self.assertEqual("fixture-account-mount", kwargs["account_mount"])
            self.assertNotIn("volume", kwargs)
            self.assertNotIn("source", payload)
            self.assertEqual([device], payload["connections"])
            return outcome("succeeded", "Ready", text="Started")

        broker.job = Mock(side_effect=staff_job)
        result = broker.execute(dict(self.scope, connections=[device, {"provider": "github", "secret": "writer-token"}]))
        self.assertEqual("succeeded", result["status"])
        self.assertFalse(lock.locked())
        broker.accounts.key.assert_called_once_with("project", device_id, "codex")
        broker.accounts.job_mount.assert_called_once_with("project", device)
        broker.ensure_source.assert_not_called()

        broker.accounts.job_mount.side_effect = MissingConnection("Reconnect the personal device.")
        waiting = broker.execute(dict(self.scope, connections=[device]))
        self.assertEqual("waiting_connection", waiting["status"])
        self.assertEqual("profile", waiting["output"]["connectionScope"])
        self.assertFalse(lock.locked())

    def test_saved_profile_required_and_invalid_response_cannot_be_a_verdict(self):
        broker = self.broker()
        with self.assertRaisesRegex(JobError, "saved staff profile"):
            broker.execute(dict(self.scope, node=dict(self.node, config={"prompt": "No profile"})))
        payload = {**self.scope, "httpOrigins": [], "mcpOrigins": []}
        with patch.object(roles, "invoke", return_value="bad\0text"):
            with self.assertRaisesRegex(JobError, "valid text"):
                job.dispatch(payload, io.BytesIO(), Path("/unused"))
        with patch.object(roles, "invoke", return_value='{"approved":true,"verdict":"approve"}'):
            result = job.dispatch(payload, io.BytesIO(), Path("/unused"))
        self.assertNotIn("verdict", result["output"])
        self.assertNotIn("approved", result["output"])
        self.assertEqual('{"approved":true,"verdict":"approve"}', result["output"]["text"])

    def test_coder_formats_only_text_evidence_of_connected_staff(self):
        handoff = outcome("succeeded", "Scene notes", text="Keep the credits after the demo.", credential="ignore-this-key")
        payload = {"node": {"config": {}}, "previous": {}, "staffInputs": {
            "editor": handoff, "skipped": outcome("skipped", "Ignore this branch", text="ignore-skip"),
        }}
        prompt = roles.project_prompt(payload, "Build the shot list", "Native coder", "a" * 40)
        self.assertIn("Keep the credits after the demo.", prompt)
        self.assertNotIn("ignore-", prompt)

    def test_display_only_trace_and_usage_never_enter_the_staff_prompt(self):
        previous = {"build": outcome("succeeded", "Done", agentTrace={"events": ["TRACE-MARK"]}, modelUsage={"calls": 9}, snapshot="s")}
        payload = {**self.scope, "httpOrigins": [], "mcpOrigins": [], "previous": previous}
        with patch.object(roles, "invoke", return_value="ok") as invoked:
            job.dispatch(payload, io.BytesIO(), Path("/unused"))
        prompt = invoked.call_args.args[2]
        self.assertIn('"snapshot": "s"', prompt.replace('"snapshot":"s"', '"snapshot": "s"'))
        self.assertNotIn("TRACE-MARK", prompt)
        self.assertNotIn("modelUsage", prompt)


if __name__ == "__main__":
    unittest.main()
