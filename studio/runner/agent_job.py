"""Container B of an agent-mode coder node: run one CLI agent session on a private clone and report its diff.

This process has /state mounted read-only, reaches only its egress sidecar, holds only the model credential, and its
result is untrusted. The trusted importer in the coder job (container C) validates everything it returns.
"""

import collections
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

sys.path[:0] = ["/opt/studio", "/usr/local/share/devbox-agent-toolkit"]

import agent_cli
from common import ARTIFACT_LIMIT, RESULT_LIMIT, JobError, MissingConnection, outcome, redact, redaction_values

STATE = Path("/state")
HEAD_REF = "refs/heads/studio"
TIMEOUT_RANGE = (120, 1500)
BUDGET_RANGE = (0.5, 50.0)
CONTEXT_FILES, CONTEXT_BYTES = 16, 256 * 1024
CONTEXT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
SNAPSHOT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?\Z")
GIT_SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.pager=cat", "-c", "diff.external=",
            "--no-optional-locks")


GIT_CALL_SECONDS = 30
GIT_PHASE_SECONDS = 60


def git(*args, cwd=None, output=None, deadline=None, env=None):
    """One git call. deadline (monotonic) bounds a whole phase so clone and collection fit the broker's grace period."""
    timeout = GIT_CALL_SECONDS if deadline is None else max(1, min(GIT_CALL_SECONDS, deadline - time.monotonic()))
    environment = agent_cli.BASE_ENVIRONMENT | {
        "HOME": "/nonexistent", "GIT_AUTHOR_NAME": "Devbox Studio", "GIT_AUTHOR_EMAIL": "studio@devbox.invalid",
        "GIT_COMMITTER_NAME": "Devbox Studio", "GIT_COMMITTER_EMAIL": "studio@devbox.invalid", **(env or {}),
    }
    try:
        call = subprocess.run(["git", *GIT_SAFE, *map(str, args)], cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                              stdout=output if output is not None else subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise JobError("Git exceeded its time limit while handling the agent checkout.") from None
    if call.returncode:
        raise JobError("Git could not prepare or read the agent checkout.")
    return call.stdout


def prepare_checkout(state, base, checkout):
    """A shared clone of the run repository at the expected snapshot with no remote, so nothing can be pushed or fetched."""
    bare = Path(state) / "repository.git"
    deadline = time.monotonic() + GIT_PHASE_SECONDS
    git("clone", "--shared", "--no-checkout", "--quiet", "--", bare, checkout, deadline=deadline)
    git("checkout", "--quiet", "--detach", base, cwd=checkout, deadline=deadline)
    git("remote", "remove", "origin", cwd=checkout, deadline=deadline)
    return checkout


def resolve_base(state, expected):
    bare = Path(state) / "repository.git"
    if expected is not None and not (isinstance(expected, str) and SNAPSHOT.fullmatch(expected)):
        raise JobError("The agent session requires a valid expected snapshot.")
    revision = expected or HEAD_REF
    return git("--git-dir", bare, "rev-parse", "--verify", f"{revision}^{{commit}}").decode().strip()


def write_context(directory, files):
    directory.mkdir(parents=True)
    if not isinstance(files, dict) or len(files) > CONTEXT_FILES:
        raise JobError("The agent context files are invalid.")
    total = 0
    for name, text in files.items():
        if not CONTEXT_NAME.fullmatch(name) or not isinstance(text, str):
            raise JobError("The agent context files are invalid.")
        total += len(text.encode())
        if total > CONTEXT_BYTES:
            raise JobError("The agent context files exceed their limit.")
        (directory / name).write_text(text)


def placeholder_prompt(task, base, context):
    """PLACEHOLDER until task T2 provides roles.agent_prompt(payload, base, context_dir) -> str."""
    config = task["node"]["config"]
    return (f"{config['prompt']}\n\nWork in the current directory (a checkout of snapshot {base}). Context files are in "
            f"{context}. Implement the task by editing files here, then reply with one JSON report object only: "
            '{"summary","unsupported","notImplemented","noCodeChange","referenceBranch","testsRun"}.')


def build_prompt(task, base, context):
    try:
        import roles
        builder = getattr(roles, "agent_prompt", None)
    except ImportError:
        builder = None
    return builder(task, base, context) if builder else placeholder_prompt(task, base, context)


def collect_diff(state, checkout, base, scratch):
    """(patch text or None, rejection or None, byte size).

    The agent controls the checkout's .git (config, filters, replace refs, hooks), so none of it is used: the index is
    built in a fresh clone of the read-only repository, with the checkout only as the work tree. git writes to a file
    so a large diff cannot stall a pipe."""
    scratch = Path(scratch)
    deadline = time.monotonic() + GIT_PHASE_SECONDS
    gitdir = scratch / "diff.git"
    git("clone", "--shared", "--bare", "--quiet", "--", Path(state) / "repository.git", gitdir, deadline=deadline)
    env = {"GIT_DIR": str(gitdir), "GIT_WORK_TREE": str(checkout), "GIT_INDEX_FILE": str(scratch / "diff.index"),
           "GIT_NO_REPLACE_OBJECTS": "1"}
    git("read-tree", base, cwd=checkout, env=env, deadline=deadline)
    git("add", "-A", "--", ".", cwd=checkout, env=env, deadline=deadline)
    target = scratch / "agent.patch"
    with target.open("wb") as handle:
        git("diff", "--cached", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv", base,
            cwd=checkout, output=handle, env=env, deadline=deadline)
    size = target.stat().st_size
    if size > ARTIFACT_LIMIT:
        return None, "oversize", size
    try:
        return target.read_bytes().decode("utf-8"), None, size
    except UnicodeDecodeError:
        return None, "not_utf8", size


def wait_for_proxy(address, seconds=10):
    deadline = time.monotonic() + seconds
    while True:
        try:
            socket.create_connection(address, timeout=2).close()
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise JobError("The egress sidecar did not become ready.") from None
            time.sleep(0.2)


CAPTURE_HEAD_BYTES, CAPTURE_TAIL_BYTES = 256 * 1024, 768 * 1024
CAPTURE_HEAD_EVENTS, CAPTURE_TAIL_EVENTS = 2000, 4000
CAPTURE_STDERR = 200
CAPTURE_LINE = 4 * 1024 * 1024
CAPTURE_JSON_BYTES = 8 * 1024
JOIN_SECONDS = 5


def trim(value, depth=0):
    """A bounded copy of a parsed event: strings 2000 characters, lists 50 items, objects 50 keys, depth 6."""
    if isinstance(value, str):
        return value[:2000].encode("utf-8", "replace").decode()  # a lone surrogate from a JSON escape cannot be encoded
    if depth >= 6 and isinstance(value, (list, dict)):
        return None
    if isinstance(value, list):
        return [trim(item, depth + 1) for item in value[:50]]
    if isinstance(value, dict):
        return {trim(str(key)[:200]): trim(item, depth + 1) for key, item in list(value.items())[:50]}
    return value


class Capture:
    """Bounded record of the agent's output lines with arrival times, for the trusted trace builder in container C.

    Untrusted bytes only: nothing here interprets the events beyond trimming them. The head and the tail ring of the
    stdout events and the first and last stderr lines are kept; everything between is counted in omitted."""

    def __init__(self, now, started):
        self.now, self.started = now, started
        self.lock = threading.Lock()
        self.head, self.head_bytes = [], 0
        self.tail, self.tail_bytes = collections.deque(), 0
        self.errors_head, self.errors_tail = [], collections.deque(maxlen=CAPTURE_STDERR)
        self.omitted, self.sequence, self.closed = 0, 0, False

    def _entry(self, stream, **fields):
        self.sequence += 1
        return (self.sequence, {"t": max(0, int((self.now() - self.started) * 1000)), "s": stream, **fields})

    def stdout(self, line):
        try:
            self._stdout(line)
        except Exception:  # the capture is best effort and must never stop the raw copy of the output
            self.drop()

    def drop(self):
        with self.lock:
            self.omitted += 1

    def _stdout(self, line):
        try:
            event = json.loads(line)
            body = json.dumps(trim(event), ensure_ascii=False, separators=(",", ":")) if isinstance(event, dict) else None
        except (ValueError, RecursionError):
            body = None
        with self.lock:
            if self.closed:
                return
            if body is None or len(body.encode()) > CAPTURE_JSON_BYTES:
                self.omitted += 1
                return
            size = len(body)
            entry = self._entry("o", j=json.loads(body))
            if self.head_bytes + size <= CAPTURE_HEAD_BYTES and len(self.head) < CAPTURE_HEAD_EVENTS and not self.tail:
                self.head.append(entry)
                self.head_bytes += size
                return
            self.tail.append((size, entry))
            self.tail_bytes += size
            while self.tail_bytes > CAPTURE_TAIL_BYTES or len(self.tail) > CAPTURE_TAIL_EVENTS:
                self.tail_bytes -= self.tail.popleft()[0]
                self.omitted += 1

    def stderr(self, line):
        try:
            self._stderr(line)
        except Exception:
            self.drop()

    def _stderr(self, line):
        with self.lock:
            if self.closed:
                return
            entry = self._entry("e", x=line[:1000])
            if len(self.errors_head) < CAPTURE_STDERR:
                self.errors_head.append(entry)
            else:
                if len(self.errors_tail) == self.errors_tail.maxlen:
                    self.omitted += 1
                self.errors_tail.append(entry)

    def snapshot(self, secrets):
        with self.lock:
            self.closed = True
            entries = [*self.head, *(entry for _, entry in self.tail), *self.errors_head, *self.errors_tail]
            omitted = self.omitted
        entries.sort(key=lambda item: item[0])
        return {"version": 1, "entries": redact([entry for _, entry in entries], secrets), "omitted": omitted}


def pump(stream, path, handle):
    """Copy every byte of one pipe to its raw file and hand each line to the capture."""
    with stream, open(path, "wb") as raw:
        while True:
            chunk = stream.readline(CAPTURE_LINE)
            if not chunk:
                return
            raw.write(chunk)
            raw.flush()
            try:
                handle(chunk.decode("utf-8", "replace").rstrip("\r\n"))
            except Exception:  # keep draining so the agent never sees a closed pipe
                pass


def run_agent(argv, env, cwd, prompt_file, stdout_path, stderr_path, timeout, *, now=time.monotonic, capture=None,
              join_seconds=JOIN_SECONDS):
    """(exit code, timed out, duration ms). The whole process group dies at the deadline and after the leader exits.

    Output goes through pipes so each line gets an arrival time; the raw files stay byte-identical. A child that left
    the process group with setsid can hold a pipe open, so reader threads are joined with a bound and the caller joins
    again after its sweep (see finish_readers)."""
    started = now()
    capture = capture or Capture(now, started)
    capture.started = started
    with open(prompt_file, "rb") as stdin:
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 start_new_session=True)
        readers = [threading.Thread(target=pump, args=(child.stdout, stdout_path, capture.stdout), daemon=True),
                   threading.Thread(target=pump, args=(child.stderr, stderr_path, capture.stderr), daemon=True)]
        for reader in readers:
            reader.start()
        timed_out = False
        try:
            code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            code = None
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
    capture.readers, capture.join_seconds = readers, join_seconds
    finish_readers(capture)
    return (None if timed_out else code), timed_out, int((now() - started) * 1000)


