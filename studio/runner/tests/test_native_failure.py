import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import native
from common import JobError


def failed(message):
    return "\n".join(json.dumps(event) for event in (
        {"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
        {"type": "error", "message": "earlier"}, {"type": "turn.failed", "error": {"message": message}}))


class NativeFailureReason(unittest.TestCase):
    def turn(self, cli, stdout="", stderr="", conn=None, advisory=False, error=None, account=False):
        def broken(name, prompt, directory, **options):
            directory.mkdir()
            (directory / "stdout").write_text(stdout)
            (directory / "stderr").write_text(stderr)
            raise error or JobError("exit 1")
        payload = {"connection": conn or {"secret": "sk-live-connection-secret-value", "endpoint": None},
                   "prompt": "fix it", "codex_advisory": advisory}
        cwd = os.getcwd()
        try:
            with patch.object(native.shutil, "which", return_value="/bin/x"), patch.object(native, "setup"), \
                    patch.object(native, "run_participant", broken), patch.dict(os.environ), \
                    patch.object(native, "open_account", return_value=(Path("/acct"), None, ["old-device-token"]) if account else (None, None, [])), \
                    patch.object(native, "verified_credential", return_value=(None, "new")), \
                    patch.object(native, "account_secrets", side_effect=lambda cli, value: ["rotated-device-token-1"]):
                with self.assertRaises(JobError) as caught:
                    native.native_turn(cli, payload)
        finally:
            os.chdir(cwd)
        return str(caught.exception)

    def test_codex_usage_limit_and_server_errors_are_reported(self):
        limit = "You've hit your usage limit. Try again at 3:15 PM."
        self.assertEqual(f"codex did not complete its native turn: {limit}", self.turn("codex", failed(limit)))
        self.assertIn("unexpected status 503 Service Unavailable: overloaded\ufffd", self.turn("codex", failed("unexpected status 503 Service Unavailable\x1b[31m\u202e\u200b\x85: overloaded\ud800")))

    def test_claude_result_and_stderr_fallback(self):
        result = json.dumps({"type": "result", "is_error": True, "result": "Credit balance is too low"})
        self.assertEqual("claude did not complete its native turn: Credit balance is too low", self.turn("claude", result))
        self.assertEqual("claude did not complete its native turn: connect ETIMEDOUT",
                         self.turn("claude", "not json", "warming up\n\nconnect ETIMEDOUT\n"))
        self.assertIn("Check the CLI connection", self.turn("claude", "", "starting\nloading config\n"))

    def test_reason_is_redacted_and_bounded(self):
        message = self.turn("codex", failed("bad key sk-live-connection-secret-value and Bearer abcdef123456789 " + "x " * 400))
        self.assertNotIn("connection-secret", message)
        self.assertNotIn("abcdef123456789", message)
        self.assertLessEqual(len(message), len("codex did not complete its native turn: ") + native.REASON_LIMIT)

    def test_refreshed_account_secret_is_redacted_and_copilot_is_unchanged(self):
        message = self.turn("codex", failed("rejected rotated-device-token-1 and old-device-token"), account=True)
        self.assertNotIn("device-token", message)
        copilot = self.turn("copilot", failed("usage limit"), "Error: usage limit",
                            conn={"secret": "s" * 8, "endpoint": "https://e.example"})
        self.assertEqual("copilot did not complete its native turn. Check the CLI connection and model.", copilot)

    def test_timeout_wording_and_hostile_json(self):
        self.assertEqual("codex did not complete its native turn: timed out after 90s",
                         self.turn("codex", error=subprocess.TimeoutExpired("codex", 90)))
        self.assertEqual("codex did not complete its native turn: timed out after 30s",
                         self.turn("codex", error=JobError("codex timed out after 30s; inspect /x")))
        self.assertIsNone(native.failure_reason("codex", JobError("x"), ["[" * 100_000], ["[" * 100_000], []))
        self.assertEqual("boom", native.failure_reason("codex", JobError("x"), ["[" * 100_000 + "\n" + failed("boom")], [], []))

    def test_no_reason_keeps_the_generic_message(self):
        self.assertEqual("codex did not complete its native turn. Check the CLI connection and model.", self.turn("codex"))

    def test_advisory_ignores_large_stderr(self):
        message = self.turn("codex", "", "secret reason\n" + "y" * 70_000, advisory=True)
        self.assertIn("Check the CLI connection", message)


if __name__ == "__main__":
    unittest.main()
