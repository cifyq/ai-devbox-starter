"""One native CLI turn with a fresh home and no inherited provider grants."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata

sys.path[:0] = ["/opt/studio", "/usr/local/share/devbox-agent-toolkit"]

import agent_cli
from account_login import (
    ACCOUNT_MOUNTS, account_secrets, configure_copilot, credential_name, publish_file, read_credential, verified_credential,
)
from common import ARTIFACT_LIMIT, JobError, MissingConnection, device_grant, redact, redaction_values, solo_recommendation
from connectors import query
from council_primary import _COPILOT_ENV, _copilot_text
from council_transport import execute, run_participant


def github_copilot(prompt, home, model, timeout=None):
    github = home / ".github"
    (github / "agents").mkdir(parents=True)
    (github / "agents" / "studio-reader.agent.md").write_text(
        "---\nname: studio-reader\ndescription: Respond to a supplied Studio packet\ntools: []\n---\nUse only the supplied packet.\n")
    (github / "copilot").mkdir()
    (github / "copilot" / "settings.json").write_text(json.dumps({
        "disableAllHooks": True, "ide": {"autoConnect": False}, "sessionManagementTools": {"enabled": False},
    }))
    args = ["copilot", "--trust-folder", "--agent", "studio-reader", "--available-tools=view", "--deny-tool=read",
            "--deny-tool=write", "--deny-tool=shell", "--disable-builtin-mcps", "--no-custom-instructions",
            "--no-ask-user", "--no-auto-update", "--no-bash-env", "--mode", "interactive", "--stream", "off",
            "--sync-session=off", "--output-format", "json"]
    if model:
        args.extend(("--model", model))
    with (home / "stdout").open("wb") as output, (home / "stderr").open("wb") as errors:
        code = execute(args, home, os.environ, prompt.encode(), output, errors, timeout)
    if code:
        raise JobError("Copilot CLI did not complete the requested turn.")
    return _copilot_text((home / "stdout").read_text(), home)


def setup(cli, conn, model, home, account=None):
    token = conn["secret"]
    endpoint = conn.get("endpoint")
    if cli == "codex":
        config = home / ".codex"
        config.mkdir(mode=0o700)
        profile = f"model = {json.dumps(model)}\n" if model else ""
        if account:
            # Codex file storage resolves the symlink chain before creating its
            # replacement file and performs the atomic rename in the grant volume.
            for name in ("auth.json", "auth.json.lock", "auth.lock"):
                (config / name).symlink_to(account / name)
        else:
            os.environ["OPENAI_API_KEY"] = token
        if not account and endpoint:
            profile += ('model_provider = "studio"\n[model_providers.studio]\nname = "Studio provider"\n'
                        f"base_url = {json.dumps(endpoint)}\n"
                        'wire_api = "responses"\nenv_key = "OPENAI_API_KEY"\nsupports_websockets = false\n'
                        'request_max_retries = 0\nstream_max_retries = 0\n')
        (config / "config.toml").write_text(profile)
    elif cli == "claude":
        os.environ["ANTHROPIC_API_KEY"] = token
        if endpoint:
            os.environ["ANTHROPIC_BASE_URL"] = endpoint
        if model:
            os.environ["ANTHROPIC_MODEL"] = model
    elif endpoint:
        os.environ.update(COPILOT_OFFLINE="true", COPILOT_PROVIDER_BASE_URL=endpoint,
                          COPILOT_PROVIDER_API_KEY=token, COPILOT_MODEL=model or "gpt-4.1")
    else:
        copilot = home / ".copilot"
        os.environ.update(_COPILOT_ENV | {"COPILOT_HOME": str(copilot), "COPILOT_CACHE_HOME": str(home / ".copilot-cache")})
        if account:
            configure_copilot(copilot)
            data, _ = verified_credential(cli, account)
            publish_file(copilot, credential_name(cli), data)
        else:
            os.environ["COPILOT_GITHUB_TOKEN"] = token


def persist_copilot_refresh(account, home, original):
    data, current = read_credential(home / ".copilot" / "config.json", "copilot")
    if current["lastLoggedInUser"] != original["lastLoggedInUser"]:
        raise JobError("The personal Copilot account changed during the turn.")
    if current != original:
        publish_file(account, credential_name("copilot"), data)
    return current


def copilot_oauth_rejected(home, original, diagnostics):
    # Native Copilot can report a missing model when authentication failed before
    # model discovery. Confirm only ambiguous errors with the GitHub identity API.
    if not any(re.search(r"auto is unavailable|model [^\r\n]+(?:is not available|is unavailable)|"
                         r"authentication token found but could not be validated", line, re.I)
               for line in diagnostics):
        return False
    try:
        _, current = read_credential(home / ".copilot" / "config.json", "copilot")
        identity = current["lastLoggedInUser"]
        if identity != original["lastLoggedInUser"]:
            return False
        slot = f"{identity['host']}:{identity['login']}"
        tokens = current["authTokens"]
        token = (tokens.get(f"{slot}:github") or tokens[slot])["token"]
        status, _, _ = query("https://api.github.com/user", headers={"Authorization": "Bearer " + token,
                                                                   "Accept": "application/vnd.github+json"}, timeout=5)
        return status == 401
    except (OSError, ValueError, JobError):
        return False


def rejected_authentication(cli, output, *, safe_auth_retry=False):
    events = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    if cli == "claude":
        return any(event.get("type") == "result" and event.get("is_error") is True
                   and event.get("api_error_status") in (401, 403) and event.get("terminal_reason") == "api_error"
                   for event in events)
    if cli == "copilot":
        terminal = next((event for event in reversed(events) if event.get("type") == "result"), None)
        if (terminal is None or type(terminal.get("exitCode")) is not int or terminal["exitCode"] == 0
                or any(event.get("type") == "assistant.message" for event in events)):
            return False
        error = next((event.get("data") for event in reversed(events) if event.get("type") == "session.error"), None)
        return (isinstance(error, dict) and error.get("errorType") == "authentication"
                and error.get("statusCode") in (401, 403))
    if cli != "codex":
        return False
    if any(event.get("type") == "turn.completed" or
           isinstance(event.get("item"), dict) and event["item"].get("type") == "agent_message" for event in events):
        return False
    if safe_auth_retry:
        # Codex can report local model metadata warnings before the turn starts.
        first_event = next((index for index, event in enumerate(events) if event.get("type") == "turn.started"), 0)
        if any(isinstance(event.get("item"), dict) and (index >= first_event or event["item"].get("type") != "error")
               for index, event in enumerate(events)):
            return False
    terminal = next((event for event in reversed(events) if event.get("type") == "turn.failed"), None)
    if terminal is None:
        return False
    error = terminal.get("error", {})
    message = error.get("message", "") if isinstance(error, dict) else ""
    return bool(re.match(r"(?:unexpected status|HTTP) (?:401|403)\b", message, re.I))


def open_account(cli, conn):
    """(mounted account path or None, verified original credential, secrets to withhold) for a connection grant."""
    account_id = device_grant(conn)
    if not account_id:
        return None, None, []
    account = ACCOUNT_MOUNTS / account_id
    if conn["provider"] != cli:
        raise JobError("The personal device connection uses the wrong provider.")
    try:
        _, original = verified_credential(cli, account)
    except (OSError, ValueError, JobError):
        raise MissingConnection(f"Reconnect the personal {cli} device account.") from None
    return account, original, list(account_secrets(cli, original))


def call_usage(cli, stdout, millis):
    """Duration plus the token and cost figures the CLI printed; display-only, so any failure just omits them."""
    usage = {"durationMs": millis}
    try:
        raw = stdout.read_text(errors="replace")
        decoded = agent_cli.decode_codex(raw, None)[1] if cli == "codex" else agent_cli.decode_claude(raw)[1] if cli == "claude" else {}
        usage.update({key: decoded[key] for key in ("inputTokens", "outputTokens", "costUsd") if decoded.get(key) is not None})
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return usage


REASON_LIMIT = 300
_TOKEN_LIKE = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}|\b(?:sk|pk|rk|ghp|gho|ghu|ghs|github_pat|xox[a-z]|AKIA)[A-Za-z0-9_-]{8,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_.-]+|\b[A-Za-z0-9_+/=-]{32,}")


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ERROR_LINE = re.compile(r"(?i)\b(?:error|failed|failure|denied|forbidden|unauthori[sz]ed|limit|quota|exceeded|timed? ?out|timeout"
                         r"|unavailable|refused|reset|overloaded|rate|billing|credit|network|connect\w*|ETIMEDOUT|ECONN\w*)\b")
_TIMEOUT = re.compile(r"timed out(?: after (\d+(?:\.\d+)?)\s*s)?", re.I)


def clean_reason(message):
    message = _ANSI.sub("", message)
    message = "".join("\ufffd" if unicodedata.category(ch) == "Cs" else " " if ch in "\t\n\r" else ch for ch in message
                      if ch in "\t\n\r" or unicodedata.category(ch) not in ("Cc", "Cf"))
    return " ".join(message.split())


def _events(output):
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            yield event


def failure_reason(cli, exc, outputs, diagnostics, secrets):
    """Short, redacted cause taken from the CLI's own output, or None; never raises."""
    try:
        return _failure_reason(cli, exc, outputs, diagnostics, secrets)
    except Exception:
        return None


