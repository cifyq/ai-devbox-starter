"""Bounds and data contracts shared by the broker and job entrypoint."""

import base64
import json
import re
import socket
import time
import unicodedata
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID


REQUEST_LIMIT = 2 * 1024 * 1024
RESULT_LIMIT = 2 * 1024 * 1024
ARTIFACT_LIMIT = 384 * 1024
SOURCE_LIMIT = 64 * 1024 * 1024
PLAN_BRIEF_LIMIT = 4000
PLAN_BRIEF_BYTES = 16_000
PLAN_OUTPUT_LIMIT = 32_768
PLAN_SECONDS = 90
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
NATIVE = frozenset(("codex", "claude", "copilot"))
DEVICE_PROVIDERS = frozenset(("codex", "copilot"))
DEVICE_URLS = {"codex": "https://auth.openai.com/codex/device", "copilot": "https://github.com/login/device"}
MCP_PROVIDERS = frozenset(("http", "mcp"))
MCP_DEFAULT_TARGETS = "https://learn.microsoft.com,https://api.githubcopilot.com"
SOURCE_NODES = frozenset(("council", "coder", "reviewer", "test", "deliver"))
PROFILE_NODES = frozenset(("coder", "reviewer", "profile-test", "staff"))
JOB_NODES = SOURCE_NODES | {"agent", "http", "profile-test", "mcp-discover", "staff", "staging-probe"}
TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
CODEX_ONLY_COUNCIL = "codex-only"
VERIFICATION_RECIPES = ("project", "weatherforecast")
SNAPSHOT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")


class JobError(Exception):
    """A safe, actionable job failure."""


class MissingConnection(JobError):
    pass


def outcome(status, summary, artifacts=(), **data):
    return {"status": status, "output": {"summary": summary, "artifacts": list(artifacts), **data}}


def artifact(kind, name, content):
    if len(content.encode()) > ARTIFACT_LIMIT:
        raise JobError(f"Artifact {name} exceeds the output limit.")
    return {"type": kind, "name": name, "content": content}


REPLY_HEAD, REPLY_TAIL = 6144, 2048
REPLY_WITHHELD = "[The reply was withheld because it could contain a credential.]"


def bounded_reply_artifact(name, reply, secrets):
    """A notes artifact of a rejected model reply: redacted, control characters removed, at most 8 KiB."""
    content = "".join(char for char in reply if char in "\t\n\r" or unicodedata.category(char) != "Cc")
    # Redact the stripped text before cutting, so neither joined fragments nor the cut can leave a secret.
    content = redact(content, secrets)
    raw = content.encode()
    if len(raw) > REPLY_HEAD + REPLY_TAIL:
        marker = "\n…[truncated]…\n"
        tail = REPLY_TAIL - len(marker.encode())
        content = raw[:REPLY_HEAD].decode(errors="ignore") + marker + raw[-tail:].decode(errors="ignore")
    if redact(content, secrets) != content:
        content = REPLY_WITHHELD
    return {"type": "notes", "name": name, "content": content}


def object_value(value, label):
    if not isinstance(value, dict):
        raise JobError(f"{label} must be an object.")
    return value


def council_mode(config):
    if "mode" not in config:
        return None
    if config["mode"] != CODEX_ONLY_COUNCIL:
        raise JobError("Unsupported Council mode.")
    return CODEX_ONLY_COUNCIL


def codex_council_wait(summary, alias, artifacts=(), **data):
    return outcome("waiting_connection", summary, artifacts, mode=CODEX_ONLY_COUNCIL,
                   participant="codex", aliases=[alias], **data)


def profile_servers(config):
    if "profile" not in config:
        return []
    profile = object_value(config["profile"], "Agent profile")
    servers = profile.get("mcpServers")
    if not isinstance(servers, list) or len(servers) > 4:
        raise JobError("An agent profile can have up to four MCP servers.")
    for server in servers:
        object_value(server, "MCP server")
    return servers


def string_value(value, label, limit=16_384):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise JobError(f"{label} must be nonempty text of at most {limit} characters.")
    return value


