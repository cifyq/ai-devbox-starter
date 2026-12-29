import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_cli
import broker
from broker import Broker, JobCancelled
from common import JobError, outcome
import job
import services
import verification
import verification_cli

SNAPSHOT = "a" * 40
DB = {"name": "db", "kind": "postgres", "version": "17"}
CACHE = {"name": "cache", "kind": "redis", "version": "7.2"}
ALL_KINDS = tuple(services.CATALOG)


class Manifest(unittest.TestCase):
    def test_parse_normalizes_defaults_and_rejects_each_invalid_declaration(self):
        self.assertEqual([], services.parse(None, ALL_KINDS))
        self.assertEqual([], services.parse([], ()))
        self.assertEqual([{"name": "cache", "kind": "redis", "version": "7.2"},
                          {"name": "mq", "kind": "rabbitmq", "version": "4.1"},
                          {"name": "db", "kind": "postgres", "version": "16.4"}],
                         services.parse([{"name": "cache", "kind": "redis"}, {"name": "mq", "kind": "rabbitmq"},
                                         {"name": "db", "kind": "postgres", "version": "16.4"}], ALL_KINDS))
        invalid = {
            "not a list": {},
            "five services": [dict(DB, name=f"s{number}") for number in range(5)],
            "extra key": [dict(DB, image="evil")],
            "missing kind": [{"name": "db"}],
            "uppercase name": [dict(DB, name="Db")],
            "reserved name": [dict(DB, name="egress")],
            "studio prefix": [dict(DB, name="studio-x")],
            "duplicate name": [DB, dict(CACHE, name="db")],
            "unknown kind": [{"name": "m", "kind": "mongo"}],
            "kind twice": [DB, dict(DB, name="db2")],
            "bad version": [dict(DB, version="9")],
            "numeric version": [dict(DB, version=17)],
        }
        for label, value in invalid.items():
            with self.subTest(label), self.assertRaises(verification.InvalidVerification):
                services.parse(value, ALL_KINDS)
        with self.assertRaisesRegex(verification.InvalidVerification, "kind mongo is not available. Available: postgres, redis"):
            services.parse([{"name": "m", "kind": "mongo"}], ("postgres", "redis"))
        with self.assertRaisesRegex(verification.InvalidVerification, "kind rabbitmq is not available"):
            services.parse([{"name": "mq", "kind": "rabbitmq"}], ("postgres",))
        with self.assertRaisesRegex(verification.InvalidVerification, "Services are not enabled in this Studio"):
            services.parse([DB], ())

    def test_the_manifest_may_declare_services_and_declared_services_applies_the_enabled_kinds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual([], verification.declared_services(root, ALL_KINDS))
            (root / ".studio").mkdir()
            (root / "a.py").write_text("")
            check = {"id": "a", "criterion": "c", "kind": "python", "path": "a.py"}
            manifest = root / verification.MANIFEST
            manifest.write_text(json.dumps({"version": 1, "checks": [check]}))
            self.assertEqual([check], verification.definitions(root))
            self.assertEqual([], verification.declared_services(root, ALL_KINDS))
            manifest.write_text(json.dumps({"version": 1, "services": [{"name": "db", "kind": "postgres"}], "checks": [check]}))
            self.assertEqual([check], verification.definitions(root))
            self.assertEqual([DB], verification.declared_services(root, ALL_KINDS))
            with self.assertRaises(verification.InvalidVerification):
                verification.declared_services(root, ("redis",))
            manifest.write_text(json.dumps({"version": 1, "extra": 1, "checks": [check]}))
            with self.assertRaises(verification.InvalidVerification):
                verification.definitions(root)
            manifest.write_text(json.dumps({"version": 1, "services": [{"name": "m", "kind": "mongo"}], "checks": [check]}))
            with self.assertRaises(verification.InvalidVerification):
                verification.definitions(root)

    def test_unsupported_versions_list_what_the_catalog_pattern_accepts(self):
        self.assertEqual("13 to 18 with an optional minor (0 to 99)", services.accepted_versions("postgres"))
        self.assertEqual("3.13; 4 with a minor (0 to 2)", services.accepted_versions("rabbitmq"))
        for kind, version in (("postgres", "12"), ("redis", "9"), ("rabbitmq", "3.12")):
            with self.subTest(kind=kind), self.assertRaisesRegex(
                    services.InvalidVerification, f"Accepted {kind} versions: " + re.escape(services.accepted_versions(kind))):
                services.parse([{"name": "x", "kind": kind, "version": version}], ALL_KINDS)

    def test_the_switch_lists_catalog_kinds_empty_turns_it_off_and_an_unknown_kind_fails(self):
        self.assertEqual(ALL_KINDS, services.parse_kinds(services.DEFAULT_KINDS))
        self.assertEqual(("postgres", "redis"), services.parse_kinds("redis, postgres,redis"))
        self.assertEqual((), services.parse_kinds(""))
        with self.assertRaises(ValueError):
            services.parse_kinds("postgres,mongo")


