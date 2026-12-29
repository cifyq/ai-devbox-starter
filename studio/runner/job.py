"""Fixed entrypoint for a single isolated Studio job."""

import ctypes
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
from xml.etree import ElementTree

sys.path.insert(0, "/opt/studio")

from common import (
    REQUEST_LIMIT, RESULT_LIMIT, SNAPSHOT_ID, JobError, MissingConnection, artifact, json_line, outcome,
    redact, redaction_values, relative_parts, repair_context, string_value, verification_mode,
)
from connectors import api_chat, deliver, http_node, http_response, query
from plans import propose
import packages
import repository
import services
from roles import ENVIRONMENT, coder, council, mcp_discover, model_usage, profile_test, reviewer, staff
from staging import verify_staging
import verification


WEATHERFORECAST_STARTUP_TIMEOUT = 35
# Crash signals provide startup evidence. SIGKILL and SIGTERM can reflect runner shutdown.
STARTUP_CRASH_SIGNALS = {item.value: item.name for item in (
    signal.SIGABRT, signal.SIGBUS, signal.SIGFPE, signal.SIGILL, signal.SIGSEGV, signal.SIGTRAP,
)}


class WeatherForecastStartupExit(JobError):
    def __init__(self, summary, return_code, crash_signal):
        super().__init__(summary)
        self.check = {"id": "weatherforecast-startup", "kind": "process-exit", "passed": False,
                      "returnCode": return_code}
        if crash_signal is not None:
            self.check["signal"] = crash_signal


def tail(stream, limit=80_000):
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - limit))
    prefix = "[Earlier output truncated.]\n" if size > limit else ""
    return prefix + stream.read(limit).decode(errors="replace")


def terminate(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def run_command(argv, directory, log, timeout, env=None):
    with subprocess.Popen(argv, cwd=directory, env=ENVIRONMENT if env is None else env, stdin=subprocess.DEVNULL,
                          stdout=log, stderr=subprocess.STDOUT, start_new_session=True) as child:
        try:
            return child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise JobError("The test command exceeded its execution time limit.") from None
        finally:
            terminate(child)


def is_web_project(path):
    try:
        with path.open("rb") as stream:
            project = ElementTree.fromstring(stream.read(65_537))
    except ElementTree.ParseError:
        return False
    web = "Microsoft.NET.Sdk.Web"
    return web in project.get("Sdk", "").split(";") or any(
        sdk.get("Name") == web for sdk in project.findall("{*}Sdk"))


def recipe_project(directory, selected, definitions=()):
    if selected:
        path = directory.joinpath(*relative_parts(selected, "Project file"))
        resolved = path.resolve()
        if not resolved.is_relative_to(directory) or path.suffix != ".csproj" or not path.is_file():
            raise JobError("Select a .csproj file within the checked-out project.")
        return resolved
    verifier_projects = {directory / check["path"] for check in definitions if check["kind"].startswith("dotnet-")}
    candidates = [path for path in directory.rglob("*.csproj")
                  if path not in verifier_projects and path.is_file() and path.resolve().is_relative_to(directory)]
    if len(candidates) > 1:
        web_projects = [path for path in candidates if is_web_project(path)]
        if len(web_projects) == 1:
            return web_projects[0]
    if len(candidates) != 1:
        raise JobError("The WeatherForecast recipe needs one .csproj or an explicit project file.")
    return candidates[0]


def wait_ready(process, port):
    deadline = time.monotonic() + WEATHERFORECAST_STARTUP_TIMEOUT
    while True:
        remaining = deadline - time.monotonic()
        # Read the process status at the deadline before cleanup can terminate it.
        return_code = process.poll()
        if return_code is not None:
            crash_signal = STARTUP_CRASH_SIGNALS.get(-return_code)
            reason = (f"exited with code {return_code}" if return_code >= 0 else
                      f"was terminated by signal {crash_signal or -return_code}")
            summary = f"The published ASP.NET Core application {reason} before it was ready on its isolated HTTP port."
            if return_code < 0 and crash_signal is None:
                raise JobError(summary)
            raise WeatherForecastStartupExit(summary, return_code, crash_signal)
        if remaining <= 0:
            break
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=min(0.5, remaining)):
                return
        except (ConnectionRefusedError, TimeoutError):
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.2, remaining))
        except OSError:
            raise JobError("The runner could not check the published ASP.NET Core application's isolated HTTP port.") from None
    raise JobError("The published ASP.NET Core application did not become ready on its isolated HTTP port within the startup time limit.")