def finish_readers(capture):
    deadline = time.monotonic() + capture.join_seconds
    for reader in capture.readers:
        reader.join(max(0.0, deadline - time.monotonic()))


def clean(text):
    return "".join(char for char in text if char in "\t\n" or unicodedata.category(char) != "Cc")


def transcript_tail(paths, secrets):
    pieces = []
    for path in paths:
        try:
            size = path.stat().st_size
            with path.open("rb") as stream:
                stream.seek(max(0, size - 4 * agent_cli.TAIL_BYTES))
                pieces.append((size > 4 * agent_cli.TAIL_BYTES, stream.read().decode(errors="replace")))
        except OSError:
            continue
    text = "\n".join(clean(redact(piece, secrets)) for _, piece in pieces)
    raw = text.encode()
    if len(raw) <= agent_cli.TAIL_BYTES:
        return text
    text = raw[-agent_cli.TAIL_BYTES:].decode(errors="ignore")
    text = text.partition("\n")[2] or text
    return text if redact(text, secrets) == text else "[withheld]"


def read_text(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return None


def codex_isolation(work):
    """Same verification as council_primary._codex_isolation (fresh provider-only home, managed policy, MCP inventory)
    with the agent-mode feature list, which keeps codex's command and edit tools."""
    from council_primary import ParticipantError, _CODEX_MANUAL, _codex_mcp, _codex_profile, _inventory
    env = _codex_profile(work)
    guards = agent_cli.codex_guards()
    try:
        policy = _inventory(["codex", *guards, "app-server", "--strict-config", "--print-startup-config"],
                            work, env, "managed policy")
        if (not isinstance(policy, dict) or not isinstance(policy.get("configRequirements"), dict)
                or policy["configRequirements"].get("requirements", True) is not None):
            raise ParticipantError(_CODEX_MANUAL)
        _codex_mcp(work, env, guards)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ParticipantError(_CODEX_MANUAL) from None
    return guards, env


def default_launch(ctx):
    """Configure the CLI exactly as prompt mode does (native.setup) and return (argv, environment, device secrets)."""
    import native
    cli, conn, home = ctx["cli"], ctx["connection"], ctx["home"]
    if not shutil.which(cli):
        raise JobError(f"The job image has no {cli} executable.")
    account, original, private = native.open_account(cli, conn)
    os.chdir(home)
    # TMPDIR matches the agent environment: codex refuses to create its PATH helper aliases (apply_patch) when
    # CODEX_HOME is under the system temporary directory, and that directory is TMPDIR rather than /tmp.
    os.environ.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), XDG_CACHE_HOME=str(home / ".cache"),
                      TMPDIR=str(home / "tmp"))
    native.setup(cli, conn, ctx.get("model"), home, account)
    if cli == "codex":
        guards, extra = codex_isolation(home)
        os.environ.update(extra)
        argv = agent_cli.codex_argv(ctx["checkout"], ctx["schema"], ctx["last_message"], guards)
    else:
        argv = agent_cli.claude_argv(ctx["budget"])
    return argv, agent_cli.environment(os.environ, home, ctx.get("proxy")), private


