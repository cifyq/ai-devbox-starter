"""Private Studio API that starts fixed, isolated Docker jobs."""

import argparse
from collections import namedtuple
from contextlib import ExitStack, contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import packages
import services
from accounts import Accounts
from common import (
    CODEX_ONLY_COUNCIL, JOB_NODES, MCP_DEFAULT_TARGETS, MCP_PROVIDERS, NATIVE, PROFILE_NODES, REQUEST_LIMIT, RESULT_LIMIT,
    SNAPSHOT_ID,
    PLAN_BRIEF_BYTES, PLAN_BRIEF_LIMIT, PLAN_SECONDS, SOURCE_LIMIT, SOURCE_NODES, JobError, MissingConnection,
    allowed_origins, artifact, codex_council_wait, connection, council_mode, device_grant, device_id, git_remote,
    github_issue_reference, identifier, json_line, oauth_repository, object_value, origin, outcome, profile_servers, redact,
    redaction_values, relative_parts, repair_context, string_value, verification_mode,
)

from contracts import (tracker_task_key, validate_clarification, validate_project_context,
                       validate_repair_clarification, validate_review_override)


DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
SOURCE_FILE = os.O_NONBLOCK | os.O_NOFOLLOW | os.O_RDONLY
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class JobCancelled(Exception):
    pass


class ServiceFailure(Exception):
    """A service step that could not start. error_code is the step's errorCode; evidence is the output.services value."""

    def __init__(self, error_code, summary, evidence, log_text=""):
        super().__init__(summary)
        self.error_code, self.summary, self.evidence, self.log_text = error_code, summary, evidence, log_text


ServiceSet = namedtuple("ServiceSet", "network env evidence")
SERVICE_IMAGE = '{"id":{{json .Id}},"volumes":{{json .Config.Volumes}},"digests":{{json .RepoDigests}}}'
SERVICE_LOG_LINES = "200"
SERVICE_LOG_BYTES = 64 * 1024
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
MISSING_TAG = re.compile(r"manifest unknown|manifest for \S+ not found", re.I)


def missing_tag(text, reference):
    """The daemon says the requested tag does not exist (classic or containerd wording), not that a mirror or host failed."""
    ref = re.escape(reference)
    return bool(MISSING_TAG.search(text) or re.search(rf'failed to resolve reference "{ref}": {ref}: not found', text))


class PlanRequestError(JobError):
    pass


class PlanTimeout(JobError):
    pass


def check_active(cancelled):
    if cancelled():
        raise JobCancelled


@contextmanager
def acquired(lock, cancelled):
    while not lock.acquire(timeout=0.2):
        check_active(cancelled)
    try:
        check_active(cancelled)
        yield
    finally:
        lock.release()


def archive_tree(directory, tar, path="", remaining=None, depth=0, cancelled=lambda: False):
    if depth > 64:
        raise JobError("The imported project exceeds the directory-depth limit.")
    if remaining is None:
        remaining = [SOURCE_LIMIT, 20_000]
    for name in sorted(os.listdir(directory)):
        check_active(cancelled)
        if name.lower() == ".git":
            continue
        remaining[1] -= 1
        if remaining[1] < 0:
            raise JobError("The imported project exceeds the file-count limit.")
        full_name = f"{path}/{name}" if path else name
        if "\\" in name or any(ord(char) < 32 for char in name):
            raise JobError("The imported project has an unsupported file name.")
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, DIRECTORY, dir_fd=directory)
            try:
                archive_tree(child, tar, full_name, remaining, depth + 1, cancelled)
            finally:
                os.close(child)
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            with os.fdopen(os.open(name, SOURCE_FILE, dir_fd=directory), "rb") as stream:
                actual = os.fstat(stream.fileno())
                if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                        or (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)):
                    raise JobError("An imported file changed during capture. Retry the import.")
                remaining[0] -= actual.st_size
                if remaining[0] < 0:
                    raise JobError("The imported project exceeds the 64 MiB source limit.")
                member = tarfile.TarInfo(full_name)
                member.size = actual.st_size
                member.mode = 0o755 if actual.st_mode & 0o111 else 0o644
                tar.addfile(member, stream)
        else:
            raise JobError("Imports must contain only regular files and directories.")


def export_local(root, location, destination, cancelled=lambda: False):
    parts = relative_parts(location, "Local project path")
    try:
        directory = os.open(root, DIRECTORY)
        try:
            for part in parts:
                child = os.open(part, DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
            with tarfile.open(fileobj=destination, mode="w|") as tar:
                archive_tree(directory, tar, cancelled=cancelled)
        finally:
            os.close(directory)
    except OSError:
        raise JobError("The registered local project cannot be read from the imports directory.") from None


def docker(*args, check=True, timeout=30):
    return subprocess.run([*DOCKER, *args], stdin=subprocess.DEVNULL, capture_output=True, check=check, timeout=timeout)


# Step types that receive the frozen project context. Other optional step fields (for example a future
# clarification) can be added to forwarded_context in the same way.
PROJECT_CONTEXT_STEPS = frozenset({"council", "coder", "reviewer", "staff", "agent"})


def forwarded_context(request, node_type):
    """Validated optional step fields that the broker forwards into the job payload."""
    forwarded = {}
    if node_type in PROJECT_CONTEXT_STEPS and request.get("projectContext") is not None:
        forwarded["projectContext"] = validate_project_context(request["projectContext"])
    if node_type == "coder" and request.get("clarification") is not None:
        forwarded["clarification"] = validate_clarification(request["clarification"])
    if node_type == "coder" and request.get("repairClarification") is not None:
        forwarded["repairClarification"] = validate_repair_clarification(request["repairClarification"])
    if node_type == "deliver" and request.get("reviewOverride") is not None:
        forwarded["reviewOverride"] = validate_review_override(request["reviewOverride"])
    return forwarded


def select_grants(node_type, config, items):
    selected = []
    if node_type == "council":
        participants = ("codex",) if council_mode(config) == CODEX_ONLY_COUNCIL else ("codex", "claude")
        bindings = object_value(config.get("connections", {}), "Council connections")
        selected = [connection(items, bindings.get(cli), {cli}) for cli in participants]
    elif node_type in PROFILE_NODES:
        agent = config.get("agent")
        if not isinstance(agent, str) or agent not in NATIVE:
            raise JobError("Select Codex, Claude Code or Copilot CLI for this role.")
        selected = [connection(items, config.get("connection"), {agent})]
        for server in profile_servers(config):
            grant = connection(items, server.get("connection"), MCP_PROVIDERS, optional=True)
            if grant is not None and grant not in selected:
                selected.append(grant)
    elif node_type == "agent":
        selected = [connection(items, config.get("connection"), {"openai", "anthropic"})]
    elif node_type == "http":
        selected = [connection(items, config.get("connection"), {"http"}, optional=True)]
    elif node_type == "mcp-discover":
        selected = [connection(items, config.get("connection"), MCP_PROVIDERS, optional=True)]
    elif node_type == "deliver" and config.get("mode", "diff") in ("approved-pr", "draft-pr", "merge-pr"):
        selected = [connection(items, config.get("connection"), {"github", "azure-devops"})]
    return [item for item in selected if item is not None]


def repository_oauth_grant(raw, source, purpose, required=False):
    envelope = object_value(raw, "Repository OAuth grant")
    if set(envelope) != {"location", "connection"} or source is None or source["kind"] != "git":
        raise JobError("The repository OAuth grant requires a registered Git source.")
    identity = oauth_repository(source["location"])
    if oauth_repository(envelope["location"]) != identity:
        raise JobError("The repository OAuth grant does not match the registered repository.")
    if envelope["connection"] is None and not required:
        return None
    grant = object_value(envelope["connection"], "Repository OAuth credential")
    if (grant.get("provider") != identity[0] or grant.get("authMode") != "oauth" or grant.get("endpoint") is not None
            or grant.get("scope") not in ("project", "personal") or grant.get("name") != "repository-" + purpose):
        raise JobError("The OAuth credential does not authorize this repository operation.")
    device_id(grant.get("id"))
    secret = string_value(grant.get("secret"), "Repository access token")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in secret):
        raise JobError("The repository access token is invalid.")
    return dict(grant, repositoryLocation=envelope["location"], repositoryPurpose=purpose)


