import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import job
import project_context
import repository
import roles

CONVENTIONS = "Studio conventions: always use tabs."
AGENTS = "Repository rule: keep controllers thin."
TASK = "Please add a Python CLI tool that prints the report."


def added_file(name, content):
    return (f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
            f"@@ -0,0 +1 @@\n+{content}\n")


def context(locked=True, language="dotnet", conventions=CONVENTIONS, memory=None):
    return {"version": 1, "record": {
        "stack": {"language": language, "framework": "aspnetcore", "version": "8", "locked": locked},
        "buildCommand": "dotnet build", "testCommand": "dotnet test", "conventions": conventions,
        "source": "manual", "updatedAt": "2026-12-24T00:00:00Z"},
        "memory": memory or {"mode": "recent", "entries": []}}


class ProjectContextCases(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.count = 0
        self.source = {"kind": "local", "location": "fixture"}

    def new_repo(self, files):
        """Create a fixture snapshot repository with the given files and make it the current state."""
        self.count += 1
        state = self.work / f"state{self.count}"
        state.mkdir()
        self.enterContext(patch.multiple(repository, STATE=state, BARE=state / "repository.git"))
        transfer = io.BytesIO()
        with tarfile.open(fileobj=transfer, mode="w") as archive:
            for name, content in files.items():
                body = content.encode()
                member = tarfile.TarInfo(name)
                member.mode, member.size = 0o644, len(body)
                archive.addfile(member, io.BytesIO(body))
        transfer.seek(0)
        scratch = self.work / f"import{self.count}"
        scratch.mkdir()
        return repository.capture_source({"source": self.source}, transfer, scratch)

    def dispatch(self, node_type, config, extra=None, reply=""):
        node = {"id": node_type, "type": node_type, "config": config}
        payload = {"node": node, "source": self.source, "previous": {}, "input": {"description": TASK}} | (extra or {})
        with tempfile.TemporaryDirectory(dir=self.work) as directory, \
                patch.object(roles, "invoke_role", return_value=(reply, [])) as invoke:
            result = job.dispatch(payload, io.BytesIO(), Path(directory))
        return result, (invoke.call_args.args[1] if invoke.called else None)

    def coder(self, projectContext=None, diff=None):
        extra = {"projectContext": projectContext} if projectContext else None
        return self.dispatch("coder", {"agent": "codex", "prompt": TASK}, extra,
                             diff or added_file("notes.txt", "x"))

    def review(self, projectContext, justification=None, verdict="approve"):
        reply = {"verdict": verdict, "summary": "Looks fine.", "findings": []}
        if justification is not None:
            reply["stackChangeJustification"] = justification
        extra = {"projectContext": projectContext} if projectContext else None
        return self.dispatch("reviewer", {"agent": "claude", "prompt": "Review it."}, extra, json.dumps(reply))

    def test_repo_instruction_file_replaces_conventions_but_facts_stay(self):
        """PM-1-1"""
        self.new_repo({"App.csproj": "<Project/>", "Program.cs": "class P {}", "AGENTS.md": AGENTS})
        _, prompt = self.coder(context())
        self.assertIn(AGENTS, prompt)
        self.assertIn(project_context.CONVENTIONS_LABEL, prompt)
        self.assertIn('"language": "dotnet"', prompt)
        self.assertIn('"testCommand": "dotnet test"', prompt)
        self.assertNotIn(CONVENTIONS, prompt)
        self.new_repo({"App.csproj": "<Project/>", "Program.cs": "class P {}"})
        _, prompt = self.coder(context())
        self.assertIn(CONVENTIONS, prompt)
        self.assertNotIn(project_context.CONVENTIONS_LABEL, prompt)

    def test_locked_stack_overrides_contradicting_repo_file_and_prompts_state_the_rule(self):
        """PM-1-L"""
        contradiction = "This project is written in Python with FastAPI."
        self.new_repo({"App.csproj": "<Project/>", "CLAUDE.md": contradiction})
        _, coder_prompt = self.coder(context())
        self.assertIn(contradiction, coder_prompt)
        self.assertIn("overrides any contradicting statement in the repository instruction files", coder_prompt)
        self.assertIn("locked to dotnet aspnetcore 8", coder_prompt)
        self.assertIn("Do not introduce another language or framework unless the task explicitly requires it", coder_prompt)
        _, review_prompt = self.review(context())
        self.assertIn("overrides any contradicting statement", review_prompt)
        self.assertIn("stackChangeJustification", review_prompt)
        # Unlocked: the stack detected from the manifests is stated, with no Studio record needed.
        self.new_repo({"go.mod": "module x", "main.go": "package main"})
        _, prompt = self.coder()
        self.assertIn("detected from the snapshot manifests, is go", prompt)
        self.assertNotIn("Studio project record", prompt)

    def test_added_foreign_stack_files_turn_approval_into_request_changes(self):
        """PM-1-2"""
        self.new_repo({"App.csproj": "<Project/>", "Program.cs": "class P {}"})
        diff = added_file("app.py", "print(1)") + added_file("requirements.txt", "click")
        self.assertEqual(self.coder(context(), diff)[0]["status"], "succeeded")
        result, _ = self.review(context())
        output = result["output"]
        self.assertEqual((result["status"], output["verdict"]), ("failed", "request_changes"))
        self.assertEqual(output["stackLock"], {"status": "violation", "files": ["app.py", "requirements.txt"]})
        self.assertTrue(any("Stack lock violation" in finding and "app.py" in finding for finding in output["findings"]))
        self.assertIn("request_changes", output["artifacts"][0]["content"])
        self.assertFalse(repository.has_review(output["snapshot"]))

        accepted, _ = self.review(context(), justification="add a Python CLI tool that prints")
        self.assertEqual((accepted["status"], accepted["output"]["verdict"]), ("succeeded", "approve"))
        self.assertEqual(accepted["output"]["stackLock"]["status"], "justified")
        self.assertTrue(repository.has_review(output["snapshot"]))

    def test_invented_or_short_justification_is_rejected(self):
        self.new_repo({"App.csproj": "<Project/>"})
        self.coder(context(), added_file("app.py", "print(1)"))
        for quote in ("migrate everything to Python please", "Python CLI", "", 7):
            with self.subTest(quote=quote):
                result, _ = self.review(context(), justification=quote)
                self.assertEqual(result["output"]["verdict"], "request_changes")
                self.assertEqual(result["output"]["stackLock"]["status"], "violation")

    def test_studio_directory_and_unlocked_projects_are_exempt(self):
        self.new_repo({"App.csproj": "<Project/>"})
        self.coder(context(), added_file(".studio/acceptance/check.py", "assert True"))
        result, _ = self.review(context())
        self.assertEqual(result["output"]["stackLock"], {"status": "ok", "files": []})
        self.assertEqual(result["status"], "succeeded")
        self.new_repo({"App.csproj": "<Project/>"})
        self.coder(context(locked=False), added_file("app.py", "print(1)"))
        result, _ = self.review(context(locked=False))
        self.assertEqual(result["status"], "succeeded")
        self.assertNotIn("stackLock", result["output"])

    def test_staff_gets_record_and_history_without_repo_files_within_budget(self):
        memory = {"mode": "recent", "entries": [
            {"id": "m1", "approvedAt": "2026-12-01", "summary": "Added the report endpoint." + " x" * 4000}]}
        packet = {"projectContext": context(memory=memory)}
        block = project_context.assemble(packet, None, "staff")["block"]
        self.assertIn(CONVENTIONS, block)
        self.assertIn(project_context.HISTORY_LABEL, block)
        self.assertNotIn(project_context.CONVENTIONS_LABEL, block)
        self.assertEqual(project_context.assemble({}, None, "staff")["block"], "")
        with self.assertRaises(roles.JobError):
            project_context.assemble({"projectContext": {"version": 2}}, None, "staff")

    def project_text(self, prompt):
        """The block, stack rule and snapshot context of a coder prompt, as emitted."""
        start = prompt.index("# Project context")
        rule = prompt.index("Technology stack rule:")
        return len(prompt[start:].encode()) + len(prompt[rule:prompt.index("\n\n", rule)].encode())

    def test_escaped_instruction_files_stay_within_the_unchanged_prompt_budgets(self):
        hostile = {"control": "\x01" * 10_000, "quotes": '"\\\n' * 4_000}
        filler = {f"src/File{index}.cs": "// " + "x" * 11_000 for index in range(12)}
        record = context(conventions="\x01" * 2_000)
        record["record"]["buildCommand"] = '"' * 500
        for name, agents in hostile.items():
            self.new_repo({"App.csproj": "<Project/>", "AGENTS.md": agents, "CLAUDE.md": agents,
                           ".studio/project.md": agents, ".github/copilot-instructions.md": agents} | filler)
            with self.subTest(name=name):
                _, prompt = self.coder(record)
                self.assertLessEqual(self.project_text(prompt), 42_000)
                self.assertIn("[Excerpt truncated]", prompt)
                board = repository.STATE / "councils"
                with patch.object(roles, "council_call"), self.assertRaises(roles.JobError):
                    roles.council({"node": {"id": "c", "type": "council", "config": {"prompt": "Decide."}},
                                   "input": {}, "previous": {}, "projectContext": record})
                evidence = next(board.glob("*/source-context.txt")).read_text()
                self.assertLessEqual(len(evidence.encode()), 30_000)
                (next(board.glob("*/source-context.txt")).parent / "brief.md").unlink()

    def test_instruction_files_render_once_and_the_other_instruction_paths_are_read(self):
        marker = "UNIQUE-MARKER-4821"
        self.new_repo({"App.csproj": "<Project/>", "AGENTS.md": marker,
                       ".github/copilot-instructions.md": "Copilot rule 77.", ".studio/project.md": "Studio file rule 88."})
        _, prompt = self.coder(context())
        self.assertEqual(prompt.count(marker), 1)
        self.assertIn("Copilot rule 77.", prompt)
        self.assertIn("Studio file rule 88.", prompt)
        self.assertIn("--- Source file App.csproj ---", prompt)
        self.assertIn("\nAGENTS.md", prompt)  # still listed among the tracked paths

    def test_priority_covers_other_ecosystems_manifests(self):
        for name in ("pyproject.toml", "requirements-dev.txt", "go.mod", "Cargo.toml", "pom.xml", "global.json",
                     "Directory.Build.props", "src/App.fsproj"):
            self.assertLess(repository.context_priority(name), repository.context_priority("src/other.cs"))

    def test_renames_nested_studio_and_uppercase_extensions(self):
        self.new_repo({"App.csproj": "<Project/>", "tools/gen.py": "print('generate a stable report')\n" * 5})
        revision = repository.snapshot()
        directory = repository.checkout(self.work / "move")
        repository.git("mv", "tools/gen.py", "scripts/gen.py", cwd=directory) if (directory / "scripts").mkdir() is None else None
        repository.git("commit", "-m", "move", cwd=directory)
        moved = repository.git("rev-parse", "HEAD", cwd=directory).stdout.decode().strip()
        repository.bare("fetch", directory, "HEAD")
        record = context()["record"]
        self.assertEqual(project_context.stack_check(revision, moved, record), {"status": "ok", "files": []})
        # A rename into another ecosystem is not exempt.
        repository.git("mv", "scripts/gen.py", "scripts/gen.cs", cwd=directory)
        repository.git("commit", "-m", "cs", cwd=directory)
        cs = repository.git("rev-parse", "HEAD", cwd=directory).stdout.decode().strip()
        repository.bare("fetch", directory, "HEAD")
        self.assertEqual(project_context.stack_check(moved, cs, record)["status"], "ok")
        repository.git("mv", "scripts/gen.cs", "scripts/Tool.PY", cwd=directory)
        repository.git("commit", "-m", "py", cwd=directory)
        py = repository.git("rev-parse", "HEAD", cwd=directory).stdout.decode().strip()
        repository.bare("fetch", directory, "HEAD")
        self.assertEqual(project_context.stack_check(cs, py, record), {"status": "violation", "files": ["scripts/Tool.PY"]})
        self.assertEqual(project_context.file_ecosystem("x/.studio/a.py"), "python")

    def test_nested_studio_directory_is_not_exempt(self):
        self.new_repo({"App.csproj": "<Project/>"})
        self.coder(context(), added_file("x/.studio/a.py", "print(1)"))
        self.assertEqual(self.review(context())[0]["output"]["stackLock"],
                         {"status": "violation", "files": ["x/.studio/a.py"]})

    def test_justification_ignores_line_breaks_and_unicode_composition(self):
        sources = ({"description": "Please add a Python\n  CLI tool that prints the café report."},)
        accepted = project_context.justification_accepted
        self.assertTrue(accepted("add a Python CLI tool that prints the cafe\u0301 report", *sources))
        self.assertFalse(accepted("add a Python CLI tool that prints the tea report", *sources))
        self.assertFalse(accepted("Python  CLI\n tool", *sources))


if __name__ == "__main__":
    unittest.main()
