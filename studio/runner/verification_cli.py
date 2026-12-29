"""Let an agent validate (and optionally run) the project's verification checks in its own checkout.

Usage: verification_cli.py check [--run] [--dir DIRECTORY]. The definitions and runner arguments are the ones the
trusted coder job uses, so a passing result here predicts the preflight; the trusted job still checks the result.
"""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path[:0] = ["/opt/studio"]

import services
import verification
from common import JobError

# The agent session's own home, cache and proxy settings; the fixed job environment has none of them.
SESSION_VARIABLES = ("HOME", "TMPDIR", "DOTNET_CLI_HOME", "NUGET_PACKAGES", "CARGO_HOME",
                     "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
CHECK_SECONDS = 300
TOTAL_SECONDS = 900


def enabled_kinds():
    """The service kinds the runner enables; the session environment carries them (absent: the feature is off)."""
    return tuple(kind for kind in os.environ.get("STUDIO_SERVICE_KINDS", "").split(",") if kind in services.CATALOG)


def validate(directory):
    checks = verification.definitions(directory)
    verification.declared_services(directory, enabled_kinds())
    return checks


def service_variables():
    return {name: value for name, value in os.environ.items()
            if services.ENVIRONMENT_KEY.match(name) or name == "STUDIO_SERVICE_KINDS"}


def run_checks(directory, checks, deadline=None):
    from job import run_command, tail
    from roles import ENVIRONMENT
    env = dict(ENVIRONMENT, **{name: os.environ[name] for name in SESSION_VARIABLES if name in os.environ},
               **service_variables())
    deadline = deadline or time.monotonic() + TOTAL_SECONDS
    results = []
    for check in checks:
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryFile() as log:
            target = verification.regular_file(directory, check["path"])
            reports = Path(temporary) / "test-results"
            help_text = ""
            if check["kind"] == "dotnet-test":
                with tempfile.TemporaryFile() as help_log:
                    run_command(["dotnet", "test", "--help"], directory, help_log, 15, env)
                    help_text = tail(help_log)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise JobError("Verification exceeded its time limit.")
            try:
                code = run_command(verification.arguments(check, target, reports, help_text), directory, log,
                                   min(CHECK_SECONDS, remaining), env)
            except JobError as exc:
                results.append({"id": check["id"], "passed": False, "exitCode": None, "detail": str(exc)})
                continue
            output = tail(log, 24_000)
            passed = code == 0
            if passed and ((check["kind"] == "dotnet-test" and not verification.has_passing_report(reports))
                           or (check["kind"] == "node-test" and not verification.has_passing_node_test(output, target))):
                passed = False
            results.append({"id": check["id"], "passed": passed, "exitCode": code, "detail": output[-960:]})
    return results


def check(directory, run=False):
    """(report dictionary, exit status)."""
    try:
        checks = validate(directory)
    except verification.InvalidVerification as exc:
        return {"valid": False, "error": str(exc)}, 1
    report = {"valid": True, "checks": [{key: item[key] for key in ("id", "kind", "path", "criterion")} for item in checks]}
    started = services.environment_names(os.environ)
    missing = [item["name"] for item in verification.declared_services(directory, enabled_kinds())
               if item["name"] not in started]
    if missing:
        report["servicesMissing"] = missing
        report["note"] = f"Declared services {', '.join(missing)} are not running in this session; the test step starts them."
    if not run:
        return report, 0
    try:
        report["results"] = run_checks(directory, checks)
    except (JobError, OSError) as exc:
        report["error"] = str(exc) if isinstance(exc, JobError) else "A check could not be started."
        return report, 1
    return report, 0 if all(item["passed"] for item in report["results"]) else 1


def main(argv=None):
    cli = argparse.ArgumentParser(prog="verification_cli.py")
    commands = cli.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("check")
    verify.add_argument("--run", action="store_true")
    verify.add_argument("--dir", default=".")
    args = cli.parse_args(argv)
    report, status = check(Path(args.dir).resolve(), args.run)
    print(json.dumps(report, indent=2))
    return status


if __name__ == "__main__":
    sys.exit(main())