def _failure_reason(cli, exc, outputs, diagnostics, secrets):
    if cli not in ("codex", "claude"):
        return None
    message = None
    for output in outputs:
        for event in reversed(list(_events(output))):
            error = event.get("error")
            if cli == "codex" and event.get("type") == "turn.failed" and isinstance(error, dict):
                candidate = error.get("message")
            elif cli == "codex" and event.get("type") == "error":
                candidate = event.get("message")
            elif cli == "claude" and event.get("type") == "result" and event.get("is_error") is True:
                candidate = event.get("result") if isinstance(event.get("result"), str) else error
                if isinstance(candidate, dict):
                    candidate = candidate.get("message")
            else:
                continue
            if isinstance(candidate, str) and candidate.strip():
                message = candidate
                break
        if message:
            break
    if message is None:
        timeout = exc.timeout if isinstance(exc, subprocess.TimeoutExpired) else None
        found = _TIMEOUT.search(str(exc)) if timeout is None else None
        if timeout is not None or found:
            seconds = timeout if timeout is not None else found.group(1)
            message = f"timed out after {seconds}s" if seconds is not None else "timed out"
    if message is None:
        lines = [line.strip() for text in diagnostics for line in text.splitlines() if _ERROR_LINE.search(line)]
        message = lines[-1] if lines else None
    if message is None:
        return None
    try:
        nested = json.loads(message)
        inner = nested.get("error", nested) if isinstance(nested, dict) else None
        inner = inner.get("message") if isinstance(inner, dict) else inner
        if isinstance(inner, str) and inner.strip():
            message = inner
    except (ValueError, RecursionError):
        pass
    message = clean_reason(redact(message, secrets))
    message = _TOKEN_LIKE.sub("[redacted]", redact(message, secrets))
    if len(message) > REASON_LIMIT:
        message = message[:REASON_LIMIT - 1].rstrip() + "\u2026"
    return message or None


