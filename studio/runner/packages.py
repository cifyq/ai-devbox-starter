"""Package registries behind the registry-only egress proxy, and the fenced restore that fills a per-run package cache.

The broker side (registry parsing, hosts) imports only the standard library. The job side (restore) imports the
repository and verification modules lazily, because the broker image does not contain them.
"""

import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time

from common import JobError, artifact, outcome, wait_for_proxy

# Registry key to the exact hosts (port 443 only, public addresses only) the egress sidecar allows.
REGISTRY_HOSTS = {
    "nuget": ("api.nuget.org", "globalcdn.nuget.org"),
    "npm": ("registry.npmjs.org",),
    "pypi": ("pypi.org", "files.pythonhosted.org"),
    "crates": ("index.crates.io", "static.crates.io"),
}
# Each registry also needs an offline consume mechanism in the test job before it can be accepted.
SUPPORTED = ("nuget",)
DEFAULT_REGISTRIES = "nuget"
NUGET_SOURCE = "https://api.nuget.org/v3/index.json"
PACKAGES = Path("/packages")
NUGET_FOLDER = PACKAGES / "nuget"
PROXY = {"host": "egress", "port": 3128}
PROXY_URL = f"http://{PROXY['host']}:{PROXY['port']}"
RESTORE_SECONDS = 300
MAX_BYTES = 2 * 1024 ** 3
MAX_FILES = 200_000
WATCH_INTERVAL = 2.0
LOG_TAIL = 80_000
RESTORE_KINDS = ("dotnet-run", "dotnet-test")
RESTORE_RECIPES = ("project", "weatherforecast")
NETWORK_ERROR = re.compile(r"\bNU130[12]\b")


def parse_registries(text):
    """The configured registry keys: a comma list; the empty string turns the feature off."""
    keys = []
    for item in text.split(","):
        key = item.strip().lower()
        if not key:
            continue
        if key not in REGISTRY_HOSTS:
            raise ValueError(f"Unknown package registry in STUDIO_PACKAGE_REGISTRIES: {key}")
        if key not in SUPPORTED:
            raise ValueError(f"Package registry {key} is not supported yet; only {', '.join(SUPPORTED)} can be enabled.")
        if key not in keys:
            keys.append(key)
    return tuple(keys)


def registry_hosts(registries):
    return [host for key in registries for host in REGISTRY_HOSTS[key]]


def restore_environment(base):
    """The restore job's environment: the fixed job environment, the proxy and the writable cache. No credentials."""
    env = dict(base)
    env.update(HTTPS_PROXY=PROXY_URL, https_proxy=PROXY_URL, NO_PROXY="localhost,127.0.0.1", no_proxy="localhost,127.0.0.1",
               NUGET_PACKAGES=str(NUGET_FOLDER), NUGET_HTTP_CACHE_PATH="/tmp/home/.nuget/http-cache",
               DOTNET_CLI_HOME="/tmp/home", MSBUILDDISABLENODEREUSE="1", DOTNET_CLI_USE_MSBUILD_SERVER="0",
               UseSharedCompilation="false")
    return env


def offline_environment():
    """Overlay of the offline test job when a restored cache is mounted read-only at /packages.

    NuGet treats fallback folders as read-only package folders; the same folder is the only restore source, so a miss
    fails locally. MSBuild reads these environment variables as properties, so the verification argv is unchanged."""
    return {"NUGET_PACKAGES": "/tmp/home/.nuget/packages", "RestoreFallbackFolders": str(NUGET_FOLDER),
            "RestoreSources": str(NUGET_FOLDER), "NuGetAudit": "false"}


def usage(path):
    """(allocated bytes, entries) under path. Directories and symbolic links count as entries; links are not followed."""
    size = entries = 0
    for directory, directories, names in os.walk(path):
        for name in (*directories, *names):
            entries += 1
            try:
                size += os.lstat(os.path.join(directory, name)).st_blocks * 512
            except OSError:
                pass
    return size, entries