def check_weatherforecast(published, log):
    runtime_configs = list(published.glob("*.runtimeconfig.json"))
    if len(runtime_configs) != 1:
        raise JobError("The published application did not produce exactly one runtime configuration.")
    application = published / (runtime_configs[0].name.removesuffix(".runtimeconfig.json") + ".dll")
    if not application.is_file():
        raise JobError("The published application DLL is missing.")
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    path = "/weatherforecast"
    expected = {"location": "Sample City", "temperatureC": 18, "summary": "Clear"}
    with subprocess.Popen(["dotnet", str(application), "--urls", origin], cwd=published, env=ENVIRONMENT,
                          stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True) as app:
        try:
            wait_ready(app, port)
            status, media, data = query(origin + path, timeout=10)
            try:
                body = json.loads(data)
            except (ValueError, UnicodeError):
                body = None
            observed_get = {"method": "GET", "path": path, "status": status, "contentType": media, "body": body}
            post_status, headers, _ = http_response(origin + path, method="POST", timeout=10)
            allow = [method.strip() for value in headers.get_all("Allow", []) for method in value.split(",")]
            if sum(map(len, allow)) > 4096 or len(allow) > 64:
                raise JobError("The WeatherForecast Allow response header exceeds the evidence limit.")
            observed_post = {"method": "POST", "path": path, "status": post_status, "allow": allow}
        finally:
            terminate(app)
    passed = (status == 200 and media == "application/json" and body == expected
              and type(body["temperatureC"]) is int and post_status == 405 and "GET" in allow)
    return passed, [observed_get, observed_post]