def strip_fence(value, language):
    value = value.strip("\r\n")
    fenced = re.fullmatch(rf"```(?:{language})?\s*\n(.*)\n```", value, re.S)
    return fenced[1] if fenced else value


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def solo_recommendation(reply):
    try:
        value = json.loads(strip_fence(reply, "json"), object_pairs_hook=unique_fields)
        if not isinstance(value, dict) or value.keys() != {"recommendation", "blocking_objections"}:
            raise ValueError
        string_value(value["recommendation"], "Codex recommendation", 4000).encode()
        blockers = value["blocking_objections"]
        if not isinstance(blockers, list) or len(blockers) > 8:
            raise ValueError
        for blocker in blockers:
            string_value(blocker, "Codex objection", 512).encode()
    except (ValueError, RecursionError, JobError):
        raise JobError("Codex did not return a bounded recommendation and blocker list.") from None
    return value


def identifier(value, label):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise JobError(f"Invalid {label}.")
    return value


def repair_context(value, node):
    repair = object_value(value, "Review correction")
    if set(repair) - {"mergeConflict"} != {"round", "reviewerId", "coderId", "expectedSnapshot", "findings"}:
        raise JobError("Invalid review correction context.")
    round_limit = 2 if "mergeConflict" in repair else 10
    if type(repair["round"]) is not int or not 1 <= repair["round"] <= round_limit:
        raise JobError(f"Review correction must be a round from 1 to {round_limit}.")
    reviewer = identifier(repair["reviewerId"], "correction reviewer ID")
    coder = identifier(repair["coderId"], "correction coder ID")
    role = node["type"]
    if (role not in ("coder", "test", "reviewer") or coder == reviewer
            or (role == "coder" and node["id"] != coder)
            or (role == "reviewer" and node["id"] != reviewer)
            or (role == "test" and node["id"] in (coder, reviewer))):
        raise JobError("The node does not match the review correction.")
    revision = repair["expectedSnapshot"]
    if not isinstance(revision, str) or not SNAPSHOT_ID.fullmatch(revision):
        raise JobError("Invalid review correction snapshot.")
    if "mergeConflict" in repair:
        conflict = object_value(repair["mergeConflict"], "Merge conflict")
        if (set(conflict) != {"reviewedSnapshot", "targetSnapshot"}
                or any(not isinstance(sha, str) or not SNAPSHOT_ID.fullmatch(sha) for sha in conflict.values())
                or conflict["reviewedSnapshot"] == conflict["targetSnapshot"]
                or (role == "coder" and revision != conflict["targetSnapshot"])):
            raise JobError("Invalid retained merge conflict snapshots.")
    findings = repair["findings"]
    if not isinstance(findings, list) or not 1 <= len(findings) <= 12:
        raise JobError("A review correction requires up to twelve actionable findings.")
    try:
        size = sum(len(string_value(finding, "Reviewer finding", 2000).encode()) for finding in findings)
    except UnicodeError:
        raise JobError("Review findings must be valid UTF-8 text.") from None
    if size > 16_384:
        raise JobError("Review findings exceed the correction input limit.")
    return repair


def verification_mode(value, node_type):
    if node_type != "coder" or value not in VERIFICATION_RECIPES:
        raise JobError("Invalid coder verification mode.")
    return value


def device_id(value):
    try:
        if isinstance(value, str) and str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise JobError("Invalid device connection identifier.")


def device_grant(item):
    if item.get("authMode") != "device":
        return None
    account = device_id(item.get("id"))
    provider = item.get("provider")
    if (item.get("scope") != "personal" or not isinstance(provider, str) or provider not in DEVICE_PROVIDERS
            or item.get("secret") != account or item.get("endpoint") is not None):
        raise JobError("Invalid personal device connection grant.")
    return account


def relative_parts(value, label):
    value = string_value(value, label, 1024)
    parts = value.split("/")
    if any(part in {"", ".", ".."} or part.lower() == ".git" for part in parts) or "\\" in value:
        raise JobError(f"{label} must be a relative path inside the registered source root.")
    return parts


def origin(value):
    string_value(value, "URL", 4096)
    if "\\" in value or any(ord(char) <= 32 or ord(char) == 127 for char in value):
        raise JobError("Invalid URL.")
    try:
        url = urlsplit(value)
        default_port = 443 if url.scheme == "https" else 80
        host = url.hostname
        port = url.port if url.port is not None else default_port
    except ValueError:
        raise JobError("Invalid URL.") from None
    if (url.scheme not in {"http", "https"} or not host or url.username is not None
            or url.password is not None or url.fragment or not 1 <= port <= 65535):
        raise JobError("Use an HTTP(S) URL with no user information or fragment.")
    display_host = f"[{host}]" if ":" in host else host
    return f"{url.scheme}://{display_host}" + (f":{port}" if port != default_port else "")


