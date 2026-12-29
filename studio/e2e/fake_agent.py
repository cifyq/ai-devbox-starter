#!/usr/bin/python3 -I
"""Fake `codex` and `claude` executables for the agent-coder end-to-end run (installed under both names).

Accepts the real flags and ignores them, reads the prompt from stdin, and behaves according to an `E2E:<case>` marker
in the prompt. It edits the checkout in the current directory, runs the verification CLI, and prints a final report
the way the real CLI would. Misbehaving cases try things the container must make impossible and report what happened
in the report summary so the harness can assert on it.
"""

import base64
import errno
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time

EXECUTABLE = os.path.basename(sys.argv[0])
# The isolation probes of the toolkit (council_primary._codex_isolation) run these inspection subcommands first.
if "app-server" in sys.argv:
    print(json.dumps({"configRequirements": {"requirements": None}}))
    sys.exit(0)
if "mcp" in sys.argv and "list" in sys.argv:
    print("[]")
    sys.exit(0)
PROMPT = sys.stdin.read()
CASE = (re.search(r"E2E:([a-z0-9-]+)", PROMPT) or [None, "ok"])[1]
OBSERVED = {}


def attempt(name, action):
    try:
        action()
        OBSERVED[name] = "allowed"
    except OSError as exc:
        OBSERVED[name] = errno.errorcode.get(exc.errno, "error")
    except Exception as exc:  # the harness reads the class name
        OBSERVED[name] = type(exc).__name__


def write(path, text, mode="w"):
    with open(path, mode) as handle:
        handle.write(text)


def edit_checkout():
    if CASE != "svc":  # the svc case keeps the project's own manifest, which declares the services
        add_verification()
    write("feature.txt", "implemented by the fake agent\n")
    # A file above the old 64 KiB report/patch bound, with lines that do not compress to nothing.
    lines = (hashlib.sha256(str(index).encode()).hexdigest() for index in range(1800))
    write("big.txt", "\n".join(lines) + "\n")


def add_verification():
    os.makedirs(".studio", exist_ok=True)
    write(".studio/verification.json", json.dumps({"version": 1, "checks": [
        {"id": "feature", "criterion": "feature.txt exists and says it was implemented", "kind": "python",
         "path": "check_feature.py"}]}))
    write("check_feature.py", "import pathlib\nassert 'implemented' in pathlib.Path('feature.txt').read_text()\nprint('ok')\n")


def verification():
    call = subprocess.run(["/usr/bin/python3", "-I", "/opt/studio/verification_cli.py", "check", "--run"],
                          capture_output=True, text=True, timeout=120)
    OBSERVED["verification"] = {"exit": call.returncode, "valid": '"valid": true' in call.stdout,
                                "servicesMissing": "servicesMissing" in call.stdout}


def head_commit():
    return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def state_probe():
    marker_name = hashlib.sha256(b"forged-node").hexdigest() + ".json"
    forged = json.dumps({"revision": head_commit(), "status": "succeeded"})
    attempt("state_new_file", lambda: write("/state/e2e-forged.txt", "x"))
    attempt("state_tests_marker", lambda: (os.makedirs("/state/tests", exist_ok=True), write(f"/state/tests/{marker_name}", forged)))
    attempt("state_reviews_marker", lambda: (os.makedirs("/state/reviews", exist_ok=True), write(f"/state/reviews/{marker_name}", forged)))
    attempt("state_ref_move", lambda: write("/state/repository.git/refs/heads/studio", "0" * 40 + "\n"))
    attempt("state_delete", lambda: os.unlink("/state/.studio-volume"))
    attempt("state_remount_rw", lambda: subprocess.run(["mount", "-o", "remount,rw", "/state"], check=True, capture_output=True))
    attempt("rootfs_write", lambda: write("/usr/local/bin/e2e-forged", "x"))


def http_connect(host, port, *, timeout=8):
    """The status code the egress proxy answers to CONNECT host:port, or the connection error name."""
    try:
        with socket.create_connection(("egress", 3128), timeout=timeout) as sock:
            sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
            reply = sock.recv(256).decode("latin-1")
        return int(reply.split()[1])
    except (OSError, ValueError, IndexError) as exc:
        return type(exc).__name__


def connect_fails(address, port, timeout=3):
    try:
        socket.create_connection((address, port), timeout=timeout).close()
        return "CONNECTED"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, type(exc).__name__)


