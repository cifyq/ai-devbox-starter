"""Create or inspect one provider's native device login in a private job."""

from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, "/opt/studio")

from common import DEVICE_URLS, JobError, json_line

ACCOUNT_STORAGE = Path("/run/studio-account")
ACCOUNT_MOUNTS = Path("/run/studio-auth")
LOGIN_SECONDS = 900
LOGIN_OUTPUT_LIMIT = 64 * 1024
CREDENTIAL_LIMIT = 256 * 1024
PERSONAL_CODEX_PLANS = {"free", "go", "plus", "pro", "prolite", "promax"}
CODE_PATTERN = re.compile(r"[A-Z0-9]+(?:-[A-Z0-9]+)+\Z")
COPILOT_PROMPT = re.compile(r"https://github\.com/login/device[^\r\n]*?\bcode ([A-Z0-9]+(?:-[A-Z0-9]+)+)\b")
GITHUB_HOST = "https://github.com"
GITHUB_NAME = re.compile(r"[a-zA-Z0-9-]{1,39}\Z")
COPILOT_PREAMBLE = re.compile(r"\A(?:[ \t]*//[^\r\n]*(?:\r\n|\n|\r))+")


def credential_name(provider):
    return "auth.json" if provider == "codex" else "config.json"


def read_credential(path, provider="codex"):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise JobError("The stored device credentials are invalid.")
        data = stream.read(CREDENTIAL_LIMIT + 1)
    if len(data) > CREDENTIAL_LIMIT:
        raise JobError("The stored device credentials are invalid.")
    source = COPILOT_PREAMBLE.sub("", data.decode()) if provider == "copilot" else data
    info = json.loads(source)
    if not isinstance(info, dict) or not info:
        raise JobError("The stored device credentials are invalid.")
    if provider == "copilot":
        info = copilot_credential(info)
        data = json_line(info)
    return data, info


def copilot_credential(info):
    identity = info.get("lastLoggedInUser")
    if not isinstance(identity, dict):
        raise JobError("The stored Copilot credentials have no selected account.")
    login, host = identity.get("login"), identity.get("host")
    if host != GITHUB_HOST or not isinstance(login, str) or not GITHUB_NAME.fullmatch(login):
        raise JobError("The stored Copilot credentials use an unsupported account.")
    members, tokens = info.get("loggedInUsers"), info.get("authTokens")
    if not isinstance(tokens, dict) or not isinstance(members, list) or not any(
        isinstance(member, dict) and member.get("login") == login and member.get("host") == host for member in members
    ):
        raise JobError("The stored Copilot credentials have no matching OAuth account.")
    selected = {}
    for slot in (f"{host}:{login}:github", f"{host}:{login}"):
        if slot not in tokens:
            continue
        record = tokens[slot]
        token = record.get("token") if isinstance(record, dict) else None
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{16,4096}", token):
            raise JobError("The selected Copilot account has no valid OAuth token.")
        selected[slot] = record
    if not selected:
        raise JobError("The selected Copilot account has no saved OAuth token.")
    return {"lastLoggedInUser": {"host": host, "login": login},
            "loggedInUsers": [{"host": host, "login": login, "kind": "githubDotCom"}],
            "authTokens": selected}


def account_secrets(provider, credential):
    if provider == "copilot":
        records = credential["authTokens"].values()
        return [item[key] for item in records for key in ("token", "refreshToken", "refresh_token")
                if isinstance(item.get(key), str) and item[key]]
    tokens = credential.get("tokens")
    tokens = tokens if isinstance(tokens, dict) else {}
    actual = [tokens.get(key) for key in ("id_token", "access_token", "refresh_token")]
    actual.append(credential.get("OPENAI_API_KEY"))
    return [token for token in actual if isinstance(token, str) and token]


def configure_copilot(path):
    path.mkdir(mode=0o700)
    # Docker has no interactive desktop keychain. The private volume and turn
    # directories are the only locations where this mode is enabled.
    publish_file(path, "settings.json", b'{"storeTokenPlaintext":true}')


