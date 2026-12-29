"""Read versioned project check definitions and build fixed runner arguments."""

import json
import re
import stat
from xml.parsers import expat

import services
from common import JobError, identifier, relative_parts, string_value, unique_fields
from services import InvalidVerification


MANIFEST = ".studio/verification.json"
CHECK_LIMIT = 8
MANIFEST_BYTES = 32_768
DEFINITION_FIELDS = {"id", "criterion", "kind", "path"}
SUFFIXES = {
    "dotnet-run": {".csproj"},
    "dotnet-test": {".csproj"},
    "node-test": {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"},
    "python": {".py"},
    "shell": {".sh"},
}


def regular_file(directory, name, *, optional=False):
    path = directory
    try:
        for part in relative_parts(name, "Verification path"):
            if any(ord(char) < 32 or ord(char) == 127 or char in "*?[]" for char in part):
                raise InvalidVerification("Verification paths must refer to literal project files.")
            path /= part
            if path.is_symlink():
                raise InvalidVerification("Verification paths cannot follow symbolic links.")
        if stat.S_ISREG(path.stat().st_mode):
            return path
    except FileNotFoundError:
        if optional:
            return None
        raise InvalidVerification(f"Verification file is missing: {name}") from None
    except NotADirectoryError:
        raise InvalidVerification(f"Verification path is not a regular file: {name}") from None
    raise InvalidVerification(f"Verification path is not a regular file: {name}")


def definitions(directory, *, allow_legacy=False):
    try:
        path = regular_file(directory, MANIFEST, optional=True)
        if path is None:
            if not allow_legacy:
                raise InvalidVerification(f"Add {MANIFEST} with checks that exercise the task's acceptance criteria.")
            if regular_file(directory, "verify.py", optional=True) is None:
                return []
            return [{"id": "verify", "criterion": "Project verification script", "kind": "python", "path": "verify.py"}]

        with path.open("rb") as manifest:
            raw = manifest.read(MANIFEST_BYTES + 1)
        if len(raw) > MANIFEST_BYTES:
            raise InvalidVerification(f"{MANIFEST} exceeds {MANIFEST_BYTES} bytes.")
        value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_fields)
        if (not isinstance(value, dict) or value.keys() - {"services"} != {"version", "checks"}
                or type(value["version"]) is not int or value["version"] != 1
                or not isinstance(value["checks"], list) or not 1 <= len(value["checks"]) <= CHECK_LIMIT):
            raise InvalidVerification(f"{MANIFEST} requires version 1 and one to {CHECK_LIMIT} checks.")
        services.parse(value.get("services"), tuple(services.CATALOG))
        seen = set()
        for item in value["checks"]:
            if not isinstance(item, dict) or item.keys() != DEFINITION_FIELDS:
                raise InvalidVerification("Each verification check requires id, criterion, kind and path.")
            key = identifier(item["id"], "verification check ID")
            if key in seen:
                raise InvalidVerification(f"Verification check ID repeats: {key}")
            seen.add(key)
            criterion = item["criterion"]
            if not isinstance(criterion, str) or not criterion.strip() or len(criterion) > 240 or "\x00" in criterion:
                size = len(criterion) if isinstance(criterion, str) else 0
                raise InvalidVerification(
                    f"Verification criterion must be nonempty text of at most 240 characters: {key} has {size}.")
            if len(criterion.encode()) > 720:
                raise InvalidVerification(f"Verification criterion exceeds the text limit: {key}")
            name = string_value(item["path"], "Verification path", 400)
            if len(name.encode()) > 800:
                raise InvalidVerification(f"Verification path exceeds the text limit: {key}")
            target = regular_file(directory, name)
            kind = item["kind"]
            if not isinstance(kind, str) or target.suffix not in SUFFIXES.get(kind, set()):
                raise InvalidVerification(f"Verification kind or file extension is unsupported: {key}")
        return value["checks"]
    except InvalidVerification:
        raise
    except JobError as exc:
        raise InvalidVerification(str(exc)) from None
    except (ValueError, RecursionError):
        raise InvalidVerification(f"{MANIFEST} must contain valid UTF-8 JSON.") from None


def declared_services(directory, enabled_kinds):
    """The normalized services of the manifest: [] when it is absent, unreadable or declares none.

    Only service problems raise (InvalidVerification); the checks themselves are validated by definitions()."""
    try:
        path = regular_file(directory, MANIFEST, optional=True)
        if path is None:
            return []
        with path.open("rb") as manifest:
            raw = manifest.read(MANIFEST_BYTES + 1)
        if len(raw) > MANIFEST_BYTES:
            return []
        value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_fields)
    except (JobError, ValueError, RecursionError, OSError):
        return []
    if not isinstance(value, dict):
        return []
    return services.parse(value.get("services"), tuple(enabled_kinds))


def arguments(check, target, results_dir, dotnet_help=""):
    kind = check["kind"]
    if kind == "node-test":
        return ["node", "--test", "--test-reporter=tap", "--", str(target)]
    if kind == "python":
        return ["/usr/bin/python3", "-B", str(target)]
    if kind == "shell":
        return ["/bin/bash", "--noprofile", "--norc", "--", str(target)]
    if kind == "dotnet-run":
        return ["dotnet", "run", "--project", str(target), "--configuration", "Release", "--no-launch-profile"]
    if re.search(r"^\s*--project\s+<", dotnet_help, re.M):
        return ["dotnet", "test", "--project", str(target), "--configuration", "Release",
                "--results-directory", str(results_dir), "--report-trx"]
    return ["dotnet", "test", str(target), "--configuration", "Release",
            "--results-directory", str(results_dir), "--logger", "trx;LogFilePrefix=studio"]


def trx_passed(stream):
    depth = 0
    namespace = ""
    test_run = False
    result_summary = False
    passed = False

    def start_element(name, attributes):
        nonlocal depth, namespace, test_run, result_summary, passed
        depth += 1
        if depth == 1:
            namespace, separator, local_name = name.rpartition("}")
            namespace += separator
            test_run = local_name == "TestRun"
        elif depth == 2:
            result_summary = test_run and name == namespace + "ResultSummary"
        elif depth == 3 and result_summary and name == namespace + "Counters":
            passed = passed or int(attributes.get("passed", "0")) > 0

    def end_element(_):
        nonlocal depth
        depth -= 1

    def reject_doctype(*_):
        raise ValueError("TRX reports do not use a document type.")

    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.StartDoctypeDeclHandler = reject_doctype
    # Keep only counters. Expat reads bounded chunks without building a tree
    # or retaining test stdout, and checks the closing document before accepting.
    parser.ParseFile(stream)
    return passed


def has_passing_report(directory):
    for report in directory.glob("*.trx"):
        if report.is_symlink() or not report.is_file():
            continue
        try:
            with report.open("rb") as stream:
                if trx_passed(stream):
                    return True
        except (expat.ExpatError, ValueError):
            continue
    return False


def has_passing_node_test(output, target):
    # The Node runner reports successfully loading an assertion-free file as
    # one synthetic passing test with the file name as its label.
    tap_path = str(target).replace("#", "\\#")
    return (re.search(r"^# pass [1-9][0-9]*\s*$", output, re.M) is not None
            and f"ok 1 - {tap_path}\n" not in output)
