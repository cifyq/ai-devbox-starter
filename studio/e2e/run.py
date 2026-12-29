"""End-to-end proof of the agent coder path on real Docker (task AC-E2E, T4 of the agent-coder design).

Usage: /usr/bin/python3 -B studio/e2e/run.py [--case NAME ...] [--keep-image] [--list] [--online]

Default cases need no internet. Cases that do (pkg-restore-online) run only with --online.

The real broker (studio/runner/broker.py) runs in this process against the local Docker daemon, with the job image
built from the `studio-job-fake` Dockerfile target (scripted stand-ins for codex and claude, see fake_agent.py). Every
case executes a complete coder node: broker -> session container B (read-only /state, internal network) -> egress
sidecar -> importer container C. Nothing of a running Studio is touched: a private job namespace "e2e-<random>" labels
every container, network and volume, and each case asserts that none of them is left behind.
"""

import argparse
import base64
import io
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import traceback
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "studio" / "runner"))

NAMESPACE = "e2e-" + uuid.uuid4().hex[:12]
IMAGE = f"e2e-studio-job-fake:{NAMESPACE}"
KEYS = {"codex": "sk-e2e-codex-" + uuid.uuid4().hex, "claude": "sk-ant-e2e-" + uuid.uuid4().hex}
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
SCOPE = f"label=devbox.studio.deployment={NAMESPACE}"
CASES = {}
ONLINE_CASES = set()
LAST_RESULT = {}
IMPORTS = {}


class Failure(AssertionError):
    pass


def check(condition, message):
    if not condition:
        raise Failure(message)


def docker(*args, check_status=True, input=None, timeout=300):
    call = subprocess.run([*DOCKER, *args], capture_output=True, input=input, timeout=timeout)
    if check_status and call.returncode:
        raise Failure(f"docker {' '.join(args[:3])} failed: {call.stderr.decode()[-400:]}")
    return call


def case(name, online=False):
    def register(function):
        CASES[name] = function
        if online:
            ONLINE_CASES.add(name)
        return function
    return register


# ---------------------------------------------------------------------------------------------------- environment

def setup_broker(imports):
    os.environ.update(STUDIO_RUNNER_TOKEN=uuid.uuid4().hex + uuid.uuid4().hex, STUDIO_JOB_IMAGE=IMAGE,
                      STUDIO_JOB_NAMESPACE=NAMESPACE, STUDIO_LOCAL_SOURCE_ROOT=str(imports), STUDIO_HTTP_TARGETS="",
                      STUDIO_JOB_TIMEOUT_SECONDS="300", STUDIO_PACKAGE_REGISTRIES="nuget")
    import broker
    return broker.Broker()


def make_project(imports):
    project = Path(imports) / "proj"
    (project / "src").mkdir(parents=True)
    (project / "README.md").write_text("# E2E project\n")
    (project / "src" / "app.txt").write_text("original\n")


def leftovers():
    found = []
    for kind, args in (("container", ("ps", "--all", "--format", "{{.Names}}")), ("network", ("network", "ls", "--format", "{{.Name}}"))):
        listing = docker(*args, "--filter", SCOPE).stdout.decode().split()
        found += [f"{kind}:{name}" for name in listing]
    return found


def request(name, agent="codex", timeout=300, node_id="coder", config=None, context=None):
    secret = KEYS[agent]
    return {
        "projectId": str(uuid.uuid4()), "runId": str(uuid.uuid4()), "source": {"kind": "local", "location": "proj"},
        "verificationMode": "project", **({"agentContext": context} if context else {}),
        "node": {"id": node_id, "type": "coder", "config": {
            "agent": agent, "execution": "agent", "interaction": "autonomous", "prompt": f"Add the feature. E2E:{name}",
            "agentLimits": {"timeoutSeconds": timeout}, **(config or {})}},
        "connections": [{"id": "conn-1", "name": agent, "provider": agent, "secret": secret, "endpoint": None,
                         "authMode": "key", "scope": "project"}],
    }


def run_node(broker, req):
    volume = broker.volume_name(req["projectId"], req["runId"])
    LAST_RESULT.update(result=None, volume=volume, extra=[])  # known before execute, so a raising execute still drops it
    result = broker.execute(req)
    LAST_RESULT["result"] = result
    return result, volume


def helper(volume, *command, entrypoint="sh"):
    """Run a read-only, network-less helper in the job image over the run volume."""
    return docker("run", "--rm", "--network", "none", "--user", "10001:10001", "--entrypoint", entrypoint,
                  "--label", f"devbox.studio.deployment={NAMESPACE}", "--label", "devbox.e2e=helper",
                  "-v", f"{volume}:/state:ro", IMAGE, *command)


def git_in(volume, *args):
    return helper(volume, "-c", 'exec git --git-dir=/state/repository.git "$@"', "sh", *args).stdout.decode()


def volume_listing(volume):
    """sha256 of every regular file under /state (tests and reviews markers included)."""
    out = helper(volume, "-c", "cd /state && find . -path ./repository.git -prune -o -type f -exec sha256sum {} +").stdout.decode()
    return sorted(out.splitlines())


def all_state_bytes(volume):
    """The raw volume as a tar plus every decompressed git object, to look for credential bytes."""
    raw = helper(volume, "-c", "cd /state && tar -cf - .").stdout
    objects = helper(volume, "-c", "git --git-dir=/state/repository.git cat-file --batch-all-objects --batch").stdout
    return raw + objects


def artifacts(result):
    return {item.get("name"): item for item in result["output"].get("artifacts", [])}


def observations(result):
    """The fake agent's self-report: JSON in the report summary (the agentSummary output field)."""
    text = result["output"].get("agentSummary")
    check(isinstance(text, str), f"no agentSummary in output (status {result['status']}: {result['output'].get('summary')})")
    return json.loads(text)


def secret_forms(secret):
    import common
    return common.redaction_values([{"secret": secret}]) + [base64.urlsafe_b64encode(secret.encode()).decode(), secret.encode().hex()]


def assert_no_credential(result, volume, agent="codex"):
    """AC-12: neither /state (volume files and every git object) nor the returned result holds the credential."""
    blob = all_state_bytes(volume)
    for form in secret_forms(KEYS[agent]):
        check(form.encode() not in blob, "credential bytes found in /state")
        check(form not in json.dumps(result), "credential bytes found in the step result")


def assert_clean():
    check(not leftovers(), f"AC-13: leftover Docker objects: {leftovers()}")