AGENT_LABEL = "devbox.studio.agent=true"
AGENT_PROXY = {"host": "egress", "port": 3128}
AGENT_HOSTS = {"codex": ("api.openai.com", "chatgpt.com", "auth.openai.com"), "claude": ("api.anthropic.com",)}
AGENT_CLIS = frozenset(AGENT_HOSTS)
AGENT_GRACE_SECONDS = 180
AGENT_CONTEXT_KEYS = ("agentContext",)
HARDENING = ("--security-opt", "no-new-privileges", "--cap-drop", "ALL", "--user", "10001:10001", "--read-only")


def agent_limits(config):
    limits = config.get("agentLimits", {})
    if not isinstance(limits, dict) or limits.keys() - {"timeoutSeconds", "maxBudgetUsd"}:
        raise JobError("The agent limits are invalid.")
    seconds = limits.get("timeoutSeconds", 900)
    budget = limits.get("maxBudgetUsd", 5)
    if (type(seconds) is not int or not 120 <= seconds <= 1500 or isinstance(budget, bool)
            or not isinstance(budget, (int, float)) or not 0.5 <= budget <= 50):
        raise JobError("The agent limits are outside the supported range.")
    return {"timeoutSeconds": seconds, "maxBudgetUsd": budget}


def agent_hosts(cli, conn, http_origins):
    """Egress allowlist entries for the session: the configured endpoint alone, or the provider's fixed hosts."""
    endpoint = conn.get("endpoint")
    if endpoint is None:
        return list(AGENT_HOSTS[cli])
    if origin(endpoint) not in http_origins or urlsplit(endpoint).query:
        raise JobError("The connection endpoint is outside the administrator HTTP allowlist.")
    parts = urlsplit(endpoint)
    host = parts.hostname.lower()
    host = f"[{host}]" if ":" in host else host
    if parts.scheme != "https":
        raise JobError("An agent connection endpoint must use HTTPS.")
    return [f"{host}:{parts.port}!private" if parts.port not in (None, 443) else f"{host}!private"]


# Moby releases that fix CVE-2024-29018 (internal networks forwarding external DNS lookups).
DOCKER_FIXES = {25: (0, 4), 23: (0, 11)}  # per fixed series; 26.0.0 and newer are all fixed
IMPORTER_CHECK = ("import sys; sys.path.insert(0, '/opt/studio'); import roles; "
                  "sys.exit(0 if callable(getattr(roles, 'import_agent_result', None)) else 3)")


def docker_version_allows_internal_networks(version):
    found = re.match(r"(\d+)\.(\d+)\.(\d+)(-[^+]*)?", version.strip())
    if not found:
        return False
    major, minor, patch = (int(part) for part in found.groups()[:3])
    final = found.group(4) is None
    if major >= 26:
        return final or (major, minor, patch) > (26, 0, 0)
    fixed = DOCKER_FIXES.get(major)
    return fixed is not None and ((minor, patch) > fixed or (minor, patch) == fixed and final)


def agent_context(value):
    if value is None:
        return {}
    files = object_value(value, "Agent context")
    if len(files) > 16 or sum(len(str(item).encode()) for item in files.values()) > 256 * 1024:
        raise JobError("The agent context is too large.")
    return files


def job_arguments(name, namespace, network, *, volume=None, writable=False, account_mount=None, agent=False,
                  package_volume=None, package_writable=False):
    args = ["create", "--rm", "--interactive", "--init", "--name", name, "--network", network, *HARDENING,
            "--pids-limit", "512" if agent else "256", "--cpus", "2", "--memory", "4g" if agent else "3g",
            "--memory-swap", "4g" if agent else "3g", "--log-driver", "none",
            "--tmpfs", f"/tmp:rw,nosuid,nodev,exec,size={'4g' if agent else '2g'},mode=1777",
            "--label", "devbox.studio.job=true", "--label", f"devbox.studio.deployment={namespace}"]
    if agent:
        args.extend(("--label", AGENT_LABEL, "--entrypoint", "/usr/bin/python3"))
    if volume:
        args.extend(("--mount", f"type=volume,source={volume},target=/state" + ("" if writable else ",readonly")))
    if account_mount:
        args.extend(("--mount", account_mount))
    if package_volume:
        args.extend(("--mount", f"type=volume,source={package_volume},target=/packages" + ("" if package_writable else ",readonly")))
    return args


def egress_arguments(name, namespace, hosts):
    args = ["create", "--init", "--name", name, "--network", "bridge", *HARDENING, "--pids-limit", "128", "--cpus", "0.5",
            "--memory", "256m", "--memory-swap", "256m", "--log-driver", "none",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=16m,mode=1777", "--label", AGENT_LABEL,
            "--label", f"devbox.studio.deployment={namespace}", "--entrypoint", "/usr/bin/python3"]
    return args, ["-IB", "/opt/studio/egress.py", "--port", str(AGENT_PROXY["port"]),
                  *(item for host in hosts for item in ("--allow", host))]