class Watchdog:
    """Kills the restore process group when the cache exceeds its byte or file limit. check() is also the final check."""

    def __init__(self, path, *, measure=usage):
        self.path, self.max_bytes, self.max_files = path, MAX_BYTES, MAX_FILES
        self.interval, self.measure = WATCH_INTERVAL, measure
        self.exceeded = None
        self.process = None
        self.stop = threading.Event()
        self.thread = None

    def check(self):
        size, files = self.measure(self.path)
        if size > self.max_bytes or files > self.max_files:
            self.exceeded = (f"The package cache exceeded its limit of {self.max_bytes // 1024 ** 3} GiB or "
                             f"{self.max_files} files.")
            if self.process is not None:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        return self.exceeded is not None

    def __enter__(self):
        def watch():
            while not self.stop.wait(self.interval):
                if self.check():
                    return
        self.thread = threading.Thread(target=watch, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()


def restore_argv(project):
    return ["dotnet", "restore", str(project), "--source", NUGET_SOURCE, "--disable-build-servers"]


def run_restore(argv, directory, env, log, timeout, watchdog):
    """Exit code, or None when the deadline passed or the watchdog killed the process group."""
    with subprocess.Popen(argv, cwd=directory, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                          start_new_session=True) as child:
        watchdog.process = child
        try:
            return child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            watchdog.process = None


def targets(checks):
    """Distinct project files of the dotnet checks, in manifest order."""
    found = []
    for check in checks:
        if check["kind"] in RESTORE_KINDS and check["path"] not in found:
            found.append(check["path"])
    return found


def classify(log):
    """(errorCode, summary suffix) of a failed restore. Only a failure to reach a nuget.org registry host is
    infrastructure; NU1301 or NU1302 for a URL on another host (for example a feed the proxy refuses) is the project's."""
    prefixes = tuple(f"https://{host}/" for host in REGISTRY_HOSTS["nuget"])
    if any(NETWORK_ERROR.search(line) and any(prefix in line for prefix in prefixes) for line in log.splitlines()):
        return "verification_unavailable", "The NuGet registry could not be reached through the restore proxy."
    return "package_restore_failed", "Only packages from nuget.org can be restored."


def tail(stream, limit=LOG_TAIL):
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - limit))
    prefix = "[Earlier output truncated.]\n" if size > limit else ""
    return prefix + stream.read(limit).decode(errors="replace")


def package_count(folder):
    try:
        return sum(1 for ids in folder.iterdir() if ids.is_dir() for version in ids.iterdir() if version.is_dir())
    except OSError:
        return 0


def validate_request(payload):
    registries = payload.get("registries")
    if (not isinstance(registries, list) or not registries or any(item not in SUPPORTED for item in registries)
            or payload.get("proxy") != PROXY):
        raise JobError("The package restore request is invalid.")
    return registries


def restore(payload, work, base_environment=None, *, folder=None, wait=wait_for_proxy, now=time.monotonic):
    """Restore the NuGet packages of the project's dotnet checks into /packages, then report packageRestore evidence."""
    import repository
    import verification
    registries = validate_request(payload)
    if base_environment is None:
        from roles import ENVIRONMENT as base_environment
    folder = folder or PACKAGES
    repository.ensure_source(payload["source"])
    revision = repository.snapshot()
    directory = repository.checkout(work / "checkout")
    started = now()

    def evidence(status, projects=(), **extra):
        return {"registries": registries, "status": status, "projects": list(projects),
                "packages": package_count(folder / "nuget"), "bytes": usage(folder)[0],
                "durationMs": int((now() - started) * 1000), **extra}

    try:
        checks = verification.definitions(directory)
    except verification.InvalidVerification:
        # The test job reports invalid definitions, so there is no second error path here.
        return outcome("succeeded", "No package restore: the verification definitions are invalid.",
                       snapshot=revision, packageRestore=evidence("skipped"))
    projects = targets(checks)
    if not projects:
        return outcome("succeeded", "No .NET verification project needs a package restore.", snapshot=revision,
                       packageRestore=evidence("skipped"))
    deadline = started + RESTORE_SECONDS
    # NuGet fails on a missing fallback folder, and a project without PackageReferences never creates it.
    (folder / "nuget").mkdir(parents=True, exist_ok=True)
    env = restore_environment(base_environment)
    watchdog = Watchdog(folder)
    with tempfile.TemporaryFile() as log:
        def finish(error_code, summary, code=None):
            data = {"errorCode": error_code, "packageRestore": evidence("failed", projects)}
            if code is not None:
                data["exitCode"] = code
            return outcome("failed", summary, [artifact("logs", "package-restore.log", tail(log))],
                           snapshot=revision, **data)

        try:
            wait((PROXY["host"], PROXY["port"]))
        except JobError as exc:
            return finish("verification_unavailable", str(exc))
        with watchdog:
            for project in projects:
                try:
                    target = verification.regular_file(directory, project)
                except JobError as exc:
                    return finish("verification_unavailable", str(exc))
                remaining = deadline - now()
                code = run_restore(restore_argv(target), directory, env, log, max(remaining, 0.01), watchdog) \
                    if remaining > 0 else None
                if watchdog.exceeded:
                    return finish("verification_unavailable", watchdog.exceeded)
                if code is None:
                    return finish("verification_unavailable",
                                  f"NuGet restore exceeded its {RESTORE_SECONDS} second time limit.")
                if code:
                    error_code, reason = classify(tail(log))
                    return finish(error_code, f"NuGet restore failed for {project}. {reason}",
                                  code if error_code == "package_restore_failed" else None)
        # Final check after the restore: the last writes can land between two watchdog measurements.
        if watchdog.check():
            return finish("verification_unavailable", watchdog.exceeded)
        log_artifact = artifact("logs", "package-restore.log", tail(log))
    return outcome("succeeded", f"Restored NuGet packages for {len(projects)} project(s).", [log_artifact],
                   snapshot=revision, packageRestore=evidence("restored", projects))