def remaining_check_time(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise JobError("Project verification exceeded its execution time limit.")
    return remaining


def execute_verification(checks, work, revision, deadline, env=None):
    evidence = []
    logs = []
    try:
        for check in checks:
            with tempfile.TemporaryDirectory(dir=work) as temporary, tempfile.TemporaryFile() as log:
                isolated = Path(temporary)
                repository.require_snapshot(revision)
                directory = repository.checkout(isolated / "checkout")
                target = verification.regular_file(directory, check["path"])
                reports = isolated / "test-results"
                dotnet_help = ""
                if check["kind"] == "dotnet-test":
                    with tempfile.TemporaryFile() as help_log:
                        code = run_command(["dotnet", "test", "--help"], directory, help_log,
                                           min(15, remaining_check_time(deadline)), env)
                        dotnet_help = tail(help_log)
                        if code:
                            raise JobError(f"The .NET test runner could not start. {dotnet_help[-720:]}")
                code = run_command(verification.arguments(check, target, reports, dotnet_help),
                                   directory, log, remaining_check_time(deadline), env)
                output = tail(log, 24_000)
                logs.append(f"[{check['id']}] {check['kind']} {check['path']}\n{output}")
                if code < 0:
                    raise JobError(f"Verification {check['id']} was terminated by signal {-code}.")
                passed = code == 0
                reason = ""
                if passed and ((check["kind"] == "dotnet-test" and not verification.has_passing_report(reports))
                               or (check["kind"] == "node-test" and not verification.has_passing_node_test(output, target))):
                    passed = False
                    reason = "The test runner reported no passing tests. "
                evidence.append({**check, "exitCode": code, "passed": passed, "detail": reason + output[-960:]})
    except (JobError, OSError) as exc:
        reason = str(exc) if isinstance(exc, JobError) else "The project verification check could not be started."
        return evidence, artifact("logs", "verification.log", "\n\n".join(logs)), reason
    return evidence, artifact("logs", "verification.log", "\n\n".join(logs)), None


def verification_outcome(checks, work, revision, deadline, env=None):
    if not checks:
        return outcome("succeeded", "No supplemental project verifier is registered.", snapshot=revision)
    evidence, log, error = execute_verification(checks, work, revision, deadline, env)
    data = {"verification": evidence, "snapshot": revision}
    if error is not None:
        return outcome("failed", error, [log], errorCode="verification_unavailable", **data)
    failed = [check for check in evidence if not check["passed"]]
    if failed:
        data["exitCode"] = next((check["exitCode"] for check in failed if check["exitCode"]), 1)
    summary = f"Project verification passed {len(evidence) - len(failed)} of {len(evidence)} checks."
    return outcome("failed" if failed else "succeeded", summary, [log], **data)


def service_environment(payload, directory, env):
    """The test environment plus the validated variables of the started services; the declaration must match them."""
    kinds = payload.get("serviceKinds") or []
    if not isinstance(kinds, list) or any(kind not in services.CATALOG for kind in kinds):
        raise JobError("The service kinds of this step are invalid.")
    declared = verification.declared_services(directory, kinds)
    provided = payload.get("serviceEnvironment")
    if provided is None:
        if declared:
            raise JobError("The declared services were not started for this step.")
        return env
    provided = services.validate_environment(provided)
    if services.environment_names(provided) != [item["name"] for item in declared]:
        raise JobError("The started services do not match the declaration.")
    return dict(ENVIRONMENT if env is None else env, **provided)


def service_plan(payload, work):
    """Read the manifest of the run snapshot and return the services to start, or the declaration error."""
    repository.ensure_source(payload["source"])
    revision = repository.snapshot()
    directory = repository.checkout(work / "checkout")
    expected = payload.get("expectedSnapshot")
    if expected is not None:
        if not isinstance(expected, str) or not SNAPSHOT_ID.fullmatch(expected):
            raise JobError("The expected snapshot is invalid.")
        repository.git("checkout", "--quiet", "--detach", expected, cwd=directory)
        revision = expected
    kinds = payload.get("serviceKinds")
    if not isinstance(kinds, list) or any(kind not in services.CATALOG for kind in kinds):
        raise JobError("The service kinds of this step are invalid.")
    try:
        declared = verification.declared_services(directory, kinds)
    except verification.InvalidVerification as exc:
        return outcome("failed", str(exc), snapshot=revision, exitCode=1, errorCode="invalid_verification")
    return outcome("succeeded", f"{len(declared)} service(s) declared.", snapshot=revision, services=declared)


def test_node(payload, work):
    config = payload["node"]["config"]
    revision = repository.snapshot()
    directory = repository.checkout(work / "checkout")
    # A project command can run under the same UID. Protect the fixed job's
    # process memory and stdout descriptor independently of Docker's ptrace policy.
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0):  # PR_SET_DUMPABLE
        raise JobError("The test job could not protect its evidence process.")
    with tempfile.TemporaryFile() as log:
        try:
            recipe = config.get("recipe")
            if recipe != "project":
                try:
                    declared = verification.declared_services(directory, tuple(services.CATALOG))
                except verification.InvalidVerification as exc:
                    return outcome("failed", str(exc), snapshot=revision, exitCode=1, errorCode="invalid_verification")
                if declared:
                    return outcome("failed", (f"{verification.MANIFEST} declares services, which start only in a test step with the "
                                              "project recipe. Remove the services entry or use the project recipe."),
                                   snapshot=revision, exitCode=1, errorCode="invalid_verification")
            if recipe == "project" or payload.get("operation") == "supplement_weatherforecast":
                deadline = time.monotonic() + 540
                checks = verification.definitions(directory, allow_legacy=recipe == "weatherforecast")
                # A restored package cache (read-only /packages) is consumed offline through NuGet fallback folders.
                env = dict(ENVIRONMENT, **packages.offline_environment()) if payload.get("packageCache") else None
                if recipe == "project":
                    env = service_environment(payload, directory, env)
                return verification_outcome(checks, work, revision, deadline, env)
            if recipe == "weatherforecast":
                try:
                    checks = verification.definitions(directory, allow_legacy=True)
                except verification.InvalidVerification:
                    # The offline supplemental job reports invalid definitions.
                    checks = []
                project = recipe_project(directory, config.get("project"), checks)
                published = work / "publish"
                code = run_command(["dotnet", "publish", str(project), "-c", "Release", "-o", str(published),
                                    "--disable-build-servers"], directory, log, 360)
                if code < 0:
                    raise JobError(f"Release publish was terminated by signal {-code}.")
                if code:
                    return outcome("failed", f"Release publish exited with code {code}.",
                                   [artifact("logs", "release-publish.log", tail(log))], exitCode=code, snapshot=revision)
                passed, observations = check_weatherforecast(published, log)
                logs = [artifact("logs", "release-publish.log", tail(log)),
                        artifact("http", "weatherforecast-http.json", json.dumps(observations, indent=2))]
                summary = ("Release publish passed. GET returned HTTP 200 with the expected JSON. POST returned HTTP 405 with GET in Allow."
                           if passed else "Expected GET to return HTTP 200 with the sample JSON and POST to return HTTP 405 with GET in Allow.")
                return outcome("succeeded" if passed else "failed", summary, logs, checks=observations, snapshot=revision)
            if recipe is not None:
                raise JobError("Unknown built-in test recipe.")
            command = config.get("command")
            if isinstance(command, str):
                argv = ["/bin/bash", "-e", "-o", "pipefail", "-c", string_value(command, "Test command", 8192)]
            elif isinstance(command, list) and 0 < len(command) <= 100:
                argv = [string_value(command[0], "Test executable", 8192)]
                if any(not isinstance(arg, str) or len(arg) > 8192 or "\x00" in arg for arg in command[1:]):
                    raise JobError("Test arguments must be strings of at most 8192 characters.")
                argv.extend(command[1:])
            else:
                raise JobError("Provide a test command or select the WeatherForecast recipe.")
            code = run_command(argv, directory, log, 540)
            return outcome("succeeded" if code == 0 else "failed", f"The test command exited with code {code}.",
                           [artifact("logs", "test.log", tail(log))], exitCode=code, snapshot=revision)
        except WeatherForecastStartupExit as exc:
            return outcome("failed", str(exc), [artifact("logs", "release-publish.log", tail(log))],
                           checks=[exc.check], snapshot=revision)
        except verification.InvalidVerification as exc:
            return outcome("failed", str(exc), snapshot=revision, exitCode=1, errorCode="invalid_verification")
        except (JobError, OSError) as exc:
            summary = str(exc) if isinstance(exc, JobError) else "The configured test program could not be started."
            data = {"errorCode": "verification_unavailable"} if (
                recipe == "project" or payload.get("operation") == "supplement_weatherforecast") else {}
            return outcome("failed", summary, [artifact("logs", "test.log", tail(log))], snapshot=revision, **data)