def native_turn(cli, payload, usage=None):
    conn = payload["connection"]
    model = payload.get("model")
    timeout = payload.get("timeout")
    codex_advisory = cli == "codex" and payload.get("codex_advisory") is True
    if not shutil.which(cli):
        raise JobError(f"The job image has no {cli} executable.")
    account, original, private_secrets = open_account(cli, conn)
    if account:
        scrubbed = redact(payload["prompt"], redaction_values([{"secret": value} for value in private_secrets]))
        if scrubbed != payload["prompt"]:
            raise JobError("The task text contains material from the selected device credential.")
    with tempfile.TemporaryDirectory(prefix="studio-native-") as directory:
        home = Path(directory)
        os.chdir(home)
        os.environ.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), XDG_CACHE_HOME=str(home / ".cache"))
        auth_rejected = False
        failure = None
        try:
            setup(cli, conn, model, home, account)
            if cli == "copilot" and not conn.get("endpoint"):
                reply = github_copilot(payload["prompt"], home, model, timeout)
            else:
                options = {"timeout": timeout} if timeout is not None else {}
                began = time.monotonic()
                reply = run_participant(cli, payload["prompt"], home / "transcript", **options)
                if usage is not None:
                    usage.update(call_usage(cli, home / "transcript" / "stdout", int((time.monotonic() - began) * 1000)))
        except (OSError, ValueError, JobError, subprocess.SubprocessError) as exc:
            transcript = [home / "stdout", home / "stderr", home / "transcript" / "stdout", home / "transcript" / "stderr"]
            logs = [path for path in transcript[::2] if path.is_file()]
            outputs = [path.read_bytes()[-65_536:].decode(errors="replace") for path in logs
                       if not codex_advisory or path.stat().st_size <= 65_536]
            auth_rejected = any(rejected_authentication(cli, output, safe_auth_retry=codex_advisory) for output in outputs)
            if auth_rejected:
                raise MissingConnection(f"{cli} rejected the selected connection.") from None
            if account and cli == "copilot":
                diagnostics = [path.read_bytes()[-65_536:].decode(errors="replace") for path in transcript if path.is_file()]
                if copilot_oauth_rejected(home, original, diagnostics):
                    raise MissingConnection("copilot rejected the selected connection.") from None
            if not any(path.exists() for path in transcript) and "manual" in str(exc).lower():
                raise JobError(f"{cli} could not verify its isolated profile. Check the installed CLI and connection settings.") from None
            stderr_logs = [path.read_bytes()[-65_536:].decode(errors="replace") for path in transcript[1::2]
                           if path.is_file() and (not codex_advisory or path.stat().st_size <= 65_536)]
            failure = (exc, outputs, stderr_logs)
        finally:
            if account:
                try:
                    if cli == "copilot":
                        latest = persist_copilot_refresh(account, home, original)
                    else:
                        _, latest = verified_credential(cli, account)
                    private_secrets.extend(account_secrets(cli, latest))
                except (OSError, ValueError, JobError):
                    if codex_advisory and not auth_rejected:
                        raise JobError("The device account could not be verified after the native turn. Its outcome is uncertain.") from None
                    raise MissingConnection(f"Reconnect the personal {cli} device account.") from None
        if failure is not None:
            # Built after the refresh so rotated device-account secrets are redacted too.
            reason = failure_reason(cli, *failure, redaction_values([conn] + [{"secret": v} for v in private_secrets]))
            if reason:
                raise JobError(f"{cli} did not complete its native turn: {reason}")
            raise JobError(f"{cli} did not complete its native turn. Check the CLI connection and model.")
        if len(reply.encode()) > ARTIFACT_LIMIT:
            raise JobError(f"{cli} returned more text than Studio can retain.")
        secrets = redaction_values([conn] + [{"secret": value} for value in private_secrets])
        if redact(reply, secrets) != reply:
            raise JobError(f"{cli} returned credential material in its response.")
        if codex_advisory:
            advice = solo_recommendation(reply)
            if redact(advice, secrets) != advice:
                raise JobError("Codex returned credential material in its recommendation.")
        return reply


if __name__ == "__main__":
    try:
        usage = {}
        reply = native_turn(sys.argv[1], json.load(sys.stdin), usage)
        print(json.dumps({"reply": reply, "usage": usage}))
    except MissingConnection as error:
        print(json.dumps({"waiting_connection": str(error)}))
    except JobError as error:
        print(json.dumps({"error": str(error)}))
