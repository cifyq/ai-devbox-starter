import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_cli
import agent_job
import verification_cli

SECRET = "sk-model-credential-0123456789"
IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
            "GIT_CONFIG_GLOBAL": "/dev/null", "PATH": os.environ["PATH"]}


def run(*args, cwd):
    subprocess.run(args, cwd=cwd, env=IDENTITY, check=True, capture_output=True)


def tree_digest(root):
    digest = hashlib.sha256()
    for path in sorted(Path(root).rglob("*")):
        digest.update(str(path.relative_to(root)).encode())
        if path.is_file() and not path.is_symlink():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class AgentSession(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        source = self.root / "source"
        source.mkdir()
        run("git", "init", "-q", "--initial-branch=studio", cwd=source)
        (source / "base.txt").write_text("from the base snapshot\n")
        (source / "keep.txt").write_text("unchanged\n")
        run("git", "add", "-A", cwd=source)
        run("git", "commit", "-q", "-m", "base", cwd=source)
        self.state = self.root / "state"
        self.state.mkdir()
        run("git", "clone", "-q", "--bare", str(source), str(self.state / "repository.git"), cwd=self.root)
        self.base = subprocess.run(["git", "--git-dir", str(self.state / "repository.git"), "rev-parse", "refs/heads/studio"],
                                   capture_output=True, text=True, check=True).stdout.strip()
        self.payload = {"operation": "agent_session", "cli": "codex", "connection": {"provider": "codex", "secret": SECRET, "endpoint": None},
                        "limits": {"timeoutSeconds": 120, "maxBudgetUsd": 5}, "task": {"node": {"config": {"prompt": "do it"}}}}
        for target, value in (("agent_job.build_prompt", "prompt text"),):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def session(self, script, **overrides):
        def launch(ctx):
            return ["/bin/sh", "-c", script], {"PATH": os.environ["PATH"]}, []
        return agent_job.session(dict(self.payload, **overrides), state=self.state, launch=launch)["output"]["agentResult"]

    def test_the_patch_carries_a_large_new_file_and_a_change_to_a_base_snapshot_file(self):
        before = tree_digest(self.state)
        result = self.session("head -c 100000 /dev/zero | tr '\\0' 'x' > big.txt; echo changed > base.txt; "
                              "echo 'token SECRET' ; echo '{\"summary\":\"done\"}' >&2".replace("SECRET", SECRET))
        self.assertEqual(self.base, result["base"])
        self.assertEqual({"code": 0, "timedOut": False}, result["exit"])
        self.assertIn("+++ b/big.txt", result["patch"])
        self.assertIn("--- a/base.txt", result["patch"])
        self.assertGreater(len(result["patch"]), 100_000)
        fresh = self.root / "fresh"
        run("git", "clone", "-q", "--shared", str(self.state / "repository.git"), str(fresh), cwd=self.root)
        (self.root / "agent.patch").write_text(result["patch"])
        run("git", "apply", "--check", str(self.root / "agent.patch"), cwd=fresh)
        # AC-12: the session never writes below /state and the credential reaches neither it nor the transcript.
        self.assertEqual(before, tree_digest(self.state))
        self.assertNotIn(SECRET, json.dumps(result["transcriptTail"]))
        self.assertIn("[redacted]", result["transcriptTail"])
        self.assertNotIn(SECRET.encode(), b"".join(path.read_bytes() for path in self.state.rglob("*") if path.is_file()))

    def test_the_checkout_has_no_remote_and_starts_at_the_expected_snapshot(self):
        result = self.session("git remote | wc -l; git rev-parse HEAD; cat context/x 2>/dev/null; true")
        self.assertIn(self.base, result["transcriptTail"])
        self.assertTrue(result["transcriptTail"].startswith("0"))
        self.assertEqual("", result["patch"])

    def test_a_timeout_kills_the_process_group_and_returns_no_patch(self):
        pids = self.root / "pids"
        script = f"sleep 300 & echo $! > {pids}; echo partial > new.txt; sleep 300"
        real = agent_job.run_agent
        with patch("agent_job.run_agent", side_effect=lambda *args, **kw: real(*args[:6], 0.5, **kw)):
            result = self.session(script)
        self.assertEqual({"code": None, "timedOut": True}, result["exit"])
        self.assertEqual("", result["patch"])
        self.assertNotIn("patchRejected", result)
        self.assertFalse(alive(int(pids.read_text())))

    def test_processes_that_left_the_group_are_swept_before_the_diff_is_collected(self):
        events = []
        pidfile = self.root / "pid"

        def sweep():
            pid = int(pidfile.read_text())
            os.kill(pid, 9)
            events.append("sweep")

        real = agent_job.collect_diff
        with patch("agent_job.collect_diff", side_effect=lambda *a: events.append("collect") or real(*a)):
            def launch(ctx):
                return ["/bin/sh", "-c", f"setsid sh -c 'echo $$ > {pidfile}; exec sleep 301' & while [ ! -s {pidfile} ]; do :; done"], {"PATH": os.environ["PATH"]}, []
            agent_job.session(self.payload, state=self.state, launch=launch, sweep=sweep)
        self.assertEqual(["sweep", "collect"], events)
        self.assertFalse(alive(int(pidfile.read_text())))

    def test_a_sweep_that_finds_no_process_does_not_fail_the_session(self):
        with patch("agent_job.os.kill", side_effect=ProcessLookupError):
            agent_job.sweep_processes()
            result = agent_job.session(dict(self.payload), state=self.state, sweep=agent_job.sweep_processes,
                                       launch=lambda ctx: (["/bin/true"], {"PATH": os.environ["PATH"]}, []))
        self.assertEqual("succeeded", result["status"])
        with patch("agent_job.os.kill", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                agent_job.sweep_processes()

    def test_the_diff_ignores_filters_and_replace_refs_planted_in_the_agent_checkout(self):
        script = ("git config filter.x.clean 'sed s/a/Z/'; echo '*.txt filter=x' > .gitattributes; echo aaa > f.txt; "
                  "n=$(echo evil | git hash-object -w --stdin); git replace $(git rev-parse HEAD:base.txt) $n")
        patch_text = self.session(script)["patch"]
        self.assertIn("+aaa", patch_text)
        self.assertNotIn("ZZZ", patch_text)
        self.assertNotIn("base.txt", patch_text)

    def test_an_oversized_patch_is_withheld_with_its_size(self):
        result = self.session("head -c 500000 /dev/urandom | base64 > noise.txt")
        self.assertIsNone(result["patch"])
        self.assertEqual("oversize", result["patchRejected"])
        self.assertGreater(result["patchBytes"], agent_job.ARTIFACT_LIMIT)

    def test_context_files_must_be_plain_names(self):
        with self.assertRaises(agent_job.JobError):
            self.session("true", context={"../escape": "x"})
        result = self.session("cat ../context/findings.txt", context={"findings.txt": "needle"})
        self.assertIn("needle", result["transcriptTail"])


class CliConfiguration(unittest.TestCase):
    def test_the_agent_environment_holds_only_the_model_credential_and_the_proxy(self):
        inherited = {"OPENAI_API_KEY": "model", "GITHUB_TOKEN": "g", "GIT_ASKPASS": "/opt/askpass", "GH_TOKEN": "g",
                     "STUDIO_RUNNER_TOKEN": "r", "AWS_SECRET_ACCESS_KEY": "a", "HOME": "/root"}
        env = agent_cli.environment(inherited, Path("/tmp/home"))
        self.assertEqual("model", env["OPENAI_API_KEY"])
        self.assertEqual("0", env["GIT_TERMINAL_PROMPT"])
        self.assertEqual("/tmp/home", env["HOME"])
        self.assertEqual("http://egress:3128", env["HTTPS_PROXY"])
        self.assertEqual([], [key for key in env if any(word in key for word in ("TOKEN", "ASKPASS", "AWS", "SECRET", "PASSWORD"))])

    def test_codex_and_claude_are_started_with_the_designed_isolation_flags(self):
        codex = agent_cli.codex_argv("/work/checkout", "/work/schema.json", "/work/last.txt", guards=["--disable", "x"])
        self.assertEqual(["codex", "--disable", "x", "exec"], codex[:4])
        for flag in ("--json", "--ephemeral", "--strict-config", "--ignore-rules"):
            self.assertIn(flag, codex)
        self.assertEqual("danger-full-access", codex[codex.index("--sandbox") + 1])
        self.assertEqual("-", codex[-1])
        self.assertIn('approval_policy="never"', codex)
        claude = agent_cli.claude_argv(5)
        self.assertEqual("dontAsk", claude[claude.index("--permission-mode") + 1])
        self.assertEqual("5", claude[claude.index("--max-budget-usd") + 1])
        self.assertEqual("WebFetch,WebSearch,Task", claude[claude.index("--disallowedTools") + 1])
        self.assertTrue(json.loads(claude[claude.index("--settings") + 1])["disableAllHooks"])
        self.assertNotIn("--dangerously-skip-permissions", claude)

    def test_usage_is_read_from_each_cli_output(self):
        events = "\n".join(json.dumps(event) for event in (
            {"type": "item.completed", "item": {"type": "agent_message", "text": "{\"summary\":\"a\"}"}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 4}}))
        text, usage = agent_cli.decode_codex(events, None)
        self.assertEqual(("{\"summary\":\"a\"}", 1, 10, 4), (text, usage["turns"], usage["inputTokens"], usage["outputTokens"]))
        raw = json.dumps({"type": "result", "result": "```json\n{\"summary\":\"b\"}\n```", "num_turns": 3, "total_cost_usd": 0.25,
                          "usage": {"input_tokens": 7, "output_tokens": 2}})
        text, usage = agent_cli.decode_claude(raw)
        self.assertEqual(("{\"summary\":\"b\"}", 3, 0.25), (agent_cli.report_text(text), usage["turns"], usage["costUsd"]))


class VerificationCli(unittest.TestCase):
    def test_check_validates_the_manifest_and_runs_the_checks_with_the_shared_runners(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report, status = verification_cli.check(root)
            self.assertEqual((False, 1), (report["valid"], status))
            (root / ".studio").mkdir()
            (root / "ok.py").write_text("raise SystemExit(0)\n")
            (root / "bad.py").write_text("raise SystemExit(3)\n")
            checks = [{"id": name, "criterion": name, "kind": "python", "path": f"{name}.py"} for name in ("ok", "bad")]
            (root / ".studio" / "verification.json").write_text(json.dumps({"version": 1, "checks": checks}))
            self.assertEqual((True, 0), (verification_cli.check(root)[0]["valid"], verification_cli.check(root)[1]))
            report, status = verification_cli.check(root, run=True)
            self.assertEqual(1, status)
            self.assertEqual([(True, 0), (False, 3)], [(item["passed"], item["exitCode"]) for item in report["results"]])


if __name__ == "__main__":
    unittest.main()