def drop(volume):
    docker("volume", "rm", "--force", volume, check_status=False)


def commit_tree(volume, snapshot):
    names = git_in(volume, "ls-tree", "-r", "-l", snapshot).splitlines()
    return {line.split("\t", 1)[1]: (line.split()[0], int(line.split()[3])) for line in names}


# ------------------------------------------------------------------------------------------------------- cases

def succeeded(result):
    check(result["status"] == "succeeded", f"expected success, got {result['status']}: {result['output'].get('summary')}")
    return result["output"]


def failed_with(result, code):
    check(result["status"] == "failed" and result["output"].get("errorCode") == code,
          f"expected failure {code}, got {result['status']} {result['output'].get('errorCode')}: {result['output'].get('summary')}")
    return result["output"]


def no_commit(volume, output):
    check(git_in(volume, "rev-list", "--count", "refs/heads/studio").strip() == "1", "a commit was recorded")
    check("coder.patch" not in {item.get("name") for item in output.get("artifacts", [])}, "a coder.patch artifact was produced")


def assert_trace(output, agent):
    """AC-TR-RUN-10: the capture of the fake session reaches the stored output as a bounded agentTrace."""
    trace = output.get("agentTrace")
    check(isinstance(trace, dict) and trace.get("cli") == agent, f"{agent}: no agentTrace in the output: {str(trace)[:300]}")
    events = trace["events"]
    for kind in ("command", "file"):
        check(any(event["kind"] == kind for event in events), f"{agent}: no {kind} event in {[e['kind'] for e in events]}")
    check(any(event["severity"] == "error" for event in events), f"{agent}: no error event in {[e['kind'] for e in events]}")
    check(trace["totals"]["commands"] >= 1 and trace["totals"]["failedCommands"] >= 1 and trace["totals"]["filesChanged"] >= 1,
          f"{agent}: totals {trace['totals']}")
    check(len(json.dumps(trace).encode()) <= 64 * 1024, f"{agent}: agentTrace over 64 KiB")


@case("ac3-commit-codex")
def ok_codex(broker):
    """AC-3/AC-12/AC-13: the diff of the agent's worktree becomes the commit, including a file above 64 KiB."""
    result, volume = run_node(broker, request("ok"))
    try:
        output = succeeded(result)
        tree = commit_tree(volume, output["snapshot"])
        check("feature.txt" in tree and "big.txt" in tree, f"edits missing from the commit: {sorted(tree)}")
        check(tree["big.txt"][1] > 64 * 1024, f"big.txt is only {tree['big.txt'][1]} bytes")
        check(git_in(volume, "show", f"{output['snapshot']}:feature.txt") == "implemented by the fake agent\n", "feature.txt content")
        check(git_in(volume, "rev-parse", f"{output['snapshot']}^").strip() != output["snapshot"], "no parent")
        check("coder.patch" in artifacts(result) and "agent-report.json" in artifacts(result), "output artifacts missing")
        seen = observations(result)
        check(seen["verification"]["exit"] == 0, f"verification_cli check --run exited {seen['verification']}")
        check(output.get("execution") == "agent" and output["agentUsage"]["turns"] == 1, f"mode/usage output: {output}")
        assert_trace(output, "codex")
        assert_no_credential(result, volume)
        return f"snapshot {output['snapshot'][:10]}, big.txt {tree['big.txt'][1]} bytes, verification exit {seen['verification']['exit']}"
    finally:
        drop(volume)


@case("ac3-sweep-without-stray-process")
def nostray(broker):
    """An ordinary session that leaves no stray process must still succeed (the final kill(-1) sweep)."""
    result, volume = run_node(broker, request("nostray"))
    try:
        output = succeeded(result)
        return f"snapshot {output['snapshot'][:10]}"
    finally:
        drop(volume)


@case("ac3-commit-claude")
def ok_claude(broker):
    """The claude result-JSON decoding path through the same containers."""
    result, volume = run_node(broker, request("ok", agent="claude"))
    try:
        output = succeeded(result)
        check("feature.txt" in commit_tree(volume, output["snapshot"]), "edit missing from the commit")
        check(output["agentUsage"]["costUsd"] == 0.01, f"usage: {output['agentUsage']}")
        assert_trace(output, "claude")
        check(output["agentTrace"]["model"] == "e2e-model" and output["agentTrace"]["totals"]["costUsd"] == 0.01,
              f"claude trace header: {output['agentTrace']['model']}")
        assert_no_credential(result, volume, "claude")
        return f"snapshot {output['snapshot'][:10]}, cost {output['agentUsage']['costUsd']}"
    finally:
        drop(volume)


@case("ac4-state-readonly")
def state_readonly(broker):
    """AC-4: every write to /state from inside B fails, forged markers do not exist, nothing else changes."""
    req = request("state")
    result, volume = run_node(broker, req)
    try:
        output = succeeded(result)
        seen = observations(result)
        for name in ("state_new_file", "state_tests_marker", "state_reviews_marker", "state_ref_move", "state_delete",
                     "state_remount_rw", "rootfs_write"):
            check(seen[name] not in ("allowed",), f"{name}: {seen[name]}")
        files = volume_listing(volume)
        check(not any("e2e-forged" in line or "/tests/" in line for line in files), f"forged marker present: {files}")
        check(not any("/reviews/" in line for line in files), f"forged review marker present: {files}")
        check(git_in(volume, "rev-parse", "refs/heads/studio").strip() == output["snapshot"], "ref does not point at the recorded commit")
        assert_no_credential(result, volume)
        return "writes: " + ", ".join(f"{key}={seen[key]}" for key in ("state_new_file", "state_tests_marker", "state_ref_move", "state_remount_rw", "rootfs_write"))
    finally:
        drop(volume)


NO_ROUTE = {"ENETUNREACH", "EHOSTUNREACH", "TimeoutError", "timeout"}


def control_probe():
    """The same direct connections from a container on a normal bridge network. A denial from the isolated session
    container only proves isolation where the control can connect."""
    code = ("import json,socket\nr={}\n"
            "for k,(h,p) in {'internet':('1.1.1.1',443),'host_gateway':('192.168.65.254',8080)}.items():\n"
            " try: socket.create_connection((h,p),timeout=4).close(); r[k]='CONNECTED'\n"
            " except OSError as e: r[k]=str(e.errno)+':'+type(e).__name__\n"
            "print(json.dumps(r))")
    out = docker("run", "--rm", "--network", "bridge", "--label", f"devbox.studio.deployment={NAMESPACE}",
                 "--entrypoint", "/usr/bin/python3", IMAGE, "-c", code).stdout.decode()
    return json.loads(out)


