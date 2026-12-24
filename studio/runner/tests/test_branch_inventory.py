import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import repository
import roles
from common import JobError

LOCAL_PROTOCOLS = ("-c", "protocol.allow=never", "-c", "protocol.file.allow=always")
SECRET = "fixture-secret-token-value"


def run(*args, cwd=None):
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.invalid", "GIT_CONFIG_GLOBAL": "/dev/null"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True).stdout.decode()


class BranchInventory(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.state.mkdir()
        self.remote = self.root / "remote.git"
        self.work = self.root / "work"
        run("init", "--bare", "--initial-branch=main", str(self.remote))
        run("config", "uploadpack.allowFilter", "true", cwd=self.remote)
        run("init", "--initial-branch=main", str(self.work))
        self.commit({"app.py": "print('hi')\n", "README.md": "readme\n"}, "main", "base")
        self.enterContext(patch.multiple(repository, STATE=self.state, BARE=self.state / "repository.git",
                                         REMOTE_PROTOCOLS=LOCAL_PROTOCOLS))

    def commit(self, files, branch, message, start="main", date="2026-12-01T00:00:00+00:00"):
        if branch != "main":
            run("checkout", "-B", branch, start, cwd=self.work)
        for name, content in files.items():
            (self.work / name).write_text(content)
            run("add", name, cwd=self.work)
        run("commit", "-m", message, "--date", date, cwd=self.work)
        run("push", "--force", str(self.remote), f"{branch}:refs/heads/{branch}", cwd=self.work)
        if branch != "main":
            run("checkout", "main", cwd=self.work)

    def capture(self, connections=()):
        source = {"kind": "git", "location": self.remote.as_uri(), "ref": "main"}
        repository.capture_source({"source": source, "connections": list(connections)}, io.BytesIO(), self.root)
        return json.loads((self.state / "branches.json").read_text())

    def test_inventory_lists_differing_branches_newest_first(self):
        self.commit({"app.py": "print('hi')\n", "extra.py": "x = 1\n"}, "older", "o", date="2026-11-01T00:00:00+00:00")
        self.commit({"newer.py": "y = 2\n"}, "feature/newer", "n", date="2026-12-10T00:00:00+00:00")
        run("push", str(self.remote), "main:refs/heads/same", cwd=self.work)
        data = self.capture()
        self.assertEqual((data["status"], data["reason"], data["target"], data["truncated"]), ("ok", None, "main", False))
        self.assertEqual([(b["id"], b["name"]) for b in data["branches"]], [("branch-1", "feature/newer"), ("branch-2", "older")])
        self.assertEqual(data["branches"][1]["paths"], ["extra.py"])
        self.assertEqual(data["branches"][0]["differing"], 1)
        self.assertRegex(data["branches"][0]["revision"], r"^[0-9a-f]{40}$")
        self.assertEqual(repository.branch_inventory(), data)

    def test_no_other_branch_is_none_and_absent_without_capture(self):
        self.assertEqual(repository.branch_inventory(), {"version": 1, "status": "absent"})
        self.assertEqual(self.capture()["status"], "none")

    def test_more_than_fifty_heads_is_truncated_and_keeps_ten(self):
        for index in range(60):
            run("push", str(self.remote), f"main:refs/heads/h{index:02d}", cwd=self.work)
            self.commit({f"f{index}.txt": "x\n"}, f"h{index:02d}", "c", date=f"2026-10-{index % 28 + 1:02d}T00:00:00+00:00")
        data = self.capture()
        self.assertEqual((data["status"], data["truncated"], len(data["branches"])), ("ok", True, 10))

    def test_failures_leave_capture_successful_and_unavailable(self):
        self.commit({"a.py": "a\n"}, "other", "o")
        original = repository.inventory_git

        def refuse(*args, **kwargs):
            if "fetch" in args:
                raise JobError("Git could not access the run snapshot.")
            return original(*args, **kwargs)

        with patch.object(repository, "inventory_git", side_effect=refuse):
            data = self.capture()
        self.assertEqual((data["status"], data["reason"], data["branches"]), ("unavailable", "git_error", []))
        self.assertTrue((self.state / "source.json").exists())
        self.assertFalse((self.state / "branches.git").exists())

    def test_timeout_is_reported(self):
        original = repository.bare

        def slow(*args, **kwargs):
            if "ls-remote" in args:
                raise subprocess.TimeoutExpired("git", 30)
            return original(*args, **kwargs)

        with patch.object(repository, "bare", side_effect=slow):
            self.assertEqual(self.capture()["reason"], "timeout")

    def test_oversized_pack_is_unavailable(self):
        self.commit({"a.py": "a\n"}, "other", "o")
        with patch.object(repository, "POOL_LIMIT", 1):
            data = self.capture()
        self.assertEqual((data["status"], data["reason"]), ("unavailable", "too_large"))
        self.assertFalse((self.state / "branches.git").exists())

    def test_reference_context_never_contacts_the_remote_for_filtered_blobs(self):
        self.commit({"big.txt": "B" * 70_000, "small.txt": "needle\n", "app.py": "print('other')\n"}, "other", "o")
        data = self.capture()
        target = repository.snapshot()
        entry, text = repository.reference_context("branch-1", 30_000, target)
        self.assertEqual(entry["name"], "other")
        self.assertIn("--- Reference file small.txt ---\nneedle", text)
        self.assertIn("--- Reference file app.py ---\nprint('other')", text)
        self.assertIn("--- Reference file big.txt (not fetched: >64 KB) ---", text)
        self.assertNotIn("BBBB", text)
        # The remote is gone and its URL is unset: reading must not need either.
        config = (self.state / "branches.git" / "config").read_text()
        self.assertNotIn("url", config)
        self.remote.rename(self.root / "moved.git")
        entry, again = repository.reference_context("branch-1", 30_000, target)
        self.assertEqual(again, text)
        self.assertEqual(data["branches"][0]["revision"], entry["revision"])
        with self.assertRaises(JobError):
            repository.reference_context("branch-9", 30_000, target)
        with self.assertRaises(JobError):
            repository.reference_context("branch-1", 30_000, "0" * 40)

    def test_incident_layout_fits_in_full_and_overflow_is_listed(self):
        shop = "".join(f"def f{i}():\n    return {i}\n" for i in range(1400))[:17_307]
        acceptance = "".join(f"def t{i}():\n    assert {i}\n" for i in range(1000))[:12_457]
        (self.work / ".studio" / "acceptance").mkdir(parents=True)
        self.commit({"_shop.py": shop, "shop.py": "x = 1\n" * 700, "README.md": "r" * 1416,
                     ".studio/acceptance/test_shop.py": acceptance}, "other", "o")
        self.capture()
        target = repository.snapshot()
        _, text = repository.reference_context("branch-1", roles.CODER_REFERENCE_BUDGET, target)
        self.assertIn(f"--- Reference file _shop.py ---\n{shop}\n", text)
        self.assertIn(f"--- Reference file .studio/acceptance/test_shop.py ---\n{acceptance}\n", text)
        self.assertNotIn("not fetched", text)
        # Source comes before tests and docs; what exceeds the budget is named, not silently dropped.
        self.assertLess(text.index("--- Reference file _shop.py"), text.index("--- Reference file README.md"))
        _, small = repository.reference_context("branch-1", 20_000, target)
        self.assertLessEqual(len(small.encode()), 20_000)
        self.assertIn(f"--- Reference file _shop.py ---\n{shop}", small)
        self.assertIn("--- Reference file .studio/acceptance/test_shop.py (not shown: budget) ---", small)

    def test_reference_context_stays_within_any_budget_with_multibyte_paths(self):
        files = {f"{index:03d}-" + "\U0001f600" * 20 + ".txt": "x\n" for index in range(120)}
        self.commit(files, "other", "o")
        self.capture()
        for budget in (0, 40, 200, 1000, 16_000):
            _, text = repository.reference_context("branch-1", budget, repository.snapshot())
            self.assertLessEqual(len(text.encode()), budget)
        self.assertGreater(len(text), 100)

    def test_expired_discovery_deadline_is_a_timeout(self):
        self.commit({"a.py": "a\n"}, "other", "o")
        with patch.object(repository, "DISCOVERY_SECONDS", 0):
            data = self.capture()
        self.assertEqual((data["status"], data["reason"]), ("unavailable", "timeout"))
        self.assertTrue((self.state / "source.json").exists())

    def test_no_credential_is_written_to_state(self):
        self.commit({"a.py": "a\n"}, "other", "o")
        connection = {"provider": "github", "secret": SECRET, "authMode": "key", "endpoint": None}
        with patch.object(repository, "credential_environment", return_value={"STUDIO_GIT_PASSWORD": SECRET}):
            self.assertEqual(self.capture([connection])["status"], "ok")
        files = [path for path in self.state.rglob("*") if path.is_file()]
        self.assertIn(self.state / "branches.json", files)
        for path in files:
            self.assertNotIn(SECRET.encode(), path.read_bytes(), path)

    def test_reference_records_round_trip(self):
        self.assertIsNone(repository.recorded_reference("coder"))
        entry = {"id": "branch-1", "name": "other", "revision": "a" * 40}
        repository.record_reference("coder", entry)
        repository.record_reference("other-node", entry | {"id": "branch-2"})
        self.assertEqual(repository.recorded_reference("coder"), entry)
        self.assertEqual(len(repository.recorded_references()), 2)


if __name__ == "__main__":
    unittest.main()
