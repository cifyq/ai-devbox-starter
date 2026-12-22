import json
import os
import re
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
PROJECT = "studio-plan-test"
JOB_IMAGE = f"{PROJECT}-studio-job:local"
STUDIO_TARGETS = {"studio", "studio-job", "studio-runner"}
COMPOSE = ("compose", "--env-file", os.devnull, "--project-name", PROJECT, "--file", "docker-compose.yml")


class ComposeBuildTests(unittest.TestCase):
    def docker(self, *args, input_text=None, fresh=None):
        env = os.environ.copy()
        env.pop("DEVBOX_FRESH_BUILD", None)
        if fresh is not None:
            env["DEVBOX_FRESH_BUILD"] = fresh

        command = ("docker", *args)
        result = subprocess.run(command, cwd=ROOT, env=env, input=input_text,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, f"{' '.join(command)}\n{result.stderr}")
        return result.stdout

    def build_plan(self, *args, fresh=None):
        compose_plan = self.docker(*COMPOSE, "build", "--print", *args, fresh=fresh)
        for target in json.loads(compose_plan)["target"].values():
            self.assertNotIn("target:", target.get("contexts", {}).values())

        return json.loads(self.docker("buildx", "bake", "-f", "-", "--print", input_text=compose_plan))

    def assert_targets(self, plan, expected):
        self.assertEqual(set(plan["group"]["default"]["targets"]), expected)
        self.assertEqual(set(plan["target"]), expected)

    def assert_root_target(self, target, name, fresh):
        self.assertEqual(ROOT / target["context"], ROOT)
        self.assertEqual(ROOT / target["dockerfile"], ROOT / "Dockerfile")
        self.assertEqual(target["target"], name)
        self.assertFalse(target.get("contexts"))
        self.assertTrue(target["pull"])
        self.assertEqual(target.get("no-cache", False), fresh)

    def test_scoped_plan_builds_studio_and_its_dependencies(self):
        plan = self.build_plan("--with-dependencies", "studio")
        self.assert_targets(plan, STUDIO_TARGETS)
        job = plan["target"]["studio-job"]
        self.assert_root_target(job, "studio-job", fresh=True)
        self.assertEqual(job["tags"], [JOB_IMAGE])

    def test_full_plan_applies_cache_setting_to_both_root_targets(self):
        for setting, fresh in ((None, True), ("false", False)):
            with self.subTest(fresh=fresh):
                plan = self.build_plan(fresh=setting)
                self.assert_targets(plan, STUDIO_TARGETS | {"ai-devbox"})
                for service in ("ai-devbox", "studio-job"):
                    self.assert_root_target(plan["target"][service], service, fresh=fresh)

    def test_studio_only_build_does_not_include_dependencies(self):
        self.assert_targets(self.build_plan("studio"), {"studio"})

    def test_default_dockerfile_target_is_interactive_devbox(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("\nFROM ubuntu-apt-base AS devbox-base\n", dockerfile)
        self.assertEqual(re.findall(r"^FROM .+$", dockerfile, re.M)[-1], "FROM devbox-base AS ai-devbox")
        base, job_and_devbox = dockerfile.split("\nFROM devbox-base AS studio-job\n", 1)
        job, devbox = job_and_devbox.split("\nFROM devbox-base AS ai-devbox\n", 1)
        self.assertIn('ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/devbox-entrypoint"]', base)
        self.assertIn('CMD ["/usr/local/bin/bash"]', base)
        self.assertIn("\nUSER 10001:10001\n", job)
        self.assertIn('ENTRYPOINT ["/usr/bin/python3", "-IB", "/opt/studio/job.py"]', job)
        self.assertNotIn("USER 10001:10001", devbox)

    def test_scoped_runtime_is_independent_of_privileged_devbox(self):
        services = json.loads(self.docker(*COMPOSE, "config", "--format", "json", "studio"))["services"]
        self.assertEqual(set(services), STUDIO_TARGETS | {"studio-secrets", "studio-db"})
        for name, service in services.items():
            with self.subTest(service=name):
                self.assertFalse(service.get("privileged", False))
                self.assertNotIn("ai-devbox", service.get("depends_on", {}))
        job = services["studio-job"]
        runner = services["studio-runner"]
        self.assertEqual(job["image"], JOB_IMAGE)
        self.assertEqual(job["entrypoint"], ["/bin/true"])
        self.assertEqual(job["network_mode"], "none")
        self.assertEqual(runner["environment"]["STUDIO_JOB_IMAGE"], JOB_IMAGE)
        self.assertEqual(runner["depends_on"]["studio-job"]["condition"], "service_completed_successfully")


if __name__ == "__main__":
    unittest.main()