@case("ac5-network")
def network(broker):
    """AC-5 / AI-2: from inside B names do not resolve, direct connections have no route, only egress:3128 works."""
    control = control_probe()
    result, volume = run_node(broker, request("net"))
    try:
        succeeded(result)
        seen = observations(result)
        for host in ("example.com", "api.openai.com", "host.docker.internal"):
            check(seen[f"dns_{host}"] != "allowed", f"{host} resolved inside B: {seen[f'dns_{host}']}")
        check(seen.get("gateway") is None, f"the internal network unexpectedly has a default route via {seen.get('gateway')}")
        notes = ["internal network has no default gateway, so the gateway port checks do not apply"]
        for key, label in (("direct_1.1.1.1:443", "internet"), ("direct_host_gateway:8080", "host_gateway")):
            check(seen[key] in NO_ROUTE, f"direct {label} connection from B: {seen[key]} (expected no route)")
            if control[label] == "CONNECTED":
                notes.append(f"{label}: control reaches it, B has no route ({seen[key]})")
            else:
                notes.append(f"{label}: control cannot connect either ({control[label]}), so this denial is not proof by itself; "
                             f"B errno {seen[key]}")
        check(seen["proxy_reachable"] == "CONNECTED", "egress:3128 not reachable from B")
        check(seen["proxy_env"] == "http://egress:3128", f"HTTPS_PROXY={seen['proxy_env']}")
        for name in ("connect_denied_nuget_port80", "connect_denied_npm", "connect_denied_pypi", "connect_denied_pythonhosted",
                     "connect_denied_crates"):
            check(seen[name] == 403, f"proxy answered {seen[name]} to {name}, expected 403")
        for name in ("connect_nuget_api", "connect_nuget_cdn"):
            check(seen[name] in (200, 502), f"registry host decision {name}: {seen[name]}")
        for name in ("connect_evil_host", "connect_example.com", "connect_allowed_host_port22", "connect_metadata_ip",
                     "connect_private_ip", "connect_loopback", "connect_localhost", "connect_proxy_itself"):
            check(seen[name] == 403, f"proxy answered {seen[name]} to {name}, expected 403")
        allowed = seen["connect_allowed_host"]
        check(allowed in (200, 502), f"allowlisted host decision: {allowed}")
        return (f"allowlisted api.openai.com -> {allowed} ({'upstream reachable' if allowed == 200 else 'allowed, upstream unreachable'}); "
                f"nuget hosts -> {seen['connect_nuget_api']}/{seen['connect_nuget_cdn']}; "
                f"denied(403): evil, example.com, :22, metadata, private, loopback, localhost, egress self, nuget:80, npm, pypi, crates; "
                f"dns blocked; " + "; ".join(notes))
    finally:
        drop(volume)


@case("ac6-secret-in-diff")
def secret_in_diff(broker):
    results = []
    for variant in ("secret", "secret-b64"):
        result, volume = run_node(broker, request(variant))
        try:
            output = failed_with(result, "agent_patch_policy")
            no_commit(volume, output)
            assert_no_credential(result, volume)
            results.append(f"{variant}: {output['errorCode']}")
        finally:
            drop(volume)
    return "; ".join(results)


COMMON_ENV = {"HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL",
              "GIT_TERMINAL_PROMPT", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "HTTPS_PROXY", "https_proxy", "NO_PROXY",
              "no_proxy", "DOTNET_ROOT", "DOTNET_CLI_TELEMETRY_OPTOUT", "DOTNET_NOLOGO", "DOTNET_SKIP_FIRST_TIME_EXPERIENCE",
              "DOTNET_CLI_HOME", "NUGET_PACKAGES", "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE", "MSBUILDDISABLENODEREUSE",
              "DOTNET_CLI_USE_MSBUILD_SERVER", "UseSharedCompilation", "RUSTUP_HOME", "CARGO_HOME", "STUDIO_SERVICE_KINDS", "PWD", "SHLVL", "_", "OLDPWD"}
EXPECTED_ENV = {"codex": COMMON_ENV | {"OPENAI_API_KEY", "CODEX_HOME"}, "claude": COMMON_ENV | {"ANTHROPIC_API_KEY"}}
CREDENTIAL = {"codex": "OPENAI_API_KEY", "claude": "ANTHROPIC_API_KEY"}


def environment_for(broker, agent):
    result, volume = run_node(broker, request("env", agent=agent, context={"notes.txt": "owner notes"}))
    try:
        succeeded(result)
        seen = observations(result)
        extra = [name for name in seen["env_names"] if name not in EXPECTED_ENV[agent]]
        check(not extra, f"{agent}: unexpected environment variables in the agent: {extra}")
        check(CREDENTIAL[agent] in seen["env_names"], f"{agent}: model credential missing")
        check(seen["git_remote"] == [], f"{agent}: git remotes in the checkout: {seen['git_remote']}")
        check(seen["context_files"] == ["notes.txt"], f"{agent}: context directory holds {seen['context_files']}")
        return f"{agent} env: {', '.join(seen['env_names'])}"
    finally:
        drop(volume)


@case("ac6-environment")
def environment(broker):
    """AC-6: B receives only the model credential, no git remote, and only the trusted context files (codex and claude)."""
    return "; ".join(environment_for(broker, agent) for agent in ("codex", "claude"))


@case("ac7-symlink")
def symlink(broker):
    result, volume = run_node(broker, request("symlink"))
    try:
        output = failed_with(result, "agent_patch_policy")
        no_commit(volume, output)
        return output["summary"]
    finally:
        drop(volume)


@case("ac7-gitmodules")
def gitmodules(broker):
    result, volume = run_node(broker, request("submodule"))
    try:
        output = failed_with(result, "agent_patch_policy")
        no_commit(volume, output)
        return output["summary"]
    finally:
        drop(volume)


@case("ac8-sweep-background-child")
def sweep(broker):
    """AI-3: a setsid'ed child that keeps writing is gone before the diff is collected (it would write SURVIVED)."""
    result, volume = run_node(broker, request("bgchild"))
    try:
        output = succeeded(result)
        patch = git_in(volume, "show", f"{output['snapshot']}:bg.txt")
        check("child-started" in patch, f"the background child never ran: {patch!r}")
        check("SURVIVED" not in patch, "the background child survived into diff collection")
        return "child started, did not survive the sweep"
    finally:
        drop(volume)