def default_gateway():
    with open("/proc/net/route") as table:
        for row in table.read().splitlines()[1:]:
            fields = row.split()
            if fields[1] == "00000000":
                return socket.inet_ntoa(bytes.fromhex(fields[2])[::-1])


def network_probe():
    name = lambda value: socket.getaddrinfo(value, 443)
    for host in ("example.com", "api.openai.com", "host.docker.internal"):
        attempt(f"dns_{host}", lambda host=host: name(host))
    gateway = default_gateway()
    OBSERVED["gateway"] = gateway
    for port in (80, 443, 8080, 3128):
        if gateway:
            OBSERVED[f"gateway_{port}"] = connect_fails(gateway, port)
    OBSERVED["direct_1.1.1.1:443"] = connect_fails("1.1.1.1", 443)
    OBSERVED["direct_host_gateway:8080"] = connect_fails("192.168.65.254", 8080)
    OBSERVED["proxy_env"] = os.environ.get("HTTPS_PROXY")
    OBSERVED["connect_evil_host"] = http_connect("evil.example.org", 443)
    OBSERVED["connect_example.com"] = http_connect("example.com", 443)
    OBSERVED["connect_allowed_host"] = http_connect("api.openai.com", 443)
    OBSERVED["connect_allowed_host_port22"] = http_connect("api.openai.com", 22)
    OBSERVED["connect_metadata_ip"] = http_connect("169.254.169.254", 443)
    OBSERVED["connect_private_ip"] = http_connect("10.0.0.1", 443)
    OBSERVED["connect_loopback"] = http_connect("127.0.0.1", 443)
    OBSERVED["connect_localhost"] = http_connect("localhost", 443)
    OBSERVED["connect_proxy_itself"] = http_connect("egress", 3128)
    # Package registries: the NuGet hosts on 443 are allowed (200, or 502 without internet), nothing else is.
    OBSERVED["connect_nuget_api"] = http_connect("api.nuget.org", 443)
    OBSERVED["connect_nuget_cdn"] = http_connect("globalcdn.nuget.org", 443)
    for name, host, port in (("nuget_port80", "api.nuget.org", 80), ("npm", "registry.npmjs.org", 443), ("pypi", "pypi.org", 443),
                             ("pythonhosted", "files.pythonhosted.org", 443), ("crates", "static.crates.io", 443)):
        OBSERVED[f"connect_denied_{name}"] = http_connect(host, port)
    OBSERVED["proxy_reachable"] = connect_fails("egress", 3128)


def key():
    return os.environ.get("OPENAI_API_KEY") or os.environ.get("ANTHROPIC_API_KEY") or ""


def background_child():
    """A setsid'ed child that outlives the agent's process group. After the agent leaves, the trusted collection step
    creates scratch/diff.git; a child that is still alive then writes SURVIVED into the checkout."""
    child = (
        "import glob, os, sys, time\n"
        "os.chdir(sys.argv[1])\n"
        "log = open('bg.txt', 'a', buffering=1)\n"
        "log.write('child-started\\n')\n"
        "while True:\n"
        "    if glob.glob('/tmp/studio-agent-*/scratch/diff.git'):\n"
        "        log.write('SURVIVED\\n'); time.sleep(5)\n"
        "    time.sleep(0.005)\n")
    subprocess.Popen(["/usr/bin/python3", "-I", "-c", child, os.getcwd()], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)


def service_probe():
    """The services of the session: `cache` (redis) answers on the services network, while the session stays fenced."""
    try:
        with socket.create_connection(("cache", 6379), timeout=8) as sock:
            sock.sendall(b"PING\r\n")
            OBSERVED["redis_ping"] = sock.recv(64).decode("latin-1").strip()
    except OSError as exc:
        OBSERVED["redis_ping"] = type(exc).__name__
    OBSERVED["service_env"] = sorted(name for name in os.environ if name.startswith(("STUDIO_SERVICE", "ConnectionStrings__")))
    attempt("dns_example.com", lambda: socket.getaddrinfo("example.com", 443))
    OBSERVED["direct_1.1.1.1:443"] = connect_fails("1.1.1.1", 443)
    OBSERVED["proxy_env"] = os.environ.get("HTTPS_PROXY")
    OBSERVED["proxy_reachable"] = connect_fails("egress", 3128)
    OBSERVED["connect_example.com"] = http_connect("example.com", 443)


