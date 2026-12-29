import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import egress
import job
import packages
import roles
import verification_cli
from common import JobError

MANIFEST = '{"version":1,"checks":[{"id":"a","criterion":"c","kind":"dotnet-run","path":"A.csproj"}]}'
EXIT_WITH_FILE = "import pathlib,sys; pathlib.Path(sys.argv[1], 'nuget').mkdir(exist_ok=True); sys.exit(0)"


class Registries(unittest.TestCase):
    def test_only_nuget_is_accepted_and_empty_turns_the_feature_off(self):
        self.assertEqual(("nuget",), packages.parse_registries("nuget"))
        self.assertEqual(("nuget",), packages.parse_registries(" NuGet, nuget "))
        self.assertEqual((), packages.parse_registries(""))
        with self.assertRaisesRegex(ValueError, "not supported yet"):
            packages.parse_registries("nuget,npm")
        with self.assertRaisesRegex(ValueError, "Unknown package registry"):
            packages.parse_registries("example")

    def test_hosts_are_exact_443_entries_without_the_private_form(self):
        hosts = packages.registry_hosts(("nuget",))
        self.assertEqual(["api.nuget.org", "globalcdn.nuget.org"], hosts)
        self.assertEqual({host: {"port": 443, "private": False} for host in hosts}, egress.parse_allowlist(hosts))

    def test_offline_overlay_and_restore_environment(self):
        overlay = packages.offline_environment()
        self.assertEqual("/packages/nuget", overlay["RestoreFallbackFolders"])
        self.assertEqual("/packages/nuget", overlay["RestoreSources"])
        self.assertEqual("false", overlay["NuGetAudit"])
        self.assertTrue(overlay["NUGET_PACKAGES"].startswith("/tmp/"))
        env = packages.restore_environment({"PATH": "/bin", "HOME": "/tmp/home"})
        self.assertEqual("http://egress:3128", env["HTTPS_PROXY"])
        self.assertEqual("/packages/nuget", env["NUGET_PACKAGES"])


    def test_prompts_follow_the_configured_registries(self):
        self.assertEqual(roles.VERIFICATION_PROMPT, roles.verification_prompt(()))
        self.assertIn("offline", roles.verification_prompt(()))
        self.assertNotIn("nuget.org", roles.verification_prompt(()))
        self.assertIn("restores NuGet packages", roles.verification_prompt(("nuget",)))
        self.assertIn("do not try to reach the network", roles.AGENT_OFFLINE)
        self.assertIn("nuget.org", roles.AGENT_NUGET)