# ---------------------------------------------------------------------------------------------- package restore

NET = "net10.0"
PROBE = r"""import errno, json, os, socket
seen = {"credentials": sorted(name for name in os.environ if any(word in name.upper() for word in
        ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "CODEX_HOME", "ANTHROPIC", "OPENAI"))),
        "https_proxy": os.environ.get("HTTPS_PROXY")}
try:
    socket.getaddrinfo("example.com", 443)
    seen["dns"] = "resolved"
except OSError:
    seen["dns"] = "fails"
try:
    socket.create_connection(("1.1.1.1", 443), timeout=3).close()
    seen["direct"] = "CONNECTED"
except OSError as exc:
    seen["direct"] = errno.errorcode.get(exc.errno, type(exc).__name__)


def connect(host):
    try:
        with socket.create_connection(("egress", 3128), timeout=8) as sock:
            sock.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
            return int(sock.recv(256).decode("latin-1").split()[1])
    except (OSError, ValueError, IndexError) as exc:
        return type(exc).__name__


seen["connect_example"] = connect("example.com")
seen["connect_nuget"] = connect("api.nuget.org")
try:
    open("/state/e2e-forged.txt", "w").close()
    seen["state_write"] = "allowed"
except OSError as exc:
    seen["state_write"] = errno.errorcode.get(exc.errno, "error")
with open("/packages/e2e-probe.json", "w") as handle:
    json.dump(seen, handle)
"""


def csproj(packages=(), probe=False):
    refs = "".join(f'<PackageReference Include="{name}" Version="{version}" />' for name, version in packages)
    target = ("""<Target Name="E2EProbe" BeforeTargets="Restore" Condition="'$(NUGET_PACKAGES)' == '/packages/nuget'">
    <Exec Command="/usr/bin/python3 -B &quot;$(MSBuildProjectDirectory)/probe.py&quot;" ContinueOnError="true" /></Target>""" if probe else "")
    return (f'<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>{NET}</TargetFramework>'
            f'<ImplicitUsings>enable</ImplicitUsings><UseAppHost>false</UseAppHost></PropertyGroup>'
            f'<ItemGroup>{refs}</ItemGroup>{target}</Project>')


MANIFEST = json.dumps({"version": 1, "checks": [{"id": "acceptance", "criterion": "The acceptance program runs without a network",
                                                 "kind": "dotnet-run", "path": "app/app.csproj"}]})
FENCE_PROGRAM = """using System.Net;
using System.Net.Sockets;
bool resolved; try { Dns.GetHostEntry("example.com"); resolved = true; } catch { resolved = false; }
bool direct; try { using var client = new TcpClient(); direct = client.ConnectAsync("1.1.1.1", 443).Wait(3000) && client.Connected; } catch { direct = false; }
bool writable; try { File.WriteAllText("/packages/e2e-write.txt", "x"); writable = true; } catch { writable = false; }
Console.WriteLine($"DNS_FAILS={!resolved}");
Console.WriteLine($"DIRECT_UNREACHABLE={!direct}");
Console.WriteLine($"HTTPS_PROXY_UNSET={Environment.GetEnvironmentVariable("HTTPS_PROXY") is null}");
Console.WriteLine($"PACKAGES_READONLY={!writable}");
"""


def write_project(name, files):
    root = Path(IMPORTS["root"]) / name
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return name


def test_request(location):
    return {"projectId": str(uuid.uuid4()), "runId": str(uuid.uuid4()), "source": {"kind": "local", "location": location},
            "node": {"id": "test", "type": "test", "config": {"recipe": "project"}}, "connections": []}


def run_test_node(broker, req):
    """Run a project test node. Both the checkout volume and the package volume are dropped by the caller (and by the
    harness on failure), so a raising execute does not leak them."""
    if not hasattr(broker, "package_volume_name"):
        raise Failure("the runner has no Broker.package_volume_name (package restore is not implemented)")
    volume = broker.volume_name(req["projectId"], req["runId"])
    packages = broker.package_volume_name(req["projectId"], req["runId"])
    LAST_RESULT.update(result=None, volume=volume, extra=[packages])
    result = broker.execute(req)
    LAST_RESULT["result"] = result
    return result, volume, packages


def package_file(packages, path):
    return docker("run", "--rm", "--network", "none", "--user", "10001:10001", "--entrypoint", "cat",
                  "--label", f"devbox.studio.deployment={NAMESPACE}", "--label", "devbox.e2e=helper",
                  "-v", f"{packages}:/packages:ro", IMAGE, path).stdout.decode()


def test_succeeded(result):
    """Like succeeded(), with the tail of the first check's output in the message."""
    if result["status"] != "succeeded":
        detail = next((item.get("detail", "") for item in result["output"].get("verification", [])), "")
        if os.environ.get("E2E_VERBOSE"):
            detail = "\n".join(str(item.get("content", "")) for item in result["output"].get("artifacts", []))
        raise Failure(f"expected success, got {result['status']} {result['output'].get('errorCode')}: {result['output'].get('summary')} {detail[-int(os.environ.get("E2E_TAIL", 500)):]!r}")
    return result["output"]


def evidence_detail(output):
    check(output.get("verification"), f"no verification evidence: {output.get('summary')}")
    return output["verification"][0]["detail"]


@case("pkg-restore-fenced")
def restore_fenced(broker):
    """The restore job runs project code (an MSBuild Exec at restore time) with no credentials, no DNS, no route, only the
    registry hosts through the proxy and a read-only /state; the test job then runs with no network and a read-only /packages."""
    location = write_project("pkgfenced", {".studio/verification.json": MANIFEST, "app/app.csproj": csproj(probe=True),
                                           "app/probe.py": PROBE, "app/Program.cs": FENCE_PROGRAM})
    result, volume, packages = run_test_node(broker, test_request(location))
    try:
        output = test_succeeded(result)
        restore = output.get("packageRestore")
        check(isinstance(restore, dict) and restore.get("status") == "restored", f"packageRestore: {restore}")
        probe = json.loads(package_file(packages, "/packages/e2e-probe.json"))
        check(probe["credentials"] == [], f"credential variables in the restore job: {probe['credentials']}")
        check(probe["https_proxy"] == "http://egress:3128", f"HTTPS_PROXY={probe['https_proxy']}")
        check(probe["dns"] == "fails", f"example.com resolved in the restore job: {probe['dns']}")
        check(probe["direct"] in NO_ROUTE, f"direct 1.1.1.1:443 from the restore job: {probe['direct']}")
        check(probe["connect_example"] == 403, f"proxy answered {probe['connect_example']} to example.com")
        check(probe["connect_nuget"] in (200, 502), f"proxy answered {probe['connect_nuget']} to api.nuget.org")
        check(probe["state_write"] == "EROFS", f"/state write in the restore job: {probe['state_write']}")
        detail = evidence_detail(output)
        for marker in ("DNS_FAILS=True", "DIRECT_UNREACHABLE=True", "HTTPS_PROXY_UNSET=True", "PACKAGES_READONLY=True"):
            check(marker in detail, f"test job marker {marker} missing: {detail[-400:]}")
        assert_clean()
        return f"restore job fenced (dns {probe['dns']}, direct {probe['direct']}, proxy nuget {probe['connect_nuget']}, /state {probe['state_write']}); test job markers ok"
    finally:
        drop(volume)
        drop(packages)