class Environment(unittest.TestCase):
    def test_the_connection_environment_follows_the_contract_and_is_validated(self):
        env = services.connection_environment([DB, CACHE, {"name": "mq-1", "kind": "rabbitmq", "version": "4.1"}])
        self.assertEqual("Host=db;Port=5432;Database=studio;Username=studio;Password=studio", env["ConnectionStrings__db"])
        self.assertEqual("postgresql://studio:studio@db:5432/studio", env["STUDIO_SERVICE_DB_URL"])
        self.assertEqual(("cache:6379", "redis://cache:6379"), (env["ConnectionStrings__cache"], env["STUDIO_SERVICE_CACHE_URL"]))
        self.assertNotIn("STUDIO_SERVICE_CACHE_USER", env)
        self.assertEqual("amqp://studio:studio@mq-1:5672/", env["STUDIO_SERVICE_MQ_1_URL"])
        self.assertEqual("db,cache,mq-1", env["STUDIO_SERVICE_NAMES"])
        self.assertEqual(env, services.validate_environment(env))
        for bad in ({"PATH": "/bin"}, {"STUDIO_SERVICE_X": "a\nb"}, {"STUDIO_SERVICE_X": "x" * 513},
                    {f"STUDIO_SERVICE_K{number}": "v" for number in range(41)}, {"ConnectionStrings__Db": "x"}, []):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(JobError):
                services.validate_environment(bad)

    def test_the_test_job_adds_exactly_the_started_services_and_checks_them_against_the_manifest(self):
        env = services.connection_environment([DB])
        base = {"PATH": "/bin"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".studio").mkdir()
            manifest = root / verification.MANIFEST
            manifest.write_text(json.dumps({"version": 1, "services": [{"name": "db", "kind": "postgres"}], "checks": []}))
            payload = {"serviceKinds": list(ALL_KINDS), "serviceEnvironment": env}
            self.assertEqual(dict(job.ENVIRONMENT, **env), job.service_environment(payload, root, None))
            self.assertEqual(dict(base, **env), job.service_environment(payload, root, base))
            for broken in ({"serviceKinds": list(ALL_KINDS)}, dict(payload, serviceEnvironment={"STUDIO_SERVICE_NAMES": "x"}),
                           dict(payload, serviceEnvironment={"PATH": "/x"})):
                with self.subTest(broken=sorted(broken)), self.assertRaises(JobError):
                    job.service_environment(broken, root, base)
            with self.assertRaises(verification.InvalidVerification):
                job.service_environment({"serviceEnvironment": env}, root, base)
            manifest.write_text(json.dumps({"version": 1, "checks": []}))
            self.assertIs(base, job.service_environment({"serviceKinds": list(ALL_KINDS)}, root, base))

    def test_other_test_recipes_reject_a_declaration_because_services_only_start_for_the_project_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".studio").mkdir()
            manifest = root / verification.MANIFEST
            manifest.write_text(json.dumps({"version": 1, "services": [{"name": "db", "kind": "postgres"}], "checks": []}))
            for recipe in ("weatherforecast", "command"):
                with self.subTest(recipe=recipe), patch("repository.snapshot", return_value=SNAPSHOT), \
                        patch("repository.checkout", return_value=root):
                    result = job.test_node({"node": {"config": {"recipe": recipe}}}, root)
                    self.assertEqual(("failed", "invalid_verification", 1), (
                        result["status"], result["output"]["errorCode"], result["output"]["exitCode"]))
                    self.assertIn("project recipe", result["output"]["summary"])

    def test_the_plan_job_returns_the_declaration_or_an_invalid_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".studio").mkdir()
            manifest = root / verification.MANIFEST
            request = {"operation": "service_plan", "source": {}, "serviceKinds": list(ALL_KINDS), "connections": []}
            with patch("repository.ensure_source"), patch("repository.snapshot", return_value=SNAPSHOT), \
                    patch("repository.checkout", return_value=root):
                manifest.write_text(json.dumps({"version": 1, "services": [{"name": "db", "kind": "postgres"}], "checks": []}))
                result = job.service_plan(request, root)
                self.assertEqual(("succeeded", [DB], SNAPSHOT), (result["status"], result["output"]["services"], result["output"]["snapshot"]))
                manifest.write_text(json.dumps({"version": 1, "services": [{"name": "m", "kind": "mongo"}], "checks": []}))
                result = job.service_plan(request, root)
                self.assertEqual(("failed", "invalid_verification", 1, SNAPSHOT),
                                 (result["status"], result["output"]["errorCode"], result["output"]["exitCode"], result["output"]["snapshot"]))
                with patch("repository.git") as git:
                    job.service_plan(dict(request, expectedSnapshot="b" * 40), root)
                git.assert_called_once_with("checkout", "--quiet", "--detach", "b" * 40, cwd=root)

    def test_the_agent_environment_gets_the_variables_the_kinds_and_direct_service_names(self):
        env = services.connection_environment([DB, CACHE])
        agent = agent_cli.environment({}, Path("/tmp/home"), "http://egress:3128", env, ("postgres", "redis"))
        self.assertTrue(env.items() <= agent.items())
        self.assertEqual("postgres,redis", agent["STUDIO_SERVICE_KINDS"])
        self.assertEqual("localhost,127.0.0.1,db,cache", agent["NO_PROXY"])
        self.assertEqual(agent["NO_PROXY"], agent["no_proxy"])
        plain = agent_cli.environment({}, Path("/tmp/home"))
        self.assertFalse([key for key in plain if key.startswith(("STUDIO_SERVICE", "ConnectionStrings"))])
        with self.assertRaises(JobError):
            agent_cli.environment({}, Path("/tmp/home"), None, {"PATH": "/x"})

    def test_the_self_check_forwards_the_variables_and_reports_declared_services_that_are_not_running(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".studio").mkdir()
            (root / "probe.py").write_text("import os,sys; sys.exit(0 if os.environ.get('STUDIO_SERVICE_DB_HOST') == 'db' else 7)\n")
            check = {"id": "probe", "criterion": "c", "kind": "python", "path": "probe.py"}
            (root / verification.MANIFEST).write_text(json.dumps({
                "version": 1, "checks": [check],
                "services": [{"name": "db", "kind": "postgres"}, {"name": "cache", "kind": "redis"}]}))
            started = services.connection_environment([DB])
            with patch.dict(os.environ, dict(started, STUDIO_SERVICE_KINDS="postgres,redis")):
                report, status = verification_cli.check(root, run=True)
            self.assertEqual((0, ["cache"]), (status, report["servicesMissing"]))
            self.assertIn("cache are not running in this session; the test step starts them.", report["note"])
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("STUDIO_SERVICE_KINDS", None)
                report, status = verification_cli.check(root)
            self.assertEqual((False, 1), (report["valid"], status))


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Docker:
    """A scripted Docker daemon. Image presence, pull results, health and the user ids are configurable."""

    def __init__(self, present=("postgres:17-alpine", "redis:7.2-alpine"), pull=None, health="healthy", user_error=False):
        self.calls, self.present, self.pull, self.health, self.user_error = [], set(present), pull, health, user_error
        self.listing = b""
        self.version = b"27.0.1\n"
        self.fail = lambda args: None  # Returns an exception to raise for a call, or None.

    def image_id(self, tag):
        return "sha256:" + format(abs(hash(tag)) % 16 ** 12, "012x").ljust(64, "0")

    def __call__(self, *args, check=True, timeout=30):
        self.calls.append(args)
        code, out, err = 0, b"", b""
        if (error := self.fail(args)) is not None:
            raise error
        if args[0] == "version":
            out = self.version
        elif args[:2] == ("image", "inspect"):
            tag = args[-1].removeprefix("docker.io/library/")
            if args[3].startswith("{\""):
                if tag not in self.present:
                    code, err = 1, b"No such image"
                else:
                    volumes = {"/var/lib/postgresql/data": {}} if tag.startswith("postgres") else {"/data": {}}
                    out = json.dumps({"id": self.image_id(tag), "volumes": volumes, "digests": [f"{tag}@sha256:" + "d" * 64]}).encode()
            else:
                out = b"sha256:" + b"0" * 64
        elif args[0] == "pull":
            if self.pull == "timeout":
                raise subprocess.TimeoutExpired(args, timeout)
            if self.pull:
                code, err = 1, self.pull.encode()
            else:
                self.present.add(args[1].removeprefix("docker.io/library/"))
        elif args[0] == "run":
            if self.user_error:
                code, err = 1, b"id: unknown user"
            else:
                out = b"70\n" if args[-1] == "postgres" else b"999\n"
        elif args[0] == "inspect":
            out = {"healthy": b"running healthy", "exited": b"exited none", "starting": b"running starting"}[self.health]
        elif args[0] == "exec":
            out = b"postgres (PostgreSQL) 17.12\n" if args[2] == "postgres" else b"Redis server v=7.2.17\n"
        elif args[0] == "logs":
            out, err = b"stdout line\n", b"database system failed\n"
        elif args[:2] in (("container", "ls"), ("network", "ls")):
            out = self.listing
        return subprocess.CompletedProcess(args, code, out, err)

    def named(self, *prefix):
        return [call for call in self.calls if call[:len(prefix)] == prefix]