class Broker:
    def __init__(self):
        token_file = os.environ.get("STUDIO_RUNNER_TOKEN_FILE")
        self.token = Path(token_file).read_text().strip() if token_file else os.environ["STUDIO_RUNNER_TOKEN"]
        if len(self.token) < 32:
            raise ValueError("Studio runner token must contain at least 32 characters.")
        self.image = docker("image", "inspect", "--format", "{{.Id}}", os.environ["STUDIO_JOB_IMAGE"]).stdout.decode().strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image):
            raise RuntimeError("The Studio job image must be available in the local Docker daemon.")
        self.imports = os.environ.get("STUDIO_LOCAL_SOURCE_ROOT", "/imports")
        self.git_origins = allowed_origins(os.environ.get("STUDIO_GIT_TARGETS", "https://github.com,https://dev.azure.com"))
        self.http_origins = allowed_origins(os.environ.get("STUDIO_HTTP_TARGETS", ""))
        self.registries = packages.parse_registries(os.environ.get("STUDIO_PACKAGE_REGISTRIES", packages.DEFAULT_REGISTRIES))
        self.service_kinds = services.parse_kinds(os.environ.get("STUDIO_SERVICES", services.DEFAULT_KINDS))
        self.clock, self.sleep = time.monotonic, time.sleep
        self.pull_locks, self.service_users = {}, {}
        self.mcp_origins = self.http_origins | allowed_origins(os.environ.get("STUDIO_MCP_TARGETS", MCP_DEFAULT_TARGETS))
        self.timeout = int(os.environ.get("STUDIO_JOB_TIMEOUT_SECONDS", "1200"))
        if not 10 <= self.timeout <= 3600:
            raise ValueError("Studio job timeout must be between 10 and 3600 seconds.")
        self.locks = [threading.Lock() for _ in range(64)]
        self.slots = threading.BoundedSemaphore(4)
        default_namespace = hashlib.sha256(self.token.encode()).hexdigest()[:32]
        self.namespace = identifier(os.environ.get("STUDIO_JOB_NAMESPACE", default_namespace), "job namespace")
        self.stopping = threading.Event()
        self.agent_check = threading.Lock()
        self.agent_ready = False
        self.networks_ready = False
        self.accounts = Accounts(docker, DOCKER, self.image, self.namespace)
        self.reconcile()
        self.accounts.reconcile()

    def reconcile(self):
        matches = docker("container", "ls", "--all", "--quiet", "--filter", "label=devbox.studio.job=true",
                         "--filter", f"label=devbox.studio.deployment={self.namespace}").stdout.decode().split()
        for container in matches:
            if re.fullmatch(r"[0-9a-f]{12,64}", container):
                docker("container", "rm", "--force", container, check=False)
        self.prune_agents()

    def prune_agents(self):
        """Remove agent sidecars, containers and networks a crashed broker left behind."""
        scope = ["--filter", f"label={AGENT_LABEL}", "--filter", f"label=devbox.studio.deployment={self.namespace}"]
        for container in docker("container", "ls", "--all", "--quiet", *scope).stdout.decode().split():
            if re.fullmatch(r"[0-9a-f]{12,64}", container):
                docker("container", "rm", "--force", container, check=False)
        for network in docker("network", "ls", "--quiet", *scope).stdout.decode().split():
            if re.fullmatch(r"[0-9a-f]{12,64}", network):
                docker("network", "rm", network, check=False)

    def storage_key(self, project, run):
        return hashlib.sha256(f"{self.namespace}\0{project}\0{run}".encode()).hexdigest()

    def volume_name(self, project, run):
        return f"studio-run-{self.storage_key(project, run)[:48]}"

    def package_volume_name(self, project, run):
        return f"studio-packages-{self.storage_key(project, run)[:48]}"

    def volume_lock(self, project, run):
        digest = self.storage_key(project, run)
        return self.locks[int(digest[:2], 16) % len(self.locks)]

    @staticmethod
    def staging_storage_run(run, cycle):
        return f"{run}\0staging\0{cycle}"

    def run_volume_exists(self, volume):
        return self.volume_exists(volume, "devbox.studio.run", "run")

    def package_volume_exists(self, volume):
        return self.volume_exists(volume, "devbox.studio.packages", "package")

    def volume_exists(self, volume, label, kind):
        existing = docker("volume", "inspect", "--format", "{{json .Labels}}", volume, check=False, timeout=10)
        if existing.returncode:
            if existing.stderr.strip().endswith(f"get {volume}: no such volume".encode()):
                return False
            existing.check_returncode()
        labels = json.loads(existing.stdout)
        if (not isinstance(labels, dict) or labels.get(label) != "true" or
                labels.get("devbox.studio.deployment") != self.namespace):
            raise JobError(f"The {kind} volume does not belong to this deployment.")
        return True

    def release_run_volumes(self, request, disconnected=lambda: False):
        request = object_value(request, "Run volume release")
        if (set(request) != {"projectId", "runId"} or
                not all(isinstance(value, str) and UUID_TEXT.fullmatch(value) for value in request.values())):
            raise JobError("Specify the project and run UUIDs for volume release.")
        project, run = request["projectId"], request["runId"]
        cancelled = lambda: self.stopping.is_set() or disconnected()
        for storage_run in (run, self.staging_storage_run(run, 1), self.staging_storage_run(run, 2)):
            with acquired(self.volume_lock(project, storage_run), cancelled):
                self.remove_service_leftovers(self.storage_key(project, storage_run)[:48])
                for volume, exists in ((self.volume_name(project, storage_run), self.run_volume_exists),
                                       (self.package_volume_name(project, storage_run), self.package_volume_exists)):
                    if not exists(volume):
                        continue
                    check_active(cancelled)
                    # Docker refuses to remove a volume referenced by a container, including one from another broker process.
                    docker("volume", "rm", volume, timeout=10)

    def remove_service_leftovers(self, run_key):
        """Service containers and networks of one storage run in this deployment (normally none are left)."""
        scope = ["--filter", f"label={services.LABEL_RUN}={run_key}", "--filter", f"label=devbox.studio.deployment={self.namespace}"]
        for container in docker("container", "ls", "--all", "--quiet", *scope).stdout.decode().split():
            if re.fullmatch(r"[0-9a-f]{12,64}", container):
                docker("container", "rm", "--force", "--volumes", container, check=False)
        for network in docker("network", "ls", "--quiet", *scope).stdout.decode().split():
            if re.fullmatch(r"[0-9a-f]{12,64}", network):
                docker("network", "rm", network, check=False)

    def authorize(self, header):
        return hmac.compare_digest(header.encode(), b"Bearer " + self.token.encode())

    def plan(self, request, disconnected=lambda: False):
        deadline = time.monotonic() + min(self.timeout, PLAN_SECONDS)

        def cancelled():
            if time.monotonic() >= deadline:
                raise PlanTimeout("The workflow planning request timed out.")
            return self.stopping.is_set() or disconnected()

        try:
            request = object_value(request, "Planning request")
            project = device_id(request.get("projectId"))
            brief = string_value(request.get("brief"), "Planning brief", PLAN_BRIEF_LIMIT).strip()
            if len(brief.encode()) > PLAN_BRIEF_BYTES:
                raise JobError("The planning brief exceeds the UTF-8 size limit.")
            context = request.get("context")
            if context is not None:
                context = object_value(context, "Planning catalog")
                if len(json_line(context)) > 96 * 1024:
                    raise JobError("The planning catalog is too large.")
            model = request.get("model")
            if model is not None:
                model = string_value(model, "CLI model", 160).strip()
            grant = object_value(request.get("connection"), "Planning connection")
            provider = grant.get("provider")
            if not isinstance(provider, str) or provider not in NATIVE:
                raise JobError("Choose a Codex, Claude Code or Copilot connection.")
            if grant.get("scope") not in ("personal", "project") or grant.get("authMode") not in ("key", "device"):
                raise JobError("Select an available planning connection.")
            device_id(grant.get("id"))
            selected = connection([grant], string_value(grant.get("name"), "Connection name", 160), {provider})
            limited = {field: selected.get(field) for field in ("id", "name", "provider", "scope", "secret", "authMode", "endpoint")}
            device = device_grant(limited)
        except UnicodeError:
            raise PlanRequestError("The planning brief must be valid UTF-8.") from None
        except MissingConnection:
            raise
        except JobError as exc:
            raise PlanRequestError(str(exc)) from None

        payload = {"operation": "plan", "brief": brief, "model": model,
                   "connections": [limited], "httpOrigins": sorted(self.http_origins)}
        if context is not None:
            payload["context"] = context
        with acquired(self.slots, cancelled), ExitStack() as account_lease:
            mount = None
            if device:
                key = self.accounts.key(project, device, provider)
                account_lease.enter_context(acquired(self.accounts.usage_lock(key), cancelled))
                mount = self.accounts.job_mount(project, limited)
            result = self.job(payload, account_mount=mount, cancelled=cancelled, deadline=deadline)
            check_active(cancelled)
        if result["status"] == "waiting_connection":
            raise MissingConnection("The selected model connection was rejected. Reconnect it or choose a different connection.")
        if result["status"] != "succeeded":
            raise JobError(result["output"]["summary"])
        plan = result["output"].get("plan")
        if not isinstance(plan, dict):
            raise JobError("The isolated planner did not return a draft workflow.")
        return plan

    def execute(self, request, disconnected=lambda: False):
        cancelled = lambda: self.stopping.is_set() or disconnected()
        check_active(cancelled)
        project = identifier(request.get("projectId"), "project ID")
        run = identifier(request.get("runId"), "run ID")
        node = object_value(request.get("node"), "Node")
        identifier(node.get("id"), "node ID")
        node_type = node.get("type")
        if not isinstance(node_type, str) or node_type not in JOB_NODES:
            raise JobError("Unsupported isolated node type.")
        config = object_value(node.get("config", {}), "Node configuration")
        repair = repair_context(request["repair"], node) if "repair" in request else None
        items = request.get("connections", [])
        if not isinstance(items, list) or len(items) > 10:
            raise JobError("Invalid connection grants.")
        for item in items:
            object_value(item, "Connection grant")
            if item.get("authMode") == "oauth":
                raise JobError("Repository OAuth credentials must use dedicated Git operation grants.")
        merge_delivery = node_type == "deliver" and config.get("mode") == "merge-pr"
        recheck_merge = request.get("recheckMerge") is True
        if "recheckMerge" in request and (not recheck_merge or not merge_delivery):
            raise JobError("Merge polling requires an existing merge-pr delivery.")
        source = self.source(request.get("source")) if node_type in SOURCE_NODES else None
        reuse_local_source = request.get("reuseLocalSource") is True
        if "reuseLocalSource" in request and (not reuse_local_source or source is None or source["kind"] != "local"):
            raise JobError("Reusing a captured checkout requires a local project source.")
        expected_local_revision = request.get("expectedLocalSourceRevision")
        if "expectedLocalSourceRevision" in request and (not reuse_local_source or
                not isinstance(expected_local_revision, str) or not SNAPSHOT_ID.fullmatch(expected_local_revision)):
            raise JobError("A recorded checkout revision requires reuse of the local source and a valid snapshot.")
        expected_retained_snapshot = request.get("expectedRetainedSnapshot")
        if "expectedRetainedSnapshot" in request and (node_type not in ("coder", "test", "reviewer")
                or repair is not None or "stagingCorrection" in request
                or not isinstance(expected_retained_snapshot, str) or not SNAPSHOT_ID.fullmatch(expected_retained_snapshot)):
            raise JobError("A retained checkout retry requires a coder, test, or reviewer step and a valid snapshot.")
        pull_request = node_type == "deliver" and config.get("mode") in ("draft-pr", "approved-pr", "merge-pr")
        if pull_request:
            if source["kind"] != "git":
                raise JobError("Pull request delivery requires a registered HTTPS Git repository.")
        checkout = None
        if "repositoryCheckout" in request:
            if source is None or config.get("sourceConnection") or request.get("githubSource") is not None:
                raise JobError("A repository OAuth checkout cannot be combined with another checkout connection.")
            checkout = {"connection": repository_oauth_grant(request["repositoryCheckout"], source, "checkout")}
        named_delivery = "repositoryDelivery" in request
        if named_delivery:
            if not pull_request:
                raise JobError("Repository OAuth publication requires a pull-request delivery step.")
            write_required = config.get("mode") != "approved-pr" or request.get("approved") is True
            writer = repository_oauth_grant(request["repositoryDelivery"], source, "pull-request", required=write_required)
            if writer is not None and not write_required:
                raise JobError("Approve this pull request before sending a write credential.")

        agent_mode = node_type == "coder" and config.get("execution") == "agent"
        if agent_mode and ("profile" in config or config.get("agent") not in AGENT_CLIS or source is None):
            raise JobError("Agent execution requires Codex or Claude Code, a project source and no staff profile.")
        profile_role = node_type in {"coder", "reviewer", "staff"} and "profile" in config
        if node_type == "staff" and not profile_role:
            raise JobError("Select a saved staff profile and publish the workflow.")
        solo_council = node_type == "council" and council_mode(config) == CODEX_ONLY_COUNCIL
        try:
            grants = ([writer] if writer is not None else []) if named_delivery else select_grants(node_type, config, items)
        except MissingConnection as error:
            if profile_role:
                return outcome("waiting_connection", str(error), connectionScope="profile")
            if solo_council:
                return codex_council_wait(str(error), config.get("connections", {}).get("codex") or "codex")
            raise
        if node_type == "council":
            grants = [dict(grant, version=self.grant_version(grant)) for grant in grants]
        device = next((grant for grant in grants if device_grant(grant)), None)
        if device and node_type not in {"council", "coder", "reviewer", "staff"}:
            raise JobError("Personal device sign-in is available in Council and native workflow role steps.")
        payload = {"node": {"id": node["id"], "type": node_type, "config": config}, "runId": run,
                   "input": request.get("input"), "approved": request.get("approved") is True,
                   "previous": object_value(request.get("previous", {}), "Previous results"),
                   "connections": grants, "httpOrigins": sorted(self.http_origins), "mcpOrigins": sorted(self.mcp_origins)}
        if "githubIssue" in request and (node_type in ("coder", "reviewer")
                                         or pull_request and config.get("mode") == "draft-pr"):
            owner, repo, number = github_issue_reference(request["githubIssue"], source)
            payload["githubIssue"] = {"repository": f"{owner}/{repo}", "issueNumber": number}
        if "trackerTask" in request and node_type == "deliver":
            if "githubIssue" in request:
                raise JobError("A delivery cannot carry both a GitHub issue and a tracker task.")
            payload["trackerTask"] = {"provider": "jira", "key": tracker_task_key(request["trackerTask"])}
        payload |= forwarded_context(request, node_type)
        if node_type == "coder" and self.registries:
            payload["packageRegistries"] = list(self.registries)
        if node_type in ("coder", "reviewer"):
            payload["environment"] = {"packageRegistries": list(self.registries), "serviceKinds": list(self.service_kinds)}
        if repair is not None:
            payload["repair"] = repair
        if expected_local_revision is not None:
            payload["expectedLocalSourceRevision"] = expected_local_revision
        if expected_retained_snapshot is not None:
            payload["expectedRetainedSnapshot"] = expected_retained_snapshot
        if "verificationMode" in request:
            payload["verificationMode"] = verification_mode(request["verificationMode"], node_type)
        if node_type == "coder" and "staffInputs" in request:
            payload["staffInputs"] = object_value(request["staffInputs"], "Staff handoffs")
        if recheck_merge:
            payload["recheckMerge"] = True
        staging = request.get("stagingCorrection")
        storage_run = run
        if "stagingCorrection" in request:
            staging = object_value(staging, "Staging correction")
            if (set(staging) != {"cycle", "baseSnapshot"} or type(staging["cycle"]) is not int
                    or staging["cycle"] not in (1, 2) or not isinstance(staging["baseSnapshot"], str)
                    or not SNAPSHOT_ID.fullmatch(staging["baseSnapshot"]) or source is None or source["kind"] != "git"
                    or source["ref"] != staging["baseSnapshot"]
                    or (not merge_delivery and (node_type not in ("coder", "test", "reviewer") or repair is None
                        or repair["round"] != staging["cycle"] or "mergeConflict" in repair))
                    or (node_type == "coder" and repair["expectedSnapshot"] != staging["baseSnapshot"])):
                raise JobError("Staging correction requires a pinned merged Git snapshot and matching workflow stage.")
            storage_run = self.staging_storage_run(run, staging["cycle"])
            payload["stagingCorrection"] = staging
        ordinary_correction = repair is not None and staging is None and "mergeConflict" not in repair
        retain_checkout = ordinary_correction or expected_retained_snapshot is not None
        with acquired(self.slots, cancelled), ExitStack() as leases:
            if source is not None:
                payload["source"] = source
                volume = self.volume_name(project, storage_run)
                leases.enter_context(acquired(self.volume_lock(project, storage_run), cancelled))
                if retain_checkout and not self.run_volume_exists(volume):
                    summary = ("The saved correction checkout is unavailable. Start a new run." if ordinary_correction
                               else "The retained checkout for this retry is unavailable. Start a new run.")
                    return outcome("failed", summary)
            mount = None
            if device:
                key = self.accounts.key(project, device["id"], device["provider"])
                leases.enter_context(acquired(self.accounts.usage_lock(key), cancelled))
                try:
                    mount = self.accounts.job_mount(project, device)
                except MissingConnection as error:
                    if solo_council:
                        return codex_council_wait(str(error), device["name"])
                    if profile_role:
                        return outcome("waiting_connection", str(error), connectionScope="profile")
                    raise
            if source is None:
                result = self.job(payload, account_mount=mount, cancelled=cancelled)
            else:
                if retain_checkout:
                    initialized = None
                elif reuse_local_source or recheck_merge or (staging is not None and node_type != "coder"):
                    initialized = self.ensure_source(volume, source, config, items, cancelled, allow_create=False)
                elif checkout is not None:
                    initialized = self.ensure_source(volume, source, config, items, cancelled, oauth_checkout=checkout)
                else:
                    initialized = self.ensure_source(volume, source, config, items, cancelled, request.get("githubSource"))
                if initialized is not None:
                    return initialized
                offline_test = node_type == "test" and config.get("recipe") == "project"
                restored = package_volume = None
                if node_type == "test" and config.get("recipe") in packages.RESTORE_RECIPES and self.registries:
                    restored = self.restore_packages(source, volume, project, storage_run, cancelled)
                    if restored["status"] == "succeeded" and restored["output"]["packageRestore"]["status"] == "restored":
                        # Tests consume the restored cache offline and read-only.
                        package_volume = self.package_volume_name(project, storage_run)
                        payload["packageCache"] = True
                if restored is not None and restored["status"] != "succeeded":
                    result = restored
                    if isinstance(result["output"].get("packageRestore"), dict):
                        result["output"]["packageRestore"]["testsOffline"] = False
                elif agent_mode:
                    result = self.agent_coder(request, payload, config, grants, volume, mount, repair, cancelled, storage_run)
                elif offline_test and self.service_kinds:
                    result = self.test_with_services(payload, source, volume, storage_run, project, mount, cancelled, package_volume)
                else:
                    result = self.job(payload, volume=volume, writable=merge_delivery and not recheck_merge or node_type in {"council", "coder", "reviewer"},
                                      account_mount=mount, network="none" if offline_test else "bridge", cancelled=cancelled,
                                      package_volume=package_volume)
                if (node_type == "test" and config.get("recipe") == "weatherforecast" and result["status"] == "succeeded"
                        and result is not restored):
                    result = self.supplement_weatherforecast(result, payload, volume, cancelled, package_volume)
                if restored is not None and result is not restored and "packageRestore" in restored["output"]:
                    # The cache is consumed offline only by a project test (network none).
                    result["output"]["packageRestore"] = dict(restored["output"]["packageRestore"], testsOffline=offline_test)
                    if restored["output"]["packageRestore"]["status"] == "restored":
                        result["output"]["artifacts"] = result["output"]["artifacts"] + restored["output"]["artifacts"]
            if profile_role and result["status"] == "waiting_connection":
                result["output"]["connectionScope"] = "profile"
            if node_type == "test" and result["status"] in {"succeeded", "failed"} and result["output"].get("snapshot"):
                checkpoint = self.job({"operation": "record_test", "source": source, "nodeId": node["id"],
                                       "snapshot": result["output"]["snapshot"], "status": result["status"], "connections": []},
                                      volume=volume, writable=True, network="none", cancelled=cancelled)
                if checkpoint["status"] != "succeeded":
                    return outcome("failed", "The runner could not record the test outcome for this snapshot.")
            return result

    def service_run_key(self, project, storage_run):
        return self.storage_key(project, storage_run)[:48]

    def plan_services(self, source, volume, cancelled, expected_snapshot=None):
        """Job result naming the services the manifest of the run snapshot declares (offline, read-only state)."""
        request = {"operation": "service_plan", "source": source, "serviceKinds": list(self.service_kinds), "connections": []}
        if expected_snapshot is not None:
            request["expectedSnapshot"] = expected_snapshot
        return self.job(request, volume=volume, writable=False, network="none", cancelled=cancelled)

    def test_with_services(self, payload, source, volume, storage_run, project, mount, cancelled, package_volume):
        """The project test step. Declared services run on a private internal network that replaces `none`."""
        payload["serviceKinds"] = list(self.service_kinds)
        plan = self.plan_services(source, volume, cancelled)
        declared = plan["output"].get("services") if plan["status"] == "succeeded" else None
        if not declared:
            if plan["status"] != "succeeded":
                plan["output"].setdefault("errorCode", "verification_unavailable")
                return plan
            return self.job(payload, volume=volume, writable=False, account_mount=mount, network="none",
                            cancelled=cancelled, package_volume=package_volume)
        try:
            with self.service_network(declared, self.service_run_key(project, storage_run), cancelled) as running:
                payload["serviceEnvironment"] = running.env
                result = self.job(payload, volume=volume, writable=False, account_mount=mount, network=running.network,
                                  cancelled=cancelled, package_volume=package_volume)
                result["output"]["services"] = running.evidence
        except ServiceFailure as failure:
            data = {"exitCode": 1} if failure.error_code == "invalid_verification" else {}
            result = outcome("failed", failure.summary, [artifact("logs", "services.log", failure.log_text)],
                             errorCode=failure.error_code, snapshot=plan["output"]["snapshot"], services=failure.evidence, **data)
        return result

    def agent_coder(self, request, payload, config, grants, volume, mount, repair, cancelled, storage_run=None):
        """Run the CLI agent in container B behind an egress sidecar, then import its diff in the coder job C."""
        self.require_agent_support()
        if len(grants) != 1 or grants[0].get("provider") != config["agent"]:
            raise MissingConnection(f"Select one available {config['agent']} connection for this node.")
        cli = config["agent"]
        conn = {key: grants[0][key] for key in ("id", "name", "provider", "endpoint", "secret", "authMode", "scope")
                if key in grants[0]}
        limits = agent_limits(config)
        hosts = agent_hosts(cli, conn, self.http_origins) + packages.registry_hosts(self.registries)
        session = {"operation": "agent_session", "cli": cli, "connection": conn, "model": config.get("model"),
                   "limits": limits, "expectedSnapshot": repair["expectedSnapshot"] if repair else None,
                   "context": agent_context(request.get("agentContext")), "proxy": AGENT_PROXY,
                   "task": {key: value for key, value in payload.items() if key != "connections"}}
        secrets = redaction_values([conn])
        account_key = identity = tampered = None
        if mount:
            # The session holds the device-account volume writable so a rotated refresh token persists. Remember
            # whose account it is; anything else afterwards means the agent tampered with it.
            account_key = self.accounts.key(request["projectId"], conn["id"], cli)
            identity = self.accounts.identities.pop(account_key, None)
            connected = identity is not None
            if not connected:
                connected, identity = self.accounts.inspect(account_key, cli)
            if not connected or identity is None:
                raise MissingConnection(f"Reconnect the personal {cli} device account.")
        evidence = None
        try:
            with ExitStack() as running:
                svc = None
                if self.service_kinds:
                    svc, evidence = self.start_agent_services(payload, volume, repair, request["projectId"],
                                                              storage_run or request["runId"], cancelled, session, running)
                with self.egress_network(hosts, cancelled) as network:
                    session_result = self.job(session, volume=volume, writable=False, network=network, account_mount=mount,
                                              cancelled=cancelled, agent_seconds=limits["timeoutSeconds"],
                                              extra_networks=(svc.network,) if svc else ())
        finally:
            if account_key is not None:
                tampered = self.check_account_after_session(account_key, cli, identity)
        if tampered:
            return outcome("failed", tampered, errorCode="agent_failed")
        output = session_result["output"]
        if session_result["status"] != "succeeded" or not isinstance(output.get("agentResult"), dict):
            if evidence is not None:
                output["services"] = evidence
            return redact(session_result, secrets)
        # The services are gone here. The trusted importer reads the same account read-only so it can withhold the real
        # device tokens.
        imported = self.job(dict(payload, agentResult=output["agentResult"]), volume=volume, writable=True, network="none",
                            account_mount=f"{mount},readonly" if mount else None, cancelled=cancelled)
        if evidence is not None and isinstance(imported.get("output"), dict):
            imported["output"]["services"] = evidence
        return imported

    def start_agent_services(self, payload, volume, repair, project, storage_run, cancelled, session, stack):
        """(service set or None, evidence or None). A failure never fails the coder: it becomes a notice in the prompt."""
        try:
            plan = self.plan_services(payload["source"], volume, cancelled, repair["expectedSnapshot"] if repair else None)
            if plan["status"] != "succeeded":
                raise ServiceFailure(plan["output"].get("errorCode") or "verification_unavailable", plan["output"]["summary"], None)
            declared = plan["output"].get("services")
            if not declared:
                return None, None
            running = stack.enter_context(self.service_network(declared, self.service_run_key(project, storage_run), cancelled))
        except ServiceFailure as failure:
            reason = failure.summary
            evidence = failure.evidence or {"status": "failed", "reason": reason, "items": []}
        except JobError as error:
            reason = str(error)
            evidence = {"status": "failed", "reason": reason, "items": []}
        else:
            session["task"]["serviceEnvironment"] = running.env
            return running, running.evidence
        session["task"]["serviceNotice"] = f"Declared services were not started: {reason}"
        return None, evidence

    @contextmanager
    def egress_network(self, hosts, cancelled):
        """An internal network whose only exit is a CONNECT-only sidecar for hosts; both are removed on exit."""
        key = uuid.uuid4().hex
        network, sidecar = f"studio-agent-{key}", f"studio-egress-{key}"
        label = ["--label", AGENT_LABEL, "--label", f"devbox.studio.deployment={self.namespace}"]
        try:
            check_active(cancelled)
            docker("network", "create", "--internal", "--driver", "bridge", *label, network)
            options, command = egress_arguments(sidecar, self.namespace, hosts)
            docker(*options, self.image, *command)
            docker("network", "connect", "--alias", AGENT_PROXY["host"], network, sidecar)
            docker("start", sidecar)
            yield network
        finally:
            docker("container", "rm", "--force", sidecar, check=False)
            docker("network", "rm", network, check=False)

    def pull_lock(self, reference):
        with self.agent_check:
            return self.pull_locks.setdefault(reference, threading.Lock())

    @staticmethod
    def inspect_service_image(reference):
        """{id, volumes, digest} of a local image, or None when it is not present."""
        found = docker("image", "inspect", "--format", SERVICE_IMAGE, reference, check=False, timeout=30)
        if found.returncode:
            return None
        info = json.loads(found.stdout)
        if not isinstance(info, dict) or not IMAGE_ID.match(str(info.get("id"))):
            raise JobError("The service image could not be inspected.")
        volumes = sorted(info.get("volumes") or {})
        if any(not re.fullmatch(r"/[A-Za-z0-9_./-]*", path) for path in volumes):
            raise JobError("The service image declares an unsupported volume path.")
        digests = [item for item in info.get("digests") or [] if isinstance(item, str)]
        return {"id": info["id"], "volumes": volumes, "digest": digests[0] if digests else None}

    def pull_image(self, reference, cancelled, timeout=600):
        """docker pull that a cancelled run stops: the process is polled once a second and killed on cancel or timeout."""
        process = subprocess.Popen([*DOCKER, "pull", reference], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        deadline = self.clock() + timeout
        try:
            while True:
                try:
                    out, err = process.communicate(timeout=1)
                    return subprocess.CompletedProcess(process.args, process.returncode, out, err)
                except subprocess.TimeoutExpired:
                    check_active(cancelled)
                    if self.clock() >= deadline:
                        raise
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def service_image(self, kind, version, cancelled):
        """(inspected image, pulled). The broker pulls a missing image; jobs never do."""
        reference = services.image_reference(kind, version)
        info, pulled = self.inspect_service_image(reference), False
        if info is None:
            with acquired(self.pull_lock(reference), cancelled):
                info = self.inspect_service_image(reference)
                if info is None:
                    short = reference.removeprefix("docker.io/library/")
                    try:
                        pull = self.pull_image(reference, cancelled)
                    except subprocess.TimeoutExpired:
                        raise ServiceFailure("verification_unavailable", f"Pulling {short} timed out.", None, "pull timed out") from None
                    text = (pull.stderr + pull.stdout)[-SERVICE_LOG_BYTES:].decode(errors="replace")
                    if pull.returncode and missing_tag(text, reference):
                        raise ServiceFailure("invalid_verification", f"Image {short} does not exist. Use a published version.", None, text)
                    if pull.returncode:
                        raise ServiceFailure("verification_unavailable", f"Image {short} could not be pulled.", None, text)
                    pulled = True
                    info = self.inspect_service_image(reference)
                    if info is None:
                        raise ServiceFailure("verification_unavailable", f"Image {short} is unavailable after the pull.", None, text)
        return info, pulled

    def service_user(self, image_id, user):
        """(uid, gid) of the image's service user. Nothing numeric is hardcoded; the answer is cached per image ID."""
        key = (image_id, user)
        if key not in self.service_users:
            ids = []
            for flag in ("-u", "-g"):
                probe = docker("run", "--rm", "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                               "--read-only", "--entrypoint", "id", image_id, flag, user, check=False, timeout=60)
                text = probe.stdout.decode().strip()
                if probe.returncode or not text.isdigit():
                    raise JobError(f"The service user {user} could not be resolved.")
                ids.append(int(text))
            self.service_users[key] = tuple(ids)
        return self.service_users[key]

    def wait_for_service(self, container, deadline_seconds, cancelled):
        deadline = self.clock() + deadline_seconds
        while True:
            check_active(cancelled)
            state = docker("inspect", "--format", "{{.State.Status}} {{.State.Health.Status}}", container, timeout=15)
            status, _, health = state.stdout.decode().strip().partition(" ")
            if health == "healthy":
                return "healthy"
            if status in ("exited", "dead"):
                return "exited"
            if self.clock() >= deadline:
                return "unhealthy"
            self.sleep(1)

    def start_service(self, declared, item, network, container, run_key, cancelled, created):
        entry = services.CATALOG[declared["kind"]]
        started = self.clock()
        try:
            image, item["pulled"] = self.service_image(declared["kind"], declared["version"], cancelled)
        except ServiceFailure:
            item["status"] = "pull_failed"
            raise
        item["imageId"], item["digest"] = image["id"], image["digest"]
        uid, gid = self.service_user(image["id"], entry["user"])
        check_active(cancelled)
        created.append(container)
        docker(*services.create_arguments(declared["name"], container, declared["kind"], network, image["id"], image["volumes"],
                                          uid, gid, self.namespace, run_key))
        docker("start", container)
        state = self.wait_for_service(container, entry["deadline"], cancelled)
        item["status"] = state
        if state != "healthy":
            raise ServiceFailure("verification_unavailable", f"Service {declared['name']} ({declared['kind']}) is {state}.", None)
        item["startMs"] = int((self.clock() - started) * 1000)
        version = docker("exec", container, *entry["version"], check=False, timeout=30)
        line = version.stdout.decode(errors="replace").strip().splitlines()
        item["serverVersion"] = line[0][:120] if version.returncode == 0 and line else None

    @contextmanager
    def service_network(self, declared, run_key, cancelled):
        """An internal network with the declared service containers on it, healthy before the step starts. All are removed
        on exit, also when the step or the start fails."""
        key = uuid.uuid4().hex
        network = f"studio-svc-{key}"
        items = [{"name": entry["name"], "kind": entry["kind"], "version": entry["version"],
                  "image": services.image_reference(entry["kind"], entry["version"]), "imageId": None, "digest": None,
                  "pulled": False, "serverVersion": None, "status": "not_started", "startMs": None} for entry in declared]
        created = []
        try:
            try:
                check_active(cancelled)
                self.require_internal_networks("Service containers")
                if sum(services.memory_bytes(services.CATALOG[entry["kind"]]["memory"]) for entry in declared) > services.TOTAL_MEMORY_BYTES:
                    raise JobError("The declared services exceed the memory limit.")
                docker("network", "create", "--internal", "--driver", "bridge", *services.labels(self.namespace, run_key), network)
                for entry, item in zip(declared, items):
                    container = f"studio-svc-{key[:12]}-{entry['name']}"
                    self.start_service(entry, item, network, container, run_key, cancelled, created)
            except ServiceFailure as failure:
                failure.evidence = {"status": "failed", "reason": failure.summary, "items": items}
                if created and any(item["status"] in ("exited", "unhealthy") for item in items):
                    logs = docker("logs", "--tail", SERVICE_LOG_LINES, created[-1], check=False, timeout=30)
                    failure.log_text = (logs.stdout + logs.stderr)[-SERVICE_LOG_BYTES:].decode(errors="replace")
                raise
            except (JobError, subprocess.SubprocessError, OSError) as error:
                reason = str(error) if isinstance(error, JobError) else "Docker could not start the declared services."
                raise ServiceFailure("verification_unavailable", reason,
                                     {"status": "failed", "reason": reason, "items": items}, reason) from None
            yield ServiceSet(network, services.connection_environment(declared), {"status": "ready", "items": items})
        finally:
            for container in created:
                docker("container", "rm", "--force", "--volumes", container, check=False)
            docker("network", "rm", network, check=False)

    def restore_packages(self, source, volume, project, storage_run, cancelled):
        """Fenced restore phase: registry-only egress, read-only /state, the run's package volume writable, no credentials."""
        self.require_internal_networks()
        package = self.package_volume_name(project, storage_run)
        if not self.package_volume_exists(package):
            check_active(cancelled)
            docker("volume", "create", "--driver", "local", "--label", "devbox.studio.packages=true",
                   "--label", f"devbox.studio.deployment={self.namespace}", package)
        request = {"operation": "restore_packages", "source": source, "registries": list(self.registries),
                   "proxy": AGENT_PROXY, "connections": []}
        with self.egress_network(packages.registry_hosts(self.registries), cancelled) as network:
            return self.job(request, volume=volume, writable=False, network=network, cancelled=cancelled,
                            package_volume=package, package_writable=True)

    def check_account_after_session(self, key, provider, identity):
        """None when the account is as before. The volume is dropped (the owner reconnects) only on positive evidence of
        tampering; a failed inspection leaves it in place and fails the step."""
        try:
            connected, current = self.accounts.inspect(key, provider)
        except (OSError, ValueError, JobError, subprocess.SubprocessError):
            return (f"The personal {provider} device account could not be verified after the agent session. "
                    "It was left unchanged; run the step again.")
        if connected and current == identity:
            return None
        self.accounts.invalidate(key)
        return f"The agent session changed the personal {provider} device account. Reconnect it and run the step again."

    def check_internal_networks(self, purpose):
        if self.networks_ready:
            return
        version = docker("version", "--format", "{{.Server.Version}}").stdout.decode()
        if not docker_version_allows_internal_networks(version):
            raise JobError(f"{purpose} requires Docker Engine 26.0.0, 25.0.4 or 23.0.11 or later (CVE-2024-29018).")
        self.networks_ready = True

    def require_internal_networks(self, purpose="Package restore"):
        """Once per broker start: a Docker engine whose internal networks are safe (no importer needed). The purpose
        names the feature in the error: package restore or service containers."""
        with self.agent_check:
            self.check_internal_networks(purpose)

    def require_agent_support(self):
        """Once per broker start: a Docker engine whose internal networks are safe, and a job image with the importer."""
        with self.agent_check:
            if self.agent_ready:
                return
            self.check_internal_networks("Agent execution")
            probe = docker("run", "--rm", "--network", "none", "--entrypoint", "/usr/bin/python3", self.image,
                           "-IB", "-c", IMPORTER_CHECK, check=False, timeout=120)
            if probe.returncode:
                raise JobError("This Studio build cannot import agent results yet.")
            self.agent_ready = True

    def supplement_weatherforecast(self, baseline, payload, volume, cancelled, package_volume=None):
        initial = baseline["output"]
        revision = initial.get("snapshot")
        if not isinstance(revision, str) or not SNAPSHOT_ID.fullmatch(revision):
            return outcome("failed", "The WeatherForecast check did not identify its Git snapshot.")
        supplemental = self.job(dict(payload, operation="supplement_weatherforecast"),
                                volume=volume, network="none", cancelled=cancelled, package_volume=package_volume)
        extra = supplemental["output"]
        if extra.get("snapshot") != revision:
            return outcome("failed", "The supplemental WeatherForecast test did not verify the same Git snapshot.")
        if supplemental["status"] == "succeeded" and "verification" not in extra:
            return baseline
        result = dict(initial, **extra)
        result["summary"] = initial["summary"] + " " + extra["summary"]
        result["artifacts"] = initial["artifacts"] + extra["artifacts"]
        return {"status": supplemental["status"], "output": result}

    def grant_version(self, grant):
        fields = [grant.get(key) for key in ("id", "name", "provider", "endpoint", "secret")]
        if device_grant(grant):
            fields.append("device")
        return hmac.new(self.token.encode(), json_line(fields), hashlib.sha256).hexdigest()

    def source(self, source):
        source = object_value(source, "Registered project source")
        kind = source.get("kind")
        location = source.get("location")
        if kind == "local":
            relative_parts(location, "Local project path")
            return {"kind": kind, "location": location}
        if kind == "empty":
            if location != "" or source.get("ref") is not None:
                raise JobError("An empty project does not use a folder, repository URL or reference.")
            return {"kind": "empty", "location": ""}
        if kind != "git":
            raise JobError("Choose a registered Git or local project source.")
        location = git_remote(location, self.git_origins)
        ref = source.get("ref") or "HEAD"
        string_value(ref, "Git reference", 256)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/._-]*", ref) or ".." in ref:
            raise JobError("Use a Git branch, tag or full commit SHA.")
        return {"kind": kind, "location": location, "ref": ref}

    def ensure_source(self, volume, source, config, items, cancelled, github_source=None, *, allow_create=True, oauth_checkout=None):
        if self.run_volume_exists(volume):
            return None
        if not allow_create:
            if source["kind"] == "local":
                return outcome("failed", "The captured local checkout is unavailable. Start a new run to import the source again.")
            return outcome("failed", "The run-local checkout is absent. Check the submitted pull request in its provider.",
                           mergeState="blocked")
        github_repository = source["kind"] == "git" and origin(source["location"]) == "https://github.com"
        grants = []
        source_alias = config.get("sourceConnection")
        if isinstance(source_alias, str) and not source_alias.strip():
            source_alias = None
        if source["kind"] == "git" and source_alias is not None:
            provider = "azure-devops" if source["location"].startswith("https://dev.azure.com/") else "github"
            grants = [connection(items, source_alias, {provider})]
        elif oauth_checkout is not None:
            if oauth_checkout["connection"] is None:
                return outcome("failed", "The saved OAuth checkout is missing. Start a fresh run with the authorized repository grant.",
                               errorCode="git_access_denied", source=source, repoAccess="revoked")
            grants = [oauth_checkout["connection"]]
        elif github_source is not None:
            if not github_repository:
                raise JobError("A GitHub checkout connection requires a github.com repository.")
            checkout = object_value(github_source, "GitHub source grant").get("connection")
            try:
                if not isinstance(checkout, dict) or checkout.get("endpoint") is not None or checkout.get("authMode") != "key":
                    raise MissingConnection("The saved GitHub connection is unavailable.")
                grants = [connection([checkout], None, {"github"})]
            except MissingConnection:
                return outcome("failed", "The saved GitHub source connection is unavailable. Select a GitHub read connection and start a new run.",
                               errorCode="git_access_denied", source=source, repoAccess="revoked")
        with tempfile.TemporaryFile() as transfer:
            transfer.write(json_line({"operation": "source", "source": source, "connections": grants}))
            if source["kind"] == "local":
                try:
                    export_local(self.imports, source["location"], transfer, cancelled)
                except JobError as exc:
                    return outcome("failed", str(exc), errorCode="source_initialization_failed")
            transfer.seek(0)
            check_active(cancelled)
            docker("volume", "create", "--driver", "local", "--label", "devbox.studio.run=true",
                   "--label", f"devbox.studio.deployment={self.namespace}", volume)
            try:
                result = self.job(None, volume=volume, writable=True, transfer=transfer,
                                  network="bridge" if source["kind"] == "git" else "none", cancelled=cancelled)
            except BaseException:
                docker("volume", "rm", volume, check=False)
                raise
            if result["status"] != "succeeded":
                removed = docker("volume", "rm", volume, check=False)
                if result["status"] == "failed" and removed.returncode == 0:
                    result["output"].setdefault("errorCode", "source_initialization_failed")
                if github_repository and result["output"].get("errorCode") in {
                        "git_access_denied", "git_ref_not_found", "git_unavailable", "git_fetch_failed"}:
                    result["output"]["repoAccess"] = "connection" if grants else "anonymous"
                return redact(result, redaction_values(grants))
        return None

    def job(self, payload, *, volume=None, writable=False, transfer=None, network="bridge",
            account_mount=None, cancelled=lambda: False, deadline=None, agent_seconds=None,
            package_volume=None, package_writable=False, extra_networks=()):
        """agent_seconds marks an agent session container: its own entrypoint, limits and time budget, raw result."""
        if transfer is None:
            with tempfile.TemporaryFile() as source:
                source.write(json_line(payload))
                source.seek(0)
                result = self.job(payload, volume=volume, writable=writable, transfer=source, network=network,
                                  account_mount=account_mount, cancelled=cancelled, deadline=deadline,
                                  agent_seconds=agent_seconds, package_volume=package_volume,
                                  package_writable=package_writable, extra_networks=extra_networks)
            if agent_seconds is not None:
                # The patch is compared with credentials by the trusted importer; redacting here would rewrite it.
                return result
            return redact(result, redaction_values(payload["connections"]))

        name = f"studio-job-{uuid.uuid4().hex}"
        args = job_arguments(name, self.namespace, network, volume=volume, writable=writable,
                             account_mount=account_mount, agent=agent_seconds is not None,
                             package_volume=package_volume, package_writable=package_writable)
        command = ["-IB", "/opt/studio/agent_job.py"] if agent_seconds is not None else []
        try:
            check_active(cancelled)
            if deadline is None:
                docker(*args, self.image, *command)
            else:
                docker(*args, self.image, *command, timeout=min(30, max(0.01, deadline - time.monotonic())))
            for extra in extra_networks:
                docker("network", "connect", extra, name)
            check_active(cancelled)
            raw = self.collect(name, transfer, cancelled, agent_seconds)
            if not raw:
                raise JobError("The isolated job terminated without a bounded result.")
            decoded = json.loads(raw)
            if not isinstance(decoded, dict) or decoded.get("status") not in {
                "succeeded", "failed", "waiting_connection", "waiting_approval",
            } or not isinstance(decoded.get("output"), dict):
                raise JobError("The isolated job returned an invalid result.")
            return decoded
        except (json.JSONDecodeError, UnicodeError):
            raise JobError("The isolated job returned an invalid result.") from None
        except subprocess.TimeoutExpired:
            if deadline is not None and time.monotonic() >= deadline:
                raise PlanTimeout("The workflow planning request timed out.") from None
            raise JobError("The isolated job exceeded its configured time limit.") from None
        finally:
            docker("container", "rm", "--force", name, check=False)

    def collect(self, name, transfer, cancelled, agent_seconds=None):
        limit = self.timeout if agent_seconds is None else agent_seconds + AGENT_GRACE_SECONDS
        deadline = time.monotonic() + limit
        output = bytearray()
        with subprocess.Popen([*DOCKER, "start", "--attach", "--interactive", name], stdin=transfer,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                while True:
                    check_active(cancelled)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(child.args, limit)
                    if not select.select([child.stdout], [], [], min(remaining, 0.2))[0]:
                        continue
                    chunk = os.read(child.stdout.fileno(), 64 * 1024)
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > RESULT_LIMIT:
                        raise JobError("The isolated job exceeded its output limit.")
                while child.poll() is None:
                    check_active(cancelled)
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(child.args, limit)
                    time.sleep(0.05)
                if child.returncode:
                    raise JobError("The isolated job terminated without a bounded result.")
            finally:
                if child.poll() is None:
                    child.kill()
        return output


class Handler(BaseHTTPRequestHandler):
    server_version = "StudioRunner"

    def log_message(self, *_args):
        # Requests contain credentials. Never expose request lines or headers in logs.
        pass

    def respond(self, status, payload, *, ensure_ascii=True):
        data = json_line(payload, ensure_ascii=ensure_ascii)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def disconnected(self):
        try:
            return (bool(select.select([self.connection], [], [], 0)[0])
                    and not self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT))
        except BlockingIOError:
            return False
        except OSError:
            return True

    def do_GET(self):
        if self.path == "/health":
            self.respond(200, {"status": "ok"})
        else:
            self.respond(404, {"error": "Unknown endpoint."})

    def do_POST(self):
        received_at = time.monotonic()
        account_operations = {"/accounts/start": "start", "/accounts/status": "status", "/accounts/forget": "forget"}
        operation = account_operations.get(self.path)
        planning = self.path == "/plans"
        releasing = self.path == "/run-volumes/release"
        if self.path != "/execute" and operation is None and not planning and not releasing:
            self.respond(404, {"error": "Unknown endpoint."})
            return
        if not self.server.broker.authorize(self.headers.get("Authorization", "")):
            self.respond(401, {"error": "Unauthorized."})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            limit = 4096 if operation or releasing else 128 * 1024 if planning else REQUEST_LIMIT
            if not 0 < size <= limit or self.headers.get("Transfer-Encoding"):
                raise ValueError
            self.connection.settimeout(15)
            request = json.loads(self.rfile.read(size))
        except (ValueError, OSError, RecursionError):
            self.respond(400, {"error": "Invalid or oversized request."})
            return
        if releasing:
            try:
                self.server.broker.release_run_volumes(request, self.disconnected)
            except JobCancelled:
                return
            except JobError as exc:
                self.respond(409, {"error": str(exc)})
            except (OSError, ValueError, subprocess.SubprocessError):
                self.respond(503, {"error": "The runner could not release the run volumes."})
            else:
                self.send_response(204)
                self.end_headers()
            return
        if operation:
            try:
                result = self.server.broker.accounts.request(operation, object_value(request, "Device connection"),
                                                             received_at=received_at)
            except JobError as exc:
                self.respond(409, {"status": "failed", "error": str(exc)})
            except (OSError, ValueError, subprocess.SubprocessError):
                self.respond(503, {"status": "failed", "error": "The isolated login service could not complete the request."})
            else:
                self.respond(200, result)
            return
        if planning:
            try:
                result = self.server.broker.plan(request, self.disconnected)
            except JobCancelled:
                return
            except PlanRequestError as exc:
                self.respond(400, {"error": str(exc)})
            except MissingConnection as exc:
                self.respond(422, {"error": str(exc)})
            except PlanTimeout as exc:
                self.respond(504, {"error": str(exc)})
            except JobError as exc:
                self.respond(502, {"error": str(exc)})
            except (OSError, subprocess.SubprocessError):
                self.respond(502, {"error": "The isolated planner could not complete the request."})
            else:
                self.respond(200, result, ensure_ascii=False)
            return
        try:
            result = self.server.broker.execute(object_value(request, "Execution request"), self.disconnected)
        except JobCancelled:
            return
        except MissingConnection as exc:
            result = outcome("waiting_connection", str(exc))
        except JobError as exc:
            result = outcome("failed", str(exc))
        except (OSError, subprocess.SubprocessError):
            result = outcome("failed", "The isolated Docker runner could not complete this job.")
        self.respond(200, result)


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--port", type=int, default=8090)
    args = cli.parse_args()
    broker = Broker()
    with ThreadingHTTPServer(("0.0.0.0", args.port), Handler) as server:
        server.daemon_threads = False
        server.broker = broker
        def stop(*_args):
            broker.stopping.set()
            threading.Thread(target=server.shutdown).start()

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        try:
            server.serve_forever()
        finally:
            broker.accounts.close()


if __name__ == "__main__":
    main()