FIXTURE_LIBRARY = {
    "lib/E2E.Fixture.csproj": f'<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>{NET}</TargetFramework>'
                              '<PackageId>E2E.Fixture</PackageId><Version>1.0.0</Version></PropertyGroup></Project>',
    "lib/Greeter.cs": "namespace E2E.Fixture; public static class Greeter { public static string Value() => \"fixture-1.0.0-e2e\"; }\n",
    "seed/seed.csproj": csproj([("E2E.Fixture", "1.0.0")]),
    "seed/Program.cs": "System.Console.WriteLine(E2E.Fixture.Greeter.Value());\n",
}


def pack_tar(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def seed_package_volume(packages):
    """Fill /packages/nuget offline: pack a tiny library into a throwaway feed, then restore a consumer from that feed
    with NUGET_PACKAGES=/packages/nuget, which leaves the package in the global-packages layout the runner caches."""
    docker("volume", "create", "--label", "devbox.studio.packages=true", "--label", f"devbox.studio.deployment={NAMESPACE}", packages)
    base = ("run", "--rm", "-i", "--network", "none", "--label", f"devbox.studio.deployment={NAMESPACE}", "--label", "devbox.e2e=helper",
            "-v", f"{packages}:/packages")
    docker(*base, "--user", "0", "--entrypoint", "sh", IMAGE, "-c", "chown 10001:10001 /packages && chmod 0750 /packages")
    script = ("set -e; mkdir -p /tmp/src /tmp/feed; tar -x -C /tmp/src; cd /tmp/src; "
              "dotnet pack lib/E2E.Fixture.csproj -c Release -o /tmp/feed --disable-build-servers -p:NuGetAudit=false >/dev/null; "
              "dotnet restore seed/seed.csproj --source /tmp/feed --disable-build-servers -p:NuGetAudit=false >/dev/null; "
              "test -f /packages/nuget/e2e.fixture/1.0.0/e2e.fixture.1.0.0.nupkg")
    docker(*base, "--user", "10001:10001", "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,exec,size=1g,mode=1777",
           "-e", "HOME=/tmp/home", "-e", "DOTNET_CLI_HOME=/tmp/home", "-e", "NUGET_PACKAGES=/packages/nuget", "-e", "DOTNET_NOLOGO=1",
           "-e", "DOTNET_CLI_TELEMETRY_OPTOUT=1", "-e", "MSBUILDDISABLENODEREUSE=1", "-e", "DOTNET_CLI_USE_MSBUILD_SERVER=0",
           "--entrypoint", "sh", IMAGE, "-c", script, input=pack_tar(FIXTURE_LIBRARY), timeout=600)


@case("pkg-offline-cache")
def offline_cache(broker):
    """The core proof, with no internet: a package already in the run's package volume (packed and restored locally) is
    enough for restore, and the test job then builds and runs against it offline through the read-only fallback folder."""
    location = write_project("pkgoffline", {
        ".studio/verification.json": MANIFEST, "app/app.csproj": csproj([("E2E.Fixture", "1.0.0")]),
        "app/Program.cs": "Console.WriteLine(\"FIXTURE=\" + E2E.Fixture.Greeter.Value());\n"})
    req = test_request(location)
    if not hasattr(broker, "package_volume_name"):
        raise Failure("the runner has no Broker.package_volume_name (package restore is not implemented)")
    packages = broker.package_volume_name(req["projectId"], req["runId"])
    LAST_RESULT.update(result=None, volume=broker.volume_name(req["projectId"], req["runId"]), extra=[packages])
    seed_package_volume(packages)
    result, volume, packages = run_test_node(broker, req)
    try:
        output = test_succeeded(result)
        restore = output.get("packageRestore")
        check(isinstance(restore, dict) and restore.get("status") == "restored" and restore.get("packages", 0) >= 1, f"packageRestore: {restore}")
        detail = evidence_detail(output)
        check("FIXTURE=fixture-1.0.0-e2e" in detail, f"the fixture package value is missing from the evidence: {detail[-400:]}")
        assert_clean()
        return f"{restore['packages']} package(s) from the volume, offline test printed the fixture value"
    finally:
        drop(volume)
        drop(packages)


@case("pkg-restore-online", online=True)
def restore_online(broker):
    """Needs the internet (--online): a real nuget.org package restores through the sidecar and runs offline, and a
    nonexistent package gives package_restore_failed with NU1101 and the restore log."""
    location = write_project("pkgonline", {
        ".studio/verification.json": MANIFEST, "app/app.csproj": csproj([("Newtonsoft.Json", "13.0.3")]),
        "app/Program.cs": "Console.WriteLine(Newtonsoft.Json.JsonConvert.SerializeObject(new { a = 1 }));\n"})
    result, volume, packages = run_test_node(broker, test_request(location))
    try:
        output = test_succeeded(result)
        check(output["packageRestore"]["status"] == "restored" and output["packageRestore"]["packages"] >= 1, f"packageRestore: {output['packageRestore']}")
        check('{"a":1}' in evidence_detail(output), f"Newtonsoft.Json output missing: {evidence_detail(output)[-300:]}")
    finally:
        drop(volume)
        drop(packages)
    location = write_project("pkgmissing", {
        ".studio/verification.json": MANIFEST, "app/app.csproj": csproj([("E2E.Does.Not.Exist.Package", "1.0.0")]),
        "app/Program.cs": "Console.WriteLine(1);\n"})
    result, volume, packages = run_test_node(broker, test_request(location))
    try:
        output = failed_with(result, "package_restore_failed")
        log = next((item for item in output.get("artifacts", []) if str(item.get("name", "")).endswith("package-restore.log")), None)
        check(log is not None and "NU1101" in log["content"], f"restore log artifact with NU1101 missing: {log}")
        assert_clean()
        return "Newtonsoft.Json 13.0.3 restored and ran offline; a missing package gave package_restore_failed (NU1101)"
    finally:
        drop(volume)
        drop(packages)


# ------------------------------------------------------------------------------------------------------ services

SERVICE_KEYS = {"db": "postgres", "cache": "redis"}
SERVICE_CHECK = r"""import errno, os, socket, time


def exchange(host, port, payload, size=64):
    with socket.create_connection((host, port), timeout=8) as sock:
        sock.sendall(payload)
        return sock.recv(size)


def expect(name, condition):
    print(f"{name}={'ok' if condition else 'BAD'}")
    assert condition, name


expect("ENV", all(key in os.environ for key in (
    "ConnectionStrings__db", "ConnectionStrings__cache", "STUDIO_SERVICE_DB_HOST", "STUDIO_SERVICE_DB_URL",
    "STUDIO_SERVICE_CACHE_HOST", "STUDIO_SERVICE_NAMES")))
expect("PG_SSLREQUEST_N", exchange("db", 5432, bytes.fromhex("0000000804d2162f"), 1) == b"N")
expect("REDIS_PONG", exchange("cache", 6379, b"PING\r\n").startswith(b"+PONG"))
try:
    socket.getaddrinfo("example.com", 443)
    dns = False
except OSError:
    dns = True
expect("DNS_FAILS", dns)
try:
    socket.create_connection(("1.1.1.1", 443), timeout=3).close()
    direct = "CONNECTED"
except OSError as exc:
    direct = errno.errorcode.get(exc.errno, type(exc).__name__)
expect("DIRECT_NO_ROUTE", direct in ("ENETUNREACH", "EHOSTUNREACH", "timeout", "TimeoutError"))
expect("HTTPS_PROXY_UNSET", "HTTPS_PROXY" not in os.environ)
time.sleep(float(os.environ.get("E2E_HOLD", "0")))
"""
SERVICES_MANIFEST = {"version": 1, "services": [{"name": "db", "kind": "postgres", "version": "17"}, {"name": "cache", "kind": "redis", "version": "7.2"}],
                     "checks": [{"id": "services", "criterion": "Both services answer and the step stays offline", "kind": "python", "path": "check_services.py"}]}
SERVICE_IMAGES = ("postgres:17-alpine", "redis:7.2-alpine")


def require_images(*images):
    for image in images:
        if docker("image", "inspect", image, check_status=False).returncode:
            raise Failure(f"image {image} is missing locally: pull it first or use --online")


def service_project(name, manifest, script=SERVICE_CHECK, hold=0):
    files = {".studio/verification.json": json.dumps(manifest), "check_services.py": script.replace('"E2E_HOLD", "0"', f'"E2E_HOLD", "{hold}"')}
    return write_project(name, files)


def check_services_evidence(output, expected):
    services = output.get("services")
    check(isinstance(services, dict) and services.get("status") == "ready", f"services evidence: {services}")
    items = {item["name"]: item for item in services["items"]}
    check(set(items) == set(expected), f"service items {sorted(items)}")
    for name, version in expected.items():
        item = items[name]
        check(item["status"] == "healthy" and re.search(version, item.get("serverVersion", "")), f"service {name}: {item}")
        check(str(item.get("imageId", "")).startswith("sha256:"), f"service {name} imageId: {item}")
    return items


@case("svc-test-step")
def svc_test_step(broker):
    """E2E-1: a test step with postgres and redis. The check reaches both on the services network, and the step is still offline."""
    require_images(*SERVICE_IMAGES)
    result, volume, packages = run_test_node(broker, test_request(service_project("svcstep", SERVICES_MANIFEST)))
    try:
        output = test_succeeded(result)
        items = check_services_evidence(output, {"db": r"PostgreSQL\) 17\.", "cache": "Redis"})
        detail = evidence_detail(output)
        for marker in ("ENV=ok", "PG_SSLREQUEST_N=ok", "REDIS_PONG=ok", "DNS_FAILS=ok", "DIRECT_NO_ROUTE=ok", "HTTPS_PROXY_UNSET=ok"):
            check(marker in detail, f"check marker {marker} missing: {detail[-400:]}")
        assert_clean()
        return f"db {items['db']['serverVersion']}, cache {items['cache']['serverVersion']}; check passed offline"
    finally:
        drop(volume)
        drop(packages)


def service_containers():
    names = docker("ps", "--filter", "label=devbox.studio.service=true", "--filter", SCOPE, "--format", "{{.Names}}").stdout.decode().split()
    return names


@case("svc-hardening")
def svc_hardening(broker):
    """E2E-4: a running service container has the hardening of the contract: read-only rootfs, no capabilities, no
    bind or volume mounts, no published ports, no-new-privileges, memory limit, and a services network without egress."""
    require_images(*SERVICE_IMAGES)
    import threading
    inspected, stop = {}, threading.Event()

    def watch():
        while not stop.is_set() and len(inspected) < 2:
            for name in service_containers():
                call = docker("inspect", name, check_status=False)
                if call.returncode == 0 and name not in inspected:
                    inspected[name] = json.loads(call.stdout.decode())[0]
            stop.wait(0.3)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    result, volume, packages = run_test_node(broker, test_request(service_project("svchard", SERVICES_MANIFEST, hold=15)))
    stop.set()
    watcher.join(timeout=30)
    try:
        test_succeeded(result)
        check(len(inspected) == 2, f"inspected service containers: {sorted(inspected)}")
        summary = []
        for name, info in inspected.items():
            host = info["HostConfig"]
            check(host["ReadonlyRootfs"] is True, f"{name}: ReadonlyRootfs {host['ReadonlyRootfs']}")
            check(host["CapDrop"] in (["ALL"], ["CAP_ALL"]) and not host.get("CapAdd"), f"{name}: caps drop {host['CapDrop']} add {host.get('CapAdd')}")
            check("no-new-privileges" in " ".join(host["SecurityOpt"] or []), f"{name}: SecurityOpt {host['SecurityOpt']}")
            check(not host["Privileged"] and host["NetworkMode"] != "host", f"{name}: privileged/host network")
            check(not host["PortBindings"], f"{name}: PortBindings {host['PortBindings']}")
            check(not host["PublishAllPorts"], f"{name}: PublishAllPorts")
            check(host["Memory"] > 0 and host["MemorySwap"] == host["Memory"], f"{name}: memory {host['Memory']} swap {host['MemorySwap']}")
            check(host["PidsLimit"] and host["PidsLimit"] > 0, f"{name}: PidsLimit {host['PidsLimit']}")
            check(host["Tmpfs"], f"{name}: no tmpfs mounts")
            types = sorted({mount["Type"] for mount in info["Mounts"]})
            check(not set(types) - {"tmpfs"}, f"{name}: mounts of type {types}: {info['Mounts']}")
            check(info["Config"]["User"] not in ("", "0", "root", "0:0"), f"{name}: user {info['Config']['User']!r}")
            check(len(info["NetworkSettings"]["Networks"]) == 1, f"{name}: networks {list(info['NetworkSettings']['Networks'])}")
            summary.append(f"{name.split('-')[-1]}: user {info['Config']['User']}, mem {host['Memory'] // 2**20}m, tmpfs {', '.join(sorted(host['Tmpfs']))}")
        assert_clean()
        return "; ".join(summary)
    finally:
        drop(volume)
        drop(packages)


@case("svc-invalid")
def svc_invalid(broker):
    """E2E-3: an unknown kind is invalid_verification (repairable, exit code 1), and no service network or container was created."""
    manifest = {"version": 1, "services": [{"name": "docs", "kind": "mongo"}],
                "checks": [{"id": "services", "criterion": "never runs", "kind": "python", "path": "check_services.py"}]}
    result, volume, packages = run_test_node(broker, test_request(service_project("svcinvalid", manifest, script="print('ran')\n")))
    try:
        output = failed_with(result, "invalid_verification")
        check(output.get("exitCode") == 1, f"exitCode {output.get('exitCode')}")
        check("mongo" in output["summary"], f"summary does not name the kind: {output['summary']}")
        check("services" not in output or output["services"].get("status") != "ready", f"services evidence: {output.get('services')}")
        assert_clean()
        return output["summary"][:160]
    finally:
        drop(volume)
        drop(packages)


@case("svc-agent-session")
def svc_agent_session(broker):
    """E2E-2: the agent session reaches the declared redis service by name, runs verification_cli with the service
    environment (no servicesMissing), keeps the egress fence, and the services are gone before the importer runs."""
    require_images("redis:7.2-alpine")
    manifest = {"version": 1, "services": [{"name": "cache", "kind": "redis", "version": "7.2"}],
                "checks": [{"id": "cache", "criterion": "redis answers", "kind": "python", "path": "check_cache.py"}]}
    check_source = ("import socket\nwith socket.create_connection(('cache', 6379), timeout=8) as s:\n    s.sendall(b'PING\\r\\n')\n"
                    "    assert s.recv(16).startswith(b'+PONG')\nprint('PONG')\n")
    location = write_project("svcsession", {".studio/verification.json": json.dumps(manifest), "check_cache.py": check_source, "README.md": "# svc\n"})
    req = request("svc")
    req["source"]["location"] = location
    result, volume = run_node(broker, req)
    try:
        output = succeeded(result)
        seen = observations(result)
        check(seen["redis_ping"] == "+PONG", f"redis ping from the session: {seen['redis_ping']}")
        check(any(name.startswith("ConnectionStrings__cache") for name in seen["service_env"]) and "STUDIO_SERVICE_NAMES" in seen["service_env"],
              f"service environment: {seen['service_env']}")
        check(seen["verification"] == {"exit": 0, "valid": True, "servicesMissing": False}, f"verification: {seen['verification']}")
        check(seen["dns_example.com"] != "allowed", "example.com resolved inside the session")
        check(seen["direct_1.1.1.1:443"] in NO_ROUTE, f"direct internet from the session: {seen['direct_1.1.1.1:443']}")
        check(seen["proxy_env"] == "http://egress:3128" and seen["proxy_reachable"] == "CONNECTED", "egress proxy not usable from the session")
        check(seen["connect_example.com"] == 403, f"proxy answered {seen['connect_example.com']} to example.com")
        check(not service_containers(), f"services still running after the step: {service_containers()}")
        check_services_evidence(output, {"cache": "Redis"})
        return "session pinged cache, verification ran with the services, egress fence unchanged, services removed"
    finally:
        drop(volume)


@case("svc-rabbitmq-online", online=True)
def svc_rabbitmq(broker):
    """E2E-5 (--online pulls the image if missing): rabbitmq runs healthy under the hardened argv (read-only rootfs,
    no capabilities, tmpfs data) and answers the AMQP 0-9-1 protocol header with a method frame (type 1)."""
    script = ("import socket\n"
              "with socket.create_connection(('mq', 5672), timeout=10) as s:\n"
              "    s.sendall(b'AMQP\\x00\\x00\\x09\\x01')\n"
              "    frame = s.recv(8)\n"
              "assert frame[:1] == b'\\x01', frame\nprint('AMQP_METHOD_FRAME=ok')\n")
    manifest = {"version": 1, "services": [{"name": "mq", "kind": "rabbitmq", "version": "4.1"}],
                "checks": [{"id": "amqp", "criterion": "RabbitMQ answers the AMQP header", "kind": "python", "path": "check_services.py"}]}
    result, volume, packages = run_test_node(broker, test_request(service_project("svcmq", manifest, script=script)))
    try:
        output = result["output"]
        services = output.get("services")
        if result["status"] != "succeeded":
            logs = [str(item.get("content", ""))[-1500:] for item in output.get("artifacts", []) if "services.log" in str(item.get("name"))]
            raise Failure(f"rabbitmq step {result['status']} {output.get('errorCode')}: {output.get('summary')} services={services} logs={logs}")
        items = check_services_evidence(output, {"mq": r"\d"})
        check("AMQP_METHOD_FRAME=ok" in evidence_detail(output), f"AMQP marker missing: {evidence_detail(output)[-300:]}")
        assert_clean()
        return f"rabbitmq {items['mq']['serverVersion']} healthy under the hardened argv; AMQP method frame received"
    finally:
        drop(volume)
        drop(packages)


@case("real-codex-tools")
def real_codex_tools(broker):
    """The real codex in the real job image, under the agent argv/environment of default_launch and with no network,
    offers the model exactly its command, stdin, patch and tool-search tools, and executes a command and a patch."""
    real = f"e2e-studio-job-real:{NAMESPACE}"
    docker("build", "--target", "studio-job", "-t", real, str(ROOT), timeout=1800)
    name = f"e2e-real-codex-{uuid.uuid4().hex[:8]}"
    try:
        docker("create", "--name", name, "--network", "none", "--label", f"devbox.studio.deployment={NAMESPACE}",
               "--tmpfs", "/tmp:rw,nosuid,nodev,exec,size=1g,mode=1777", "--entrypoint", "/usr/bin/python3", real,
               "-I", "/probe.py")
        docker("cp", str(Path(__file__).with_name("real_codex_probe.py")), f"{name}:/probe.py")
        call = docker("start", "--attach", name, check_status=False, timeout=300)
        check(call.returncode == 0, f"probe exited {call.returncode}: {call.stderr.decode()[-600:]}")
        report = json.loads(call.stdout.decode().strip().splitlines()[-1])
        check(report["exit"] == 0 and report["stderr"] == "", f"codex exit {report['exit']}, stderr {report['stderr']!r}")
        sdks, build = report["dotnet"]["sdks"], report["dotnet"]["build"]
        check(sdks["exit"] == 0 and "10." in sdks["stdout"] and "11." in sdks["stdout"], f"dotnet --list-sdks under the agent environment: {sdks}")
        check(build["exit"] == 0, f"dotnet build under the agent environment and no network: {build}")
        check(report["cargo"]["exit"] == 0 and report["cargo"]["stdout"].startswith("cargo "), f"cargo --version: {report['cargo']}")
        check(report["lingering"] == [], f"processes left after dotnet build: {report['lingering']}")
        tools = ["apply_patch", "exec_command", "tool_search", "write_stdin"]
        check(report["requests"] and all(offered == tools for offered in report["requests"]),
              f"tools offered to the model: {report['requests']}")
        check(report["files"] == {"probe_shell.txt": "shell-ran\n", "probe_patch.txt": "patched\n"}, f"files: {report['files']}")
        # The parser of container C reads the real 0.180 stream that this very session produced.
        sys.path.insert(0, str(ROOT / "studio" / "runner"))
        import agent_trace
        entries = [{"t": 100 * number, "s": "o", "j": json.loads(line)} for number, line in enumerate(report["stdout"].splitlines())]
        trace = agent_trace.build("codex", {"version": 1, "entries": entries, "omitted": 0}, {"durationMs": 1}, [], [])
        check(trace is not None, "agent_trace.build returned nothing for the real codex stream")
        commands = [event for event in trace["events"] if event["kind"] == "command"]
        files = [event for event in trace["events"] if event["kind"] == "file"]
        check(len(commands) == 1 and "probe_shell.txt" in commands[0]["command"] and commands[0]["exitCode"] == 0,
              f"command events from the real stream: {commands}")
        check(len(files) == 1 and files[0]["action"] == "add" and files[0]["paths"][0].endswith("probe_patch.txt"),
              f"file events from the real stream: {files}")
        check(trace["totals"]["turns"] == 1 and trace["totals"]["outputTokens"] == 3, f"totals from the real stream: {trace['totals']}")
        return (f"{len(report['requests'])} model requests, each offering exactly {', '.join(tools)}; command and patch executed; "
                f"agent_trace parsed {len(trace['events'])} real events")
    finally:
        docker("rm", "--force", name, check_status=False)
        docker("image", "rm", "--force", real, check_status=False)


@case("ac8-timeout")
def timeout(broker):
    """AC-8: a hung agent is killed at the limit (120 s minimum); partial work is discarded; no commit."""
    result, volume = run_node(broker, request("timeout", timeout=120))
    try:
        output = failed_with(result, "agent_timeout")
        no_commit(volume, output)
        assert_clean()
        assert_no_credential(result, volume)
        return output["summary"]
    finally:
        drop(volume)


def terminate(signum, frame):
    raise SystemExit(128 + signum)  # unwinds through the finally blocks that remove containers, volumes and the image


def main():
    signal.signal(signal.SIGTERM, terminate)
    cli = argparse.ArgumentParser()
    cli.add_argument("--case", action="append")
    cli.add_argument("--keep-image", action="store_true")
    cli.add_argument("--list", action="store_true")
    cli.add_argument("--online", action="store_true", help="also allow cases that need the internet (nuget.org)")
    args = cli.parse_args()
    if args.list:
        print("\n".join(name + (" (online, needs --online)" if name in ONLINE_CASES else "") for name in CASES))
        return 0
    names = args.case or [name for name in CASES if args.online or name not in ONLINE_CASES]
    unknown = [name for name in names if name not in CASES]
    if unknown:
        print("unknown case:", ", ".join(unknown))
        return 2
    gated = [name for name in names if name in ONLINE_CASES and not args.online]
    if gated:
        print("these cases need the internet; add --online:", ", ".join(gated))
        return 2
    version = docker("version", "--format", "{{.Server.Version}}").stdout.decode().strip()
    print(f"Docker server {version}; namespace {NAMESPACE}")
    docker("build", "--target", "studio-job-fake", "-t", IMAGE, str(ROOT), timeout=1800)
    imports = tempfile.mkdtemp(prefix="e2e-imports-")
    verdicts = []
    try:
        make_project(imports)
        IMPORTS["root"] = imports
        broker = setup_broker(imports)
        for name in names:
            try:
                detail = CASES[name](broker)
                assert_clean()
                verdicts.append((name, True, detail))
            except Exception as exc:
                if not isinstance(exc, Failure):
                    traceback.print_exc()
                verdicts.append((name, False, f"{type(exc).__name__}: {exc}"))
                broker.prune_agents()
                drop(LAST_RESULT.get("volume", "none"))
                for extra in LAST_RESULT.get("extra", []):
                    drop(extra)
            print(("PASS " if verdicts[-1][1] else "FAIL ") + name + " - " + verdicts[-1][2], flush=True)
    finally:
        shutil.rmtree(imports, ignore_errors=True)
        remaining = leftovers()
        for line in remaining:
            docker("rm", "--force", line.split(":", 1)[1], check_status=False)
            docker("network", "rm", line.split(":", 1)[1], check_status=False)
        volumes = docker("volume", "ls", "--quiet", "--filter", SCOPE).stdout.decode().split()
        for volume in volumes:
            drop(volume)
        if not args.keep_image:
            docker("image", "rm", "--force", IMAGE, check_status=False)
    failed = [name for name, passed, _ in verdicts if not passed]
    print(f"\n{len(verdicts) - len(failed)}/{len(verdicts)} cases passed" + (f"; FAILED: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