def dispatch(payload, transfer, work):
    if payload.get("operation") == "plan":
        return propose(payload)
    if payload.get("operation") == "source":
        source = repository.capture_source(payload, transfer, work)
        return outcome("succeeded", "Captured the registered source snapshot.", snapshot=source)
    if payload.get("operation") == "record_test":
        repository.ensure_source(payload["source"])
        repository.record_test(payload["nodeId"], payload["snapshot"], payload["status"])
        return outcome("succeeded", "Recorded the test outcome for the pinned snapshot.")
    if payload.get("operation") == "service_plan":
        return service_plan(payload, work)
    if payload.get("operation") == "restore_packages":
        return packages.restore(payload, work, ENVIRONMENT)
    node_type = payload["node"]["type"]
    if "verificationMode" in payload:
        verification_mode(payload["verificationMode"], node_type)
    if node_type != "staff" and "source" in payload:
        repository.ensure_source(payload["source"])
    expected_retained_snapshot = payload.get("expectedRetainedSnapshot")
    if expected_retained_snapshot is not None and repository.snapshot() != expected_retained_snapshot:
        raise JobError("The retained checkout no longer matches the recorded snapshot for this retry. Start a new run.")
    expected_local_revision = payload.get("expectedLocalSourceRevision")
    if expected_local_revision is not None and repository.snapshot() != expected_local_revision:
        raise JobError("The captured local checkout no longer matches the recorded snapshot. Start a new run to import the source again.")
    if "repair" in payload:
        repair = repair_context(payload["repair"], payload["node"])
        if node_type != "coder":
            repository.require_snapshot(repair["expectedSnapshot"])
    routes = {"agent": api_chat, "http": http_node, "council": council, "reviewer": reviewer, "deliver": deliver,
              "profile-test": profile_test, "mcp-discover": mcp_discover, "staff": staff, "staging-probe": verify_staging}
    if node_type == "coder":
        return coder(payload, work)
    if node_type == "test":
        return test_node(payload, work)
    return routes[node_type](payload)


def add_model_usage(payload, result):
    """Display-only usage of the prompt-mode model calls of a coder or reviewer node."""
    node = payload.get("node") if isinstance(payload.get("node"), dict) else {}
    config = node.get("config") if isinstance(node.get("config"), dict) else {}
    usage = model_usage()
    if usage and node.get("type") in ("coder", "reviewer") and config.get("execution") != "agent" and isinstance(result.get("output"), dict):
        result["output"]["modelUsage"] = usage


def main():
    transfer = sys.stdin.buffer
    raw = transfer.readline(REQUEST_LIMIT + 1)
    if len(raw) > REQUEST_LIMIT:
        print(json.dumps(outcome("failed", "The isolated job request exceeds the input limit.")))
        return
    payload = json.loads(raw)
    secrets = redaction_values(payload.get("connections", []))
    try:
        Path("/tmp/home").mkdir(exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="studio-work-") as directory:
            try:
                result = dispatch(payload, transfer, Path(directory))
            except MissingConnection as exc:
                result = outcome("waiting_connection", str(exc))
        add_model_usage(payload, result)
        if result["status"] == "waiting_connection" and payload.get("source", {}).get("kind") == "local":
            result["output"]["snapshot"] = repository.snapshot()
    except repository.GitFetchError as exc:
        result = outcome("failed", str(exc), errorCode=exc.code, source=exc.source)
    except JobError as exc:
        result = outcome("failed", str(exc))
    except subprocess.TimeoutExpired:
        result = outcome("failed", "A Git or CLI subprocess exceeded its execution time limit.")
    except (KeyError, TypeError, ValueError, OSError):
        result = outcome("failed", "The job could not process its snapshot or service response.")
    rendered = json_line(redact(result, secrets))
    if len(rendered) > RESULT_LIMIT:
        rendered = json_line(outcome("failed", "The job output exceeds the runner limit."))
    sys.stdout.buffer.write(rendered)


if __name__ == "__main__":
    main()
