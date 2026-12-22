"""Parse all provider and deployment combinations emitted by Studio."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml


class DeploymentYamlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).parent / "bin/Debug/net10.0/Studio.ExternalFixtures.dll"
        exported = subprocess.check_output(["dotnet", str(path), "deployment-yaml"], text=True)
        cls.templates = json.loads(exported)

    def test_all_provider_and_mode_combinations(self):
        modes = ("kubernetes", "compose", "ssh")
        self.assertEqual({f"{provider}:{mode}" for provider in ("github", "azure") for mode in modes},
                         set(self.templates))
        for name, source in self.templates.items():
            with self.subTest(name=name):
                provider, mode = name.split(":")
                parsed = yaml.load(source, Loader=yaml.BaseLoader)
                if provider == "github":
                    self.assertEqual("true", parsed["on"]["workflow_dispatch"]["inputs"]["studio_revision"]["required"])
                    self.assertEqual("read", parsed["permissions"]["contents"])
                    steps = parsed["jobs"]["deploy"]["steps"]
                    deploy = steps[-1]
                    self.assertEqual("${{ inputs.studio_revision }}", deploy["env"]["STUDIO_REQUESTED_SHA"])
                    script = deploy["run"]
                    secret = "${{ secrets.STAGING_KEY }}"
                else:
                    self.assertEqual("none", parsed["trigger"])
                    self.assertEqual("studio_revision", parsed["parameters"][0]["name"])
                    steps = parsed["jobs"][0]["strategy"]["runOnce"]["deploy"]["steps"]
                    deploy = steps[-1]
                    self.assertEqual("${{ parameters.studio_revision }}", deploy["env"]["STUDIO_REQUESTED_SHA"])
                    script = deploy["bash"]
                    secret = "$(STAGING_KEY)"
                self.assertIn("git rev-parse HEAD", script)
                subprocess.run(["bash", "-n"], input=script, text=True, check=True)
                if mode == "kubernetes":
                    self.assertIn("kubectl --context 'cluster-stage' --namespace 'project-stage' apply", script)
                if mode == "compose":
                    self.assertIn("docker compose --project-name 'project-stage' -f './deploy.yml' up -d --build 'web'", script)
                    if provider == "github":
                        self.assertEqual("true", steps[-2]["with"]["clean"])
                        self.assertEqual("${{ github.sha }}", steps[-2]["with"]["ref"])
                    else:
                        self.assertEqual("true", steps[-2]["clean"])
                        self.assertEqual("$(Build.SourcesDirectory)", deploy["workingDirectory"])
                if mode == "ssh":
                    self.assertEqual(secret, deploy["env"]["STUDIO_SSH_KEY"])
                    self.assertIn("StrictHostKeyChecking=yes", script)
                    self.assertIn("[staging.example.com]:2222 ssh-ed25519", script)
                    self.assertIn("'/srv/deploy.sh' '$STUDIO_REQUESTED_SHA'", script)
                else:
                    self.assertNotIn("STUDIO_SSH_KEY", deploy["env"])

    def test_compose_executes_only_from_the_verified_checkout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            checkout.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit",
                            "--allow-empty", "-qm", "Verified commit"], cwd=checkout, check=True)
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
            docker = root / "docker"
            docker.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$PWD" "$@"\n', encoding="utf-8")
            docker.chmod(0o700)
            base_env = {**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"]}
            for provider in ("github", "azure"):
                with self.subTest(provider=provider):
                    template = yaml.load(self.templates[f"{provider}:compose"], Loader=yaml.BaseLoader)
                    if provider == "github":
                        steps = template["jobs"]["deploy"]["steps"]
                        script = steps[0]["run"] + "\n" + steps[-1]["run"]
                    else:
                        script = template["jobs"][0]["strategy"]["runOnce"]["deploy"]["steps"][-1]["bash"]
                    for checkout_matches, requested_matches in ((True, True), (False, True), (True, False)):
                        with self.subTest(checkout_matches=checkout_matches, requested_matches=requested_matches):
                            actual = sha if checkout_matches else "b" * 40
                            requested = actual if requested_matches else "c" * 40
                            env = {**base_env, "GITHUB_SHA": actual, "BUILD_SOURCEVERSION": actual, "STUDIO_REQUESTED_SHA": requested}
                            run = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=checkout, env=env,
                                                 capture_output=True, text=True)
                            if checkout_matches and requested_matches:
                                self.assertEqual(0, run.returncode, run.stderr)
                                self.assertEqual([str(checkout), "compose", "--project-name", "project-stage", "-f", "./deploy.yml",
                                                  "up", "-d", "--build", "web"], run.stdout.splitlines())
                            else:
                                self.assertNotEqual(0, run.returncode)
                                self.assertEqual("", run.stdout)


if __name__ == "__main__":
    unittest.main()