def publish_file(directory, name, data):
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        file = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            file.replace(directory / name)
        finally:
            file.unlink(missing_ok=True)


ACCOUNT_ENTRIES = {"codex": {"auth.json", "auth.json.lock", "auth.lock"}, "copilot": {"config.json"}}
ACCOUNT_COMMON = {".studio-volume", ".studio-linked"}


def inspect_account(provider, directory):
    """Refuse any symlink or other non-regular entry. An agent session holds this volume writable, so a link, directory
    or FIFO it left behind must never be followed or linked into a later job. Extra regular files (the leftover of an
    interrupted atomic write) are harmless, and the fixed names are opened without following links."""
    fixed = ACCOUNT_COMMON | ACCOUNT_ENTRIES[provider]
    with os.scandir(directory) as entries:
        for entry in entries:
            if not stat.S_ISREG(entry.stat(follow_symlinks=False).st_mode):
                raise JobError("The device connection storage contains unexpected entries.")
            if entry.name in fixed:
                descriptor = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                        raise JobError("The device connection storage contains unexpected entries.")
                finally:
                    os.close(descriptor)


def account_identity(provider, credential):
    """A digest of who the credential belongs to, stable across token refreshes."""
    if provider == "copilot":
        identity = credential.get("lastLoggedInUser")
        parts = [identity.get("host"), identity.get("login")] if isinstance(identity, dict) else None
    else:
        tokens = credential.get("tokens")
        parts = [tokens.get("account_id")] if isinstance(tokens, dict) else None
    if not parts or not all(isinstance(part, str) and part for part in parts):
        raise JobError("The stored device credentials have no account identity.")
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def verified_credential(provider, directory=ACCOUNT_STORAGE):
    inspect_account(provider, directory)
    with (directory / ".studio-linked").open("rb") as stream:
        if stream.read(32) != provider.encode():
            raise JobError("This device connection has not been linked.")
    return read_credential(directory / credential_name(provider), provider)


def device_prompt(provider, url, code):
    if url != DEVICE_URLS[provider] or not isinstance(code, str) or len(code) > 32 or not CODE_PATTERN.fullmatch(code):
        raise JobError("The installed CLI returned an invalid device prompt.")
    return {"status": "pending", "verificationUrl": url, "userCode": code}


def report(value):
    sys.stdout.buffer.write(json_line(value))
    sys.stdout.buffer.flush()


def records(child, deadline):
    """Yield bounded LF records until the process closes its output."""
    received = 0
    buffered = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError
            chunk = os.read(child.stdout.fileno(), 8192)
            received += len(chunk)
            if received > LOGIN_OUTPUT_LIMIT:
                raise JobError("The login process exceeded its output limit.")
            if not chunk:
                if buffered:
                    yield bytes(buffered)
                break
            buffered.extend(chunk)
            while (index := buffered.find(b"\n")) >= 0:
                yield bytes(buffered[:index])
                del buffered[:index + 1]