class Restore(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checkout = self.root / "checkout"
        (self.checkout / ".studio").mkdir(parents=True)
        (self.checkout / "A.csproj").write_text("<Project/>")
        (self.checkout / ".studio" / "verification.json").write_text(MANIFEST)
        self.folder = self.root / "packages"
        self.folder.mkdir()
        self.payload = {"operation": "restore_packages", "source": {"kind": "empty", "location": ""},
                        "registries": ["nuget"], "proxy": packages.PROXY, "connections": []}
        for name, value in (("ensure_source", None), ("snapshot", "a" * 40), ("checkout", self.checkout)):
            self.enterContext(patch(f"repository.{name}", return_value=value))
        self.work = self.root / "work"
        self.work.mkdir()

    def run_restore(self, child="pass", wait=lambda _address: None):
        argv = lambda project: [sys.executable, "-c", child + "\nimport sys", str(project)]  # noqa: E731
        with patch.object(packages, "restore_argv", side_effect=argv):
            return packages.restore(self.payload, self.work, {"PATH": os.environ["PATH"]}, folder=self.folder, wait=wait)

    def test_a_clean_restore_reports_evidence_and_a_log(self):
        result = self.run_restore("print('Restored A.csproj')")
        self.assertEqual("succeeded", result["status"])
        evidence = result["output"]["packageRestore"]
        self.assertEqual(("restored", ["A.csproj"], ["nuget"]), (evidence["status"], evidence["projects"], evidence["registries"]))
        self.assertEqual("a" * 40, result["output"]["snapshot"])
        self.assertIn("Restored A.csproj", result["output"]["artifacts"][0]["content"])

    def test_the_nuget_folder_exists_even_when_nothing_was_downloaded(self):
        result = self.run_restore("print('Nothing to restore')")
        self.assertEqual("restored", result["output"]["packageRestore"]["status"])
        self.assertTrue((self.folder / "nuget").is_dir())

    def test_only_a_failure_of_the_forced_source_is_infrastructure(self):
        other = ("error NU1301: Unable to load the service index for source "
                 "https://pkgs.dev.azure.com/org/_packaging/feed/nuget/v3/index.json.")
        failed = self.run_restore(f"print({other!r}); raise SystemExit(1)")
        self.assertEqual(("package_restore_failed", 1), (failed["output"]["errorCode"], failed["output"]["exitCode"]))
        self.assertEqual("verification_unavailable", packages.classify(
            f"error NU1301: Unable to load the service index for source {packages.NUGET_SOURCE}.")[0])
        self.assertEqual("verification_unavailable", packages.classify(
            "error NU1301: Unable to load the service index ... from remote source "
            "'https://api.nuget.org/v3-flatcontainer/x/index.json'")[0])

    def test_directories_and_links_count_toward_the_entry_limit(self):
        child = (f"import os; [os.mkdir(os.path.join({str(self.folder)!r}, 'd%d' % i)) for i in range(3)]; "
                 f"os.symlink('x', os.path.join({str(self.folder)!r}, 'link'))")
        with patch.object(packages, "MAX_FILES", 3), patch.object(packages, "WATCH_INTERVAL", 3600):
            result = self.run_restore(child)
        self.assertEqual("verification_unavailable", result["output"]["errorCode"])

    def test_size_is_allocated_blocks(self):
        (self.folder / "f").write_bytes(b"x")
        size, entries = packages.usage(self.folder)
        self.assertGreaterEqual(size, 512)
        self.assertEqual(1, entries)

    def test_the_restore_argument_vector_forces_the_nuget_source(self):
        argv = packages.restore_argv(Path("A.csproj"))
        self.assertEqual(["dotnet", "restore", "A.csproj", "--source", packages.NUGET_SOURCE, "--disable-build-servers"], argv)

    def test_nothing_to_restore_is_skipped_without_touching_the_network(self):
        (self.checkout / ".studio" / "verification.json").write_text(MANIFEST.replace("dotnet-run", "python").replace("A.csproj", "A.py"))
        (self.checkout / "A.py").write_text("")
        unreachable = patch.object(packages, "run_restore", side_effect=AssertionError)
        with unreachable:
            skipped = self.run_restore(wait=lambda _address: self.fail("proxy used"))
            (self.checkout / ".studio" / "verification.json").write_text("not json")
            invalid = self.run_restore(wait=lambda _address: self.fail("proxy used"))
        for result in (skipped, invalid):
            self.assertEqual(("succeeded", "skipped"), (result["status"], result["output"]["packageRestore"]["status"]))

    def test_package_errors_are_repairable_and_registry_outages_are_infrastructure(self):
        failed = self.run_restore("print('error NU1101: Unable to find package X.'); raise SystemExit(1)")
        self.assertEqual(("failed", "package_restore_failed", 1), (failed["status"], failed["output"]["errorCode"], failed["output"]["exitCode"]))
        self.assertIn("Only packages from nuget.org", failed["output"]["summary"])
        self.assertIn("NU1101", failed["output"]["artifacts"][0]["content"])
        self.assertEqual("failed", failed["output"]["packageRestore"]["status"])
        outage = self.run_restore("print('error NU1301: Unable to load the service index for source https://api.nuget.org/v3/index.json.'); raise SystemExit(1)")
        self.assertEqual("verification_unavailable", outage["output"]["errorCode"])
        self.assertNotIn("exitCode", outage["output"])

    def test_a_proxy_that_is_not_ready_is_infrastructure(self):
        def not_ready(_address):
            raise JobError("The egress sidecar did not become ready.")
        result = self.run_restore(wait=not_ready)
        self.assertEqual(("failed", "verification_unavailable"), (result["status"], result["output"]["errorCode"]))

    def test_the_time_limit_is_infrastructure(self):
        with patch.object(packages, "RESTORE_SECONDS", 0):
            result = self.run_restore()
        self.assertEqual("verification_unavailable", result["output"]["errorCode"])
        self.assertIn("time limit", result["output"]["summary"])

    def test_the_cache_limit_kills_the_restore_process_group(self):
        child = f"import pathlib,time; pathlib.Path({str(self.folder)!r}, 'big').write_text('x'); time.sleep(600)"
        with patch.object(packages, "MAX_FILES", 0), patch.object(packages, "WATCH_INTERVAL", 0.01):
            result = self.run_restore(child)
        self.assertEqual(("failed", "verification_unavailable"), (result["status"], result["output"]["errorCode"]))
        self.assertIn("exceeded its limit", result["output"]["summary"])

    def test_the_final_check_catches_writes_after_the_last_measurement(self):
        child = f"import pathlib; pathlib.Path({str(self.folder)!r}, 'big').write_text('x')"
        with patch.object(packages, "MAX_BYTES", 0), patch.object(packages, "WATCH_INTERVAL", 3600):
            result = self.run_restore(child)
        self.assertEqual("verification_unavailable", result["output"]["errorCode"])

    def test_requests_for_other_registries_or_proxies_are_refused(self):
        for change in ({"registries": ["npm"]}, {"registries": []}, {"proxy": {"host": "example.com", "port": 3128}}):
            with self.subTest(change=change), self.assertRaisesRegex(JobError, "invalid"):
                packages.restore(dict(self.payload, **change), self.work, {}, folder=self.folder)


class TestJobEnvironment(unittest.TestCase):
    def test_only_a_restored_cache_changes_the_verification_environment(self):
        for cache, expected in ((True, packages.offline_environment()), (False, None)):
            payload = {"node": {"config": {"recipe": "project"}}, "packageCache": cache}
            with self.subTest(cache=cache), tempfile.TemporaryDirectory() as work, \
                    patch("repository.snapshot", return_value="a" * 40), \
                    patch("repository.checkout", return_value=Path(work)), \
                    patch("verification.definitions", return_value=[]), \
                    patch.object(job, "verification_outcome", return_value={}) as outcome:
                job.test_node(payload, Path(work))
            env = outcome.call_args.args[4]
            self.assertEqual(expected, None if env is None else {key: env[key] for key in expected})

    def test_the_agent_self_check_uses_the_session_proxy_and_cache(self):
        session = {"HOME": "/tmp/agent", "NUGET_PACKAGES": "/tmp/agent/.nuget/packages", "HTTPS_PROXY": "http://egress:3128"}
        secrets = {"OPENAI_API_KEY": "secret", "CODEX_HOME": "/x", "ANTHROPIC_API_KEY": "secret"}
        calls = []
        check = {"id": "a", "criterion": "c", "kind": "python", "path": "a.py"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, session | secrets), \
                patch.object(job, "run_command", side_effect=lambda *args: calls.append(args[4]) or 0):
            (Path(directory) / "a.py").write_text("")
            verification_cli.run_checks(Path(directory), [check])
        self.assertEqual(session, {key: calls[0][key] for key in session})
        self.assertEqual("/opt/dotnet", calls[0]["DOTNET_ROOT"])
        self.assertFalse(set(secrets) & set(calls[0]))