class ServiceSteps(unittest.TestCase):
    def setUp(self):
        self.docker = Docker()
        self.clock = FakeClock()
        self.new_broker()
        self.declared = [DB, CACHE]
        self.plan = None
        self.test_error = None
        self.request = {"projectId": str(uuid.uuid4()), "runId": str(uuid.uuid4()), "source": {"kind": "empty", "location": ""},
                        "node": {"id": "test", "type": "test", "config": {"recipe": "project"}}, "connections": []}

    def new_broker(self, kinds=None):
        env = {"STUDIO_RUNNER_TOKEN": "x" * 32, "STUDIO_JOB_IMAGE": "fixture", "STUDIO_HTTP_TARGETS": "https://gateway.example",
               "STUDIO_PACKAGE_REGISTRIES": ""}
        if kinds is not None:
            env["STUDIO_SERVICES"] = kinds
        with patch.dict(os.environ, env, clear=True), patch("broker.docker", self.docker):
            self.broker = Broker()
        self.broker.clock, self.broker.sleep = self.clock, self.clock.sleep
        self.jobs = []
        self.docker.calls.clear()

    def run_job(self, payload, **kwargs):
        operation = payload.get("operation", "test") if isinstance(payload, dict) else "?"
        self.jobs.append((payload, kwargs))
        self.docker.calls.append(("JOB", operation))
        if operation == "service_plan":
            return self.plan or outcome("succeeded", "planned", snapshot=SNAPSHOT, services=self.declared)
        if operation == "record_test":
            return outcome("succeeded", "recorded")
        if operation == "agent_session":
            return outcome("succeeded", "ok", agentResult={"patch": ""})
        if self.test_error:
            raise self.test_error
        return outcome("succeeded", "tested", snapshot=SNAPSHOT)

    def execute(self, request=None):
        with patch("broker.docker", self.docker), patch.object(Broker, "job", side_effect=self.run_job), \
                patch.object(Broker, "run_volume_exists", return_value=True), \
                patch.object(Broker, "package_volume_exists", return_value=False), \
                patch.object(Broker, "pull_image", side_effect=lambda reference, cancelled: self.docker("pull", reference, check=False, timeout=600)):
            return self.broker.execute(request or self.request)

    def operations(self):
        return [payload.get("operation", "test") for payload, _ in self.jobs]

    def test_declared_services_start_hardened_then_the_test_runs_on_their_network_and_everything_is_removed(self):
        result = self.execute()
        self.assertEqual(["service_plan", "test", "record_test"], self.operations())
        (plan, plan_options), (test, test_options), _ = self.jobs
        self.assertEqual((["postgres", "redis", "rabbitmq"], [], "none", False),
                         (plan["serviceKinds"], plan["connections"], plan_options["network"], plan_options["writable"]))
        network, = [call[-1] for call in self.docker.named("network", "create")]
        self.assertIn("--internal", self.docker.named("network", "create")[0])
        self.assertEqual(network, test_options["network"])
        self.assertEqual(services.connection_environment(self.declared), test["serviceEnvironment"])
        creates = self.docker.named("create")
        self.assertEqual(2, len(creates))
        for create, kind, image_tag in zip(creates, ("postgres", "redis"), ("postgres:17-alpine", "redis:7.2-alpine")):
            text = " ".join(create)
            for flag in ("--security-opt no-new-privileges", "--cap-drop ALL", "--read-only", "--pids-limit 256", "--cpus 1",
                         "--pull never", "--log-driver json-file", "--health-cmd", "--label devbox.studio.agent=true",
                         "--label devbox.studio.service=true", "--label devbox.studio.service-run=", "--label devbox.studio.deployment="):
                self.assertIn(flag, text)
            self.assertEqual(network, create[create.index("--network") + 1])
            self.assertEqual(create[-1], self.docker.image_id(image_tag))
            for banned in ("-p", "--publish", "-v", "--volume", "--mount", "--privileged", "--cap-add", "--network=host"):
                self.assertNotIn(banned, create)
            tmpfs = [create[index + 1].split(":")[0] for index, option in enumerate(create) if option == "--tmpfs"]
            self.assertIn("/data" if kind == "redis" else "/var/lib/postgresql/data", tmpfs)
            self.assertEqual("70:70" if kind == "postgres" else "999:999", create[create.index("--user") + 1])
        evidence = result["output"]["services"]
        self.assertEqual("ready", evidence["status"])
        self.assertEqual(["healthy", "healthy"], [item["status"] for item in evidence["items"]])
        self.assertEqual("postgres (PostgreSQL) 17.12", evidence["items"][0]["serverVersion"])
        self.assertEqual(["docker.io/library/postgres:17-alpine", False], [evidence["items"][0]["image"], evidence["items"][0]["pulled"]])
        # Order: plan, network, containers, test job, then removal of both containers and the network.
        sequence = [call[:2] if call[0] != "JOB" else call for call in self.docker.calls]
        self.assertLess(sequence.index(("JOB", "service_plan")), sequence.index(("network", "create")))
        self.assertLess(sequence.index(("start", creates[1][2])), sequence.index(("JOB", "test")))
        self.assertLess(sequence.index(("JOB", "test")), sequence.index(("container", "rm")))
        self.assertEqual(2, len(self.docker.named("container", "rm", "--force", "--volumes")))
        self.assertIn(("network", "rm", network), self.docker.calls)

    def test_services_are_removed_when_the_test_job_raises_or_the_run_is_cancelled(self):
        for error in (JobError("boom"), JobCancelled()):
            with self.subTest(error=type(error).__name__):
                self.new_broker()
                self.test_error = error
                with self.assertRaises(type(error)):
                    self.execute()
                self.assertEqual(2, len(self.docker.named("container", "rm", "--force", "--volumes")))
                self.assertEqual(1, len(self.docker.named("network", "rm")))

    def test_without_declared_services_or_with_the_switch_off_the_test_stays_offline(self):
        self.declared = []
        self.execute()
        (_, options), (test, test_options), _ = self.jobs
        self.assertEqual("none", test_options["network"])
        self.assertNotIn("serviceEnvironment", test)
        self.assertEqual(["postgres", "redis", "rabbitmq"], test["serviceKinds"])
        self.assertEqual([], self.docker.named("network", "create"))
        self.new_broker("")
        self.execute()
        self.assertEqual(["test", "record_test"], self.operations())
        self.assertNotIn("serviceKinds", self.jobs[0][0])
        self.assertEqual([], self.docker.named("create"))

    def failed_step(self, expected_code, summary):
        result = self.execute()
        self.assertEqual("failed", result["status"])
        self.assertEqual(expected_code, result["output"]["errorCode"])
        self.assertRegex(result["output"]["summary"], summary)
        self.assertEqual(SNAPSHOT, result["output"]["snapshot"])
        self.assertEqual("record_test", self.operations()[-1])
        self.assertNotIn("test", self.operations())
        self.assertEqual("failed", result["output"]["services"]["status"])
        self.assertEqual("services.log", result["output"]["artifacts"][0]["name"])
        self.assertEqual(len(self.docker.named("create")), len(self.docker.named("container", "rm", "--force", "--volumes")))
        self.assertEqual(1, len(self.docker.named("network", "rm")))
        return result

    def test_a_declaration_the_job_rejects_is_a_repairable_invalid_verification_and_starts_nothing(self):
        self.plan = outcome("failed", "Service kind mongo is not available.", snapshot=SNAPSHOT, exitCode=1,
                            errorCode="invalid_verification")
        result = self.execute()
        self.assertEqual(("invalid_verification", 1), (result["output"]["errorCode"], result["output"]["exitCode"]))
        self.assertEqual(["service_plan", "record_test"], self.operations())
        self.assertEqual([], self.docker.named("network", "create"))
        self.plan = outcome("failed", "The checkout failed.")
        self.assertEqual("verification_unavailable", self.execute()["output"]["errorCode"])

    def test_a_tag_that_does_not_exist_is_repairable_and_other_pull_failures_are_infrastructure(self):
        self.declared = [dict(DB, version="13.99")]
        self.docker.pull = "Error response from daemon: manifest for postgres:13.99-alpine not found: manifest unknown"
        result = self.failed_step("invalid_verification", "Image postgres:13.99-alpine does not exist. Use a published version.")
        self.assertEqual(1, result["output"]["exitCode"])
        self.assertEqual("pull_failed", result["output"]["services"]["items"][0]["status"])
        self.new_broker()
        self.docker.pull = ('Error response from daemon: failed to resolve reference "docker.io/library/postgres:13.99-alpine": '
                            "docker.io/library/postgres:13.99-alpine: not found")
        self.failed_step("invalid_verification", "Image postgres:13.99-alpine does not exist")
        for pull in ('Error response from daemon: failed to resolve reference "docker.io/library/postgres:13.99-alpine": '
                     "unexpected status from HEAD request to https://mirror.example/v2/x: 404 Not Found",
                     "toomanyrequests: You have reached your pull rate limit", "timeout",
                     "Error response from daemon: Get https://registry-1.docker.io/v2/: dial tcp: lookup registry-1.docker.io: no such host (not found)"):
            with self.subTest(pull=pull):
                self.new_broker()
                self.docker.pull = pull
                result = self.failed_step("verification_unavailable", "could not be pulled|timed out")
                self.assertNotIn("exitCode", result["output"])

    def test_a_missing_image_is_pulled_by_the_broker_and_run_by_its_id(self):
        self.docker.present.discard("redis:7.2-alpine")
        result = self.execute()
        self.assertEqual(("docker.io/library/redis:7.2-alpine",), self.docker.named("pull")[0][1:])
        self.assertEqual([False, True], [item["pulled"] for item in result["output"]["services"]["items"]])
        self.assertEqual(self.docker.image_id("redis:7.2-alpine"), self.docker.named("create")[1][-1])

    def test_start_failures_are_infrastructure_and_carry_the_service_log(self):
        self.docker.health = "exited"
        result = self.failed_step("verification_unavailable", "Service db \\(postgres\\) is exited")
        self.assertEqual(["exited", "not_started"], [item["status"] for item in result["output"]["services"]["items"]])
        self.assertIn("database system failed", result["output"]["artifacts"][0]["content"])
        self.new_broker()
        self.docker.health = "starting"
        result = self.failed_step("verification_unavailable", "is unhealthy")
        self.assertEqual("unhealthy", result["output"]["services"]["items"][0]["status"])
        self.assertGreaterEqual(self.clock.now, services.CATALOG["postgres"]["deadline"])
        self.new_broker()
        self.docker.user_error = True
        self.failed_step("verification_unavailable", "could not be resolved")

    def agent_request(self):
        return {"projectId": str(uuid.uuid4()), "runId": str(uuid.uuid4()), "source": {"kind": "empty", "location": ""},
                "node": {"id": "coder", "type": "coder", "config": {"agent": "codex", "execution": "agent", "prompt": "do it"}},
                "connections": [{"id": "a", "name": "model", "provider": "codex", "secret": "sk-model-credential-0123456789",
                                 "endpoint": None, "authMode": "key", "scope": "project"}]}

    def test_the_agent_session_joins_the_services_network_and_they_are_gone_before_the_importer(self):
        result = self.execute(self.agent_request())
        self.assertEqual(["service_plan", "agent_session", "test"], self.operations())
        (_, plan_options), (session, options), (importer, import_options) = self.jobs
        self.assertEqual("none", plan_options["network"])
        network = self.docker.named("network", "create")[0][-1]
        self.assertTrue(options["network"].startswith("studio-agent-"))
        self.assertEqual((network,), options["extra_networks"])
        self.assertEqual(services.connection_environment(self.declared), session["task"]["serviceEnvironment"])
        self.assertNotIn("serviceNotice", session["task"])
        self.assertEqual({"packageRegistries": [], "serviceKinds": ["postgres", "redis", "rabbitmq"]},
                         session["task"]["environment"])
        self.assertEqual("none", import_options["network"])
        self.assertNotIn("serviceEnvironment", importer)
        sequence = [call[:2] if call[0] != "JOB" else call for call in self.docker.calls]
        removed = [index for index, call in enumerate(sequence) if call == ("container", "rm") and "studio-svc-" in self.docker.calls[index][-1]]
        self.assertEqual(2, len(removed))
        self.assertLess(max(removed), sequence.index(("JOB", "test")))
        self.assertEqual("ready", result["output"]["services"]["status"])

    def test_a_service_failure_never_fails_the_agent_session(self):
        self.docker.pull = "toomanyrequests"
        self.docker.present.clear()
        result = self.execute(self.agent_request())
        self.assertEqual("succeeded", result["status"])
        (_, _), (session, options), _ = self.jobs
        self.assertRegex(session["task"]["serviceNotice"], "^Declared services were not started: .*could not be pulled")
        self.assertNotIn("serviceEnvironment", session["task"])
        self.assertEqual((), options["extra_networks"])
        self.assertEqual("failed", result["output"]["services"]["status"])
        self.plan = outcome("failed", "Service kind mongo is not available.", snapshot=SNAPSHOT, errorCode="invalid_verification", exitCode=1)
        self.jobs.clear()
        result = self.execute(self.agent_request())
        self.assertEqual("succeeded", result["status"])
        self.assertIn("mongo", self.jobs[1][0]["task"]["serviceNotice"])

    def test_a_job_connects_its_extra_networks_after_creation_and_before_start(self):
        with patch("broker.docker", self.docker), patch.object(Broker, "collect", return_value=json.dumps(outcome("succeeded", "ok")).encode()):
            self.broker.job({"connections": []}, network="studio-agent-1", extra_networks=("studio-svc-1",))
        names = [call[:2] for call in self.docker.calls]
        connect = next(call for call in self.docker.calls if call[:2] == ("network", "connect"))
        self.assertEqual("studio-svc-1", connect[2])
        self.assertLess(names.index(("network", "connect")), names.index(("container", "rm")))
        self.assertEqual("create", self.docker.calls[0][0])
        self.assertEqual(self.docker.calls[0][self.docker.calls[0].index("--name") + 1], connect[3])
        self.assertNotIn("--alias", connect)

    def test_cancellation_while_waiting_for_a_service_removes_what_was_started(self):
        self.docker.health = "starting"

        def cancel(seconds):
            raise JobCancelled

        self.broker.sleep = cancel
        with self.assertRaises(JobCancelled):
            self.execute()
        self.assertEqual(["service_plan"], self.operations())
        self.assertEqual(1, len(self.docker.named("container", "rm", "--force", "--volumes")))
        self.assertEqual(1, len(self.docker.named("network", "rm")))

    def test_agent_services_are_removed_when_the_session_job_or_the_egress_network_setup_raises(self):
        def egress(args):
            return JobError("egress failed") if args[:2] == ("network", "create") and args[-1].startswith("studio-agent-") else None

        for name, error, fail in (("session", JobError("session failed"), lambda args: None), ("egress", JobError("egress failed"), egress)):
            with self.subTest(name=name):
                self.new_broker()
                self.docker.fail = fail
                self.test_error = None
                real = self.run_job

                def run_job(payload, **kwargs):
                    if payload.get("operation") == "agent_session" and name == "session":
                        raise error
                    return real(payload, **kwargs)

                with patch.object(self, "run_job", run_job), self.assertRaises(JobError):
                    self.execute(self.agent_request())
                self.assertEqual(2, len(self.docker.named("container", "rm", "--force", "--volumes")))
                self.assertIn(self.docker.named("network", "create")[0][-1], [call[-1] for call in self.docker.named("network", "rm")])
                self.assertNotIn("test", self.operations())

    def test_pulls_are_killed_when_the_run_is_cancelled_or_the_deadline_passes(self):
        class Pull:
            args = ["docker", "pull", "x"]
            returncode = None

            def __init__(self):
                self.killed = False
                self.polls = 0

            def communicate(self, timeout):
                raise subprocess.TimeoutExpired(self.args, timeout)

            def poll(self):
                return -9 if self.killed else None

            def kill(self):
                self.killed = True

            def wait(self):
                pass

        for name, cancelled, error in (("cancel", lambda: True, JobCancelled), ("deadline", lambda: False, subprocess.TimeoutExpired)):
            with self.subTest(name=name):
                process = Pull()
                self.clock.now = 0
                self.broker.sleep = self.clock.sleep
                ticking = self.clock
                original = process.communicate

                def communicate(timeout, original=original):
                    ticking.now += 400
                    return original(timeout)

                process.communicate = communicate
                with patch("broker.subprocess.Popen", return_value=process), self.assertRaises(error):
                    self.broker.pull_image("docker.io/library/redis:7.2-alpine", cancelled)
                self.assertTrue(process.killed)
        done = Pull()
        done.communicate = lambda timeout: (b"out", b"err")
        done.returncode = 0
        with patch("broker.subprocess.Popen", return_value=done):
            self.assertEqual((0, b"out", b"err"), tuple(getattr(self.broker.pull_image("r", lambda: False), key) for key in ("returncode", "stdout", "stderr")))

    def test_an_unsafe_docker_engine_names_service_containers_not_package_restore(self):
        self.docker.version = b"24.0.1\n"
        result = self.execute()
        self.assertEqual("verification_unavailable", result["output"]["errorCode"])
        self.assertIn("Service containers requires Docker Engine", result["output"]["summary"])
        self.assertNotIn("Package restore", result["output"]["summary"])
        self.new_broker()
        with patch("broker.docker", self.docker), self.assertRaisesRegex(JobError, "^Package restore requires"):
            self.broker.require_internal_networks()

    def test_the_environment_payload_reaches_coders_and_reviewers_only(self):
        self.new_broker("postgres")
        reviewer = dict(self.agent_request(), node={"id": "r", "type": "reviewer", "config": {"agent": "codex"}})
        self.execute(reviewer)
        self.assertEqual({"packageRegistries": [], "serviceKinds": ["postgres"]}, self.jobs[0][0]["environment"])
        self.jobs.clear()
        self.execute()
        self.assertNotIn("environment", self.jobs[0][0])

    def test_release_and_prune_remove_service_leftovers_of_this_deployment_only(self):
        self.docker.listing = b"abcdef012345\n"
        project, run = str(uuid.uuid4()), str(uuid.uuid4())
        with patch("broker.docker", self.docker), patch.object(Broker, "run_volume_exists", return_value=False), \
                patch.object(Broker, "package_volume_exists", return_value=False):
            self.broker.release_run_volumes({"projectId": project, "runId": run})
        keys = [self.broker.storage_key(project, storage)[:48]
                for storage in (run, self.broker.staging_storage_run(run, 1), self.broker.staging_storage_run(run, 2))]
        listings = self.docker.named("container", "ls")
        self.assertEqual([f"label=devbox.studio.service-run={key}" for key in keys], [call[call.index("--filter") + 1] for call in listings])
        for call in listings + self.docker.named("network", "ls"):
            self.assertIn(f"label=devbox.studio.deployment={self.broker.namespace}", call)
        self.assertEqual(3, len(self.docker.named("container", "rm", "--force", "--volumes", "abcdef012345")))
        self.assertEqual(3, len(self.docker.named("network", "rm", "abcdef012345")))
        self.docker.calls.clear()
        with patch("broker.docker", self.docker):
            self.broker.prune_agents()
        self.assertIn(f"label={broker.AGENT_LABEL}", self.docker.named("container", "ls")[0])
        self.assertIn(f"label=devbox.studio.deployment={self.broker.namespace}", self.docker.named("network", "ls")[0])


if __name__ == "__main__":
    unittest.main()