@contextmanager
def login_process(command, home, env, *, interactive=False):
    with subprocess.Popen(command, cwd=home, env=env, stdin=subprocess.PIPE if interactive else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()


def codex_login(home, env, deadline):
    config = home / ".codex"
    config.mkdir(mode=0o700)
    (config / "config.toml").write_text('cli_auth_credentials_store = "file"\n', encoding="utf-8")
    env["CODEX_HOME"] = str(config)
    with login_process(["codex", "app-server", "--listen", "stdio://"], home, env, interactive=True) as cli:
        def send(method, request_id=None, params=None):
            packet = {"method": method}
            if request_id is not None:
                packet["id"] = request_id
            if params is not None:
                packet["params"] = params
            cli.stdin.write(json_line(packet))
            cli.stdin.flush()

        send("initialize", 1, {"clientInfo": {"name": "devbox_studio", "title": "Devbox Studio", "version": "1"}})
        login_id = None
        for raw in records(cli, deadline):
            message = json.loads(raw)
            if message.get("id") in (1, 2, 3) and "error" in message:
                raise JobError("Codex did not complete the browser login.")
            if message.get("id") == 1:
                send("initialized")
                send("account/login/start", 2, {"type": "chatgptDeviceCode"})
            elif message.get("id") == 2:
                result = message["result"]
                login_id = result.get("loginId")
                if result.get("type") != "chatgptDeviceCode" or not isinstance(login_id, str) or not login_id:
                    raise JobError("Codex did not start a ChatGPT device login.")
                report(device_prompt("codex", result.get("verificationUrl"), result.get("userCode")))
            elif message.get("method") == "account/login/completed" and login_id is not None:
                result = message["params"]
                if result.get("loginId") != login_id:
                    continue
                if result.get("success") is not True:
                    raise JobError("The ChatGPT device login did not complete.")
                send("account/read", 3, {"refreshToken": False})
            elif message.get("id") == 3:
                account = message["result"].get("account")
                if (not isinstance(account, dict) or account.get("type") != "chatgpt"
                        or account.get("planType") not in PERSONAL_CODEX_PLANS):
                    raise JobError("This ChatGPT account cannot use a personal Studio device connection.")
                return config / "auth.json"
        raise JobError("Codex ended the browser login without linking an account.")


def copilot_login(home, env, deadline):
    config = home / ".copilot"
    configure_copilot(config)
    env.update(COPILOT_HOME=str(config), COPILOT_CACHE_HOME=str(home / ".copilot-cache"),
               COPILOT_AUTO_UPDATE="false", GITHUB_COPILOT_TELEMETRY_DISABLED="1", COPILOT_TELEMETRY_ENABLED="false")
    with login_process(["copilot", "login", "--device-code", "--host", "https://github.com"], home, env) as cli:
        displayed = False
        for raw in records(cli, deadline):
            if not displayed:
                found = COPILOT_PROMPT.search(raw.decode(errors="replace"))
                if found:
                    report(device_prompt("copilot", DEVICE_URLS["copilot"], found.group(1)))
                    displayed = True
        if cli.wait(timeout=max(0.1, deadline - time.monotonic())) or not displayed:
            raise JobError("GitHub Copilot did not complete the browser login.")
    return config / "config.json"


def login(provider):
    deadline = time.monotonic() + LOGIN_SECONDS
    with tempfile.TemporaryDirectory(prefix="studio-login-") as directory:
        home = Path(directory)
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": directory, "BROWSER": "/bin/true",
            "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_STATE_HOME": str(home / ".local" / "state"), "LANG": "C.UTF-8", "NO_COLOR": "1", "TERM": "dumb",
        }
        login_cli = codex_login if provider == "codex" else copilot_login
        data, _ = read_credential(login_cli(home, env, deadline), provider)
        publish_file(ACCOUNT_STORAGE, credential_name(provider), data)
        publish_file(ACCOUNT_STORAGE, ".studio-linked", provider.encode())
    report({"status": "connected"})


def main():
    try:
        operation, provider = sys.argv[1:]
        os.umask(0o077)
        if provider not in DEVICE_URLS:
            raise JobError("Unsupported device provider.")
        if operation == "verify":
            _, credential = verified_credential(provider)
            report({"status": "connected", "identity": account_identity(provider, credential)})
        elif operation == "login":
            login(provider)
        else:
            raise JobError("Unsupported device operation.")
    except (TimeoutError, subprocess.TimeoutExpired):
        report({"status": "expired"})
    except OSError as exc:
        # A link or a vanished file is evidence of tampering; any other storage error says nothing about the account.
        report({"status": "failed" if exc.errno in (errno.ELOOP, errno.ENOENT) else "error"})
    except (JobError, ValueError, TypeError, KeyError, AttributeError):
        report({"status": "failed"})


if __name__ == "__main__":
    main()