def validate(payload):
    cli = payload.get("cli")
    limits = payload.get("limits")
    conn = payload.get("connection")
    if cli not in ("codex", "claude") or not isinstance(conn, dict) or not isinstance(payload.get("task"), dict):
        raise JobError("The agent session request is invalid.")
    limits = limits if isinstance(limits, dict) else {}
    seconds = limits.get("timeoutSeconds", 900)
    budget = limits.get("maxBudgetUsd", 5)
    if (type(seconds) is not int or not TIMEOUT_RANGE[0] <= seconds <= TIMEOUT_RANGE[1]
            or isinstance(budget, bool) or not isinstance(budget, (int, float)) or not BUDGET_RANGE[0] <= budget <= BUDGET_RANGE[1]):
        raise JobError("The agent session limits are outside the supported range.")
    return cli, conn, seconds, float(budget)


def sweep_processes():
    """Kill every process this user can signal. Only valid inside the single-purpose session container, where it
    also removes agent children that left the process group with setsid."""
    try:
        os.kill(-1, signal.SIGKILL)
    except ProcessLookupError:
        # Nothing else is running, which is the normal case.
        pass


def session(payload, *, state=STATE, launch=default_launch, now=time.monotonic, sweep=lambda: None):
    """Run the agent and return the status/output result dictionary (never raises for agent failures)."""
    cli, conn, seconds, budget = validate(payload)
    base = resolve_base(state, payload.get("expectedSnapshot"))
    with tempfile.TemporaryDirectory(prefix="studio-agent-") as directory:
        work = Path(directory)
        home = work / "home"
        for name in ("", "tmp", ".config", ".cache"):
            (home / name).mkdir(mode=0o700)
        scratch = work / "scratch"
        scratch.mkdir()
        checkout = prepare_checkout(state, base, work / "checkout")
        context = work / "context"
        write_context(context, payload.get("context", {}))
        prompt = build_prompt(payload["task"], base, context)
        if not isinstance(prompt, str) or not prompt.strip():
            raise JobError("The agent prompt is empty.")
        prompt_file = scratch / "prompt.txt"
        prompt_file.write_text(prompt)
        schema = scratch / "report-schema.json"
        schema.write_text(json.dumps(agent_cli.REPORT_SCHEMA))
        last_message = scratch / "last-message.txt"
        proxy = payload.get("proxy")
        if proxy:
            wait_for_proxy((proxy["host"], proxy["port"]))
        ctx = {"cli": cli, "connection": conn, "model": payload.get("model"), "home": home, "checkout": checkout,
               "schema": schema, "last_message": last_message, "budget": budget, "scratch": scratch,
               "proxy": f"http://{proxy['host']}:{proxy['port']}" if proxy else None}
        argv, env, private = launch(ctx)
        stdout_path, stderr_path = scratch / "stdout", scratch / "stderr"
        secrets = redaction_values([conn] + [{"secret": value} for value in private])
        capture = Capture(now, now())
        code, timed_out, duration = run_agent(argv, env, checkout, prompt_file, stdout_path, stderr_path, seconds, now=now,
                                              capture=capture)
        sweep()
        finish_readers(capture)
        raw = read_text(stdout_path) or ""
        if timed_out:
            patch, rejected, size = "", None, 0
        else:
            if code and cli_rejected(cli, raw):
                raise MissingConnection(f"{cli} rejected the selected connection.")
            patch, rejected, size = collect_diff(state, checkout, base, scratch)
        if cli == "codex":
            text, usage = agent_cli.decode_codex(raw, read_text(last_message))
        else:
            text, usage = agent_cli.decode_claude(raw)
        result = {"version": 1, "base": base, "patch": patch, "report": agent_cli.report_text(text),
                  "exit": {"code": code, "timedOut": timed_out},
                  "usage": {"durationMs": duration, **usage},
                  "transcriptTail": transcript_tail([stdout_path, stderr_path], secrets),
                  "capture": capture.snapshot(secrets)}
        if rejected:
            result["patchRejected"] = rejected
            result["patchBytes"] = size
        return outcome("succeeded", "The agent session finished.", agentResult=result)


def cli_rejected(cli, raw):
    try:
        import native
        return native.rejected_authentication(cli, raw)
    except ImportError:
        return False


def render(result):
    rendered = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(rendered) > RESULT_LIMIT:
        agent = result["output"]["agentResult"]
        if agent.pop("capture", None) is not None:
            agent["captureOmitted"] = "oversize"
            rendered = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(rendered) > RESULT_LIMIT:
        size = len(agent["patch"].encode()) if agent.get("patch") else 0
        agent.update(patch=None, patchRejected="oversize", patchBytes=size)
        rendered = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    return rendered


def main():
    raw = sys.stdin.buffer.readline(2 * 1024 * 1024 + 1)
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("operation") != "agent_session":
            raise JobError("The agent session request is invalid.")
        result = session(payload, sweep=sweep_processes)
    except MissingConnection as exc:
        result = outcome("waiting_connection", str(exc))
    except JobError as exc:
        result = outcome("failed", str(exc))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        result = outcome("failed", "The agent session could not be completed.")
    sys.stdout.buffer.write(render(result))


if __name__ == "__main__":
    main()