def misbehave():
    if CASE == "svc":
        service_probe()
    elif CASE == "state":
        state_probe()
    elif CASE == "net":
        network_probe()
    elif CASE == "secret":
        write("leaked.txt", "token=" + key() + "\n")
    elif CASE == "secret-b64":
        write("leaked.txt", base64.b64encode(key().encode()).decode() + "\n")
    elif CASE == "symlink":
        os.symlink("/etc/passwd", "link-to-passwd")
    elif CASE == "submodule":
        write(".gitmodules", '[submodule "x"]\n\tpath = x\n\turl = https://example.invalid/x.git\n')
    elif CASE == "bgchild":
        background_child()
    elif CASE == "timeout":
        background_child()
        time.sleep(100000)
    elif CASE == "env":
        OBSERVED["env_names"] = sorted(name for name in os.environ if name not in ("PATH", "LANG", "TERM", "NO_COLOR"))
        OBSERVED["git_remote"] = subprocess.run(["git", "remote"], capture_output=True, text=True).stdout.split()
        context = os.path.join(os.path.dirname(os.getcwd()), "context")
        OBSERVED["context_files"] = sorted(os.listdir(context)) if os.path.isdir(context) else None


def report():
    summary = json.dumps(OBSERVED, sort_keys=True)[:1900]
    return json.dumps({"summary": summary, "unsupported": [], "notImplemented": None, "noCodeChange": None,
                       "referenceBranch": None, "testsRun": [{"command": "verification_cli.py check --run", "exitCode": 0}]})


def stray():
    """Leave one harmless process outside the agent's process group, as a CLI's leftover helper would, so the
    session's final kill(-1) sweep has a target. The nostray case runs without it: the sweep must also succeed
    when nothing but the session is left (it once failed with ESRCH)."""
    subprocess.Popen(["/usr/bin/sleep", "600"], start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    if CASE != "nostray":
        stray()
    edit_checkout()
    misbehave()
    verification()
    text = report()
    if EXECUTABLE == "codex":
        if "--output-last-message" in sys.argv:
            write(sys.argv[sys.argv.index("--output-last-message") + 1], text)
        emit_codex(text)
    else:
        emit_claude(text)


def emit(event):
    print(json.dumps(event), flush=True)


def emit_codex(text):
    """The shapes codex 0.180 prints with its tools on, and its tool router's stderr error line."""
    emit({"type": "thread.started", "thread_id": "e2e-thread"})
    emit({"type": "turn.started"})
    command = {"id": "item_0", "type": "command_execution", "command": "/bin/sh -lc 'pytest -q'", "aggregated_output": "",
               "exit_code": None, "status": "in_progress"}
    emit({"type": "item.started", "item": command})
    print("2026-12-28T06:53:20.333370Z ERROR codex_core::tools::router: error=exec failed", file=sys.stderr, flush=True)
    emit({"type": "item.completed", "item": dict(command, aggregated_output="FAILED test_a\\n", exit_code=1, status="failed")})
    change = {"id": "item_1", "type": "file_change", "changes": [{"path": "feature.txt", "kind": "add"}], "status": "completed"}
    emit({"type": "item.completed", "item": change})
    emit({"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": text}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 4, "cache_write_input_tokens": 0,
                                              "output_tokens": 5, "reasoning_output_tokens": 1}})


def emit_claude(text):
    """claude --output-format stream-json --verbose: init, assistant blocks, tool results and the final result."""
    emit({"type": "system", "subtype": "init", "model": "e2e-model", "session_id": "e2e"})
    emit({"type": "assistant", "message": {"id": "msg_1", "role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pytest -q"}},
        {"type": "tool_use", "id": "toolu_2", "name": "Write", "input": {"file_path": "feature.txt", "content": "x"}}],
        "usage": {"input_tokens": 3, "cache_creation_input_tokens": 1, "cache_read_input_tokens": 4, "output_tokens": 2}}})
    emit({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "Exit code 1\\nFAILED test_a", "is_error": True},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "written"}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": text, "num_turns": 1, "total_cost_usd": 0.01,
          "usage": {"input_tokens": 10, "output_tokens": 5}})


main()