def allowed_origins(raw):
    values = [part.strip() for part in raw.split(",") if part.strip()]
    if any(urlsplit(value).path not in {"", "/"} or urlsplit(value).query for value in values):
        raise JobError("Admin URL allowlists accept exact origins only.")
    return frozenset(map(origin, values))


def git_remote(value, allowed):
    target = origin(value)
    url = urlsplit(value)
    escaped = "%" in url.path
    if (url.scheme != "https" or target not in allowed or url.query or not url.path.startswith("/")
            or url.path == "/" or any(part in {".", ".."} for part in url.path.split("/"))
            or (escaped and target != "https://dev.azure.com")):
        raise JobError("Git sources require an HTTPS repository on an administrator-approved origin.")
    if escaped:
        azure_git_parts(value)
    return value


def azure_git_parts(remote):
    parts = urlsplit(remote).path.strip("/").split("/")
    if len(parts) == 4 and parts[2] == "_git":
        decoded = [unquote(part) for part in parts]
        if (all(re.fullmatch(r"[A-Za-z0-9_. -]+", part) and part == part.strip() and part not in {".", ".."}
                for part in decoded)
                and re.fullmatch(r"[A-Za-z0-9_.-]+", decoded[0])
                and all(quote(value, safe="") == encoded for value, encoded in zip(decoded, parts))):
            return [quote(part, safe="") for part in decoded]
    raise JobError("Use a canonical Azure DevOps repository URL containing /_git/.")


def oauth_repository(remote):
    host = origin(remote)
    url = urlsplit(remote)
    if url.query:
        raise JobError("The OAuth grant requires a canonical repository URL.")
    if host == "https://github.com":
        match = re.fullmatch(r"/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100}?)(?:\.git)?/?",
                             url.path, flags=re.IGNORECASE | re.ASCII)
        if match and match.group(2) not in {".", ".."}:
            return "github", match.group(1).lower(), match.group(2).lower()
    if host == "https://dev.azure.com":
        return ("azure-devops", *[unquote(part).lower() for part in azure_git_parts(remote)])
    raise JobError("The OAuth grant requires a canonical GitHub or Azure DevOps repository URL.")


def github_issue_reference(value, source):
    issue = object_value(value, "GitHub issue")
    name, number = issue.get("repository"), issue.get("issueNumber")
    if (set(issue) != {"repository", "issueNumber"} or not isinstance(name, str)
            or not name.isascii() or type(number) is not int or number < 1):
        raise JobError("The GitHub issue reference is invalid.")
    if source["kind"] != "git" or origin(source["location"]) != "https://github.com":
        raise JobError("The GitHub issue requires a github.com repository.")
    _, owner, repo = oauth_repository(source["location"])
    if name.lower() != f"{owner}/{repo}":
        raise JobError("The GitHub issue repository does not match the registered Git source.")
    return owner, repo, number


def connection(items, name, providers, *, optional=False):
    if name is None and optional:
        return None
    if name is not None:
        string_value(name, "Connection name", 160)
    choices = [item for item in items if item.get("provider") in providers and (name is None or name == item.get("name"))]
    if len(choices) != 1:
        label = name or "/".join(sorted(providers))
        raise MissingConnection(f"Select one available {label} connection for this node.")
    if device_grant(choices[0]):
        return choices[0]
    key = choices[0].get("secret")
    if (not isinstance(key, str) or not key.strip() or len(key) > 16_384
            or any(ord(char) < 32 or ord(char) > 126 for char in key)):
        raise MissingConnection("The selected connection has no usable token.")
    return choices[0]


def redaction_values(items):
    values = set()
    for item in items:
        if item.get("authMode") == "device":
            continue
        key = item.get("secret")
        if isinstance(key, str) and key:
            values.add(key)
            values.add(quote(key, safe=""))
            for raw in (key, f"x-access-token:{key}", f":{key}"):
                values.add(base64.b64encode(raw.encode()).decode())
    return sorted(values, key=len, reverse=True)


def redact(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {redact(key, secrets): redact(item, secrets) for key, item in value.items()}
    return value


def json_line(value, *, ensure_ascii=True):
    return json.dumps(value, ensure_ascii=ensure_ascii, separators=(",", ":")).encode() + b"\n"


def wait_for_proxy(address, seconds=10):
    """Block until the egress sidecar accepts connections; JobError when it does not within the time limit."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            socket.create_connection(address, timeout=2).close()
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise JobError("The egress sidecar did not become ready.") from None
            time.sleep(0.2)
