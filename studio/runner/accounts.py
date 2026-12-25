"""Studio broker lifecycle for personal device connections."""

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import re
import subprocess
import threading
import time

from account_login import ACCOUNT_MOUNTS, ACCOUNT_STORAGE, LOGIN_SECONDS, device_prompt, records
from common import DEVICE_PROVIDERS, JobError, MissingConnection, device_grant, device_id


# Starts cannot be admitted more than 30s after the broker sees the HTTP
# request. Keep canceled IDs through a whole login lifetime and that window.
START_ADMISSION_SECONDS = 30
FORGOTTEN_SECONDS = LOGIN_SECONDS + START_ADMISSION_SECONDS
FORGOTTEN_LIMIT = 4096


@dataclass
class Attempt:
    result: dict = field(default_factory=lambda: {"status": "pending"})
    finished: float | None = None


class Accounts:
    def __init__(self, docker, executable, image, namespace):
        self.docker = docker
        self.executable = executable
        self.image = image
        self.namespace = namespace
        self.lock = threading.RLock()
        self.usage = [threading.Lock() for _ in range(64)]
        self.attempts = {}
        self.forgotten = OrderedDict()
        self.closed = False
        self.identities = {}

    def key(self, project, connection, provider):
        if not isinstance(provider, str) or provider not in DEVICE_PROVIDERS:
            raise JobError("Select a provider with supported browser sign-in.")
        identity = "\0".join((self.namespace, device_id(project), device_id(connection), provider))
        return hashlib.sha256(identity.encode()).hexdigest()[:48]

    def usage_lock(self, key):
        return self.usage[int(key[:2], 16) % len(self.usage)]

    @staticmethod
    def volume(key):
        return f"studio-account-{key}"

    def labels(self, provider):
        return {"devbox.studio.account": "true", "devbox.studio.deployment": self.namespace,
                "devbox.studio.provider": provider}

    def owned(self, key, provider):
        saved = self.docker("volume", "inspect", "--format", "{{json .Labels}}", self.volume(key), check=False)
        if saved.returncode != 0:
            return False
        if json.loads(saved.stdout) != self.labels(provider):
            raise JobError("The device connection storage belongs to another service.")
        return True

    def arguments(self, key, provider, operation):
        args = ["--rm", "--init", "--read-only", "--user", "10001:10001", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", "128", "--memory", "768m",
                "--memory-swap", "768m", "--cpus", "1", "--log-driver", "none",
                "--mount", f"type=volume,source={self.volume(key)},target={ACCOUNT_STORAGE}"
                + (",readonly" if operation == "verify" else "")]
        if operation == "login":
            args.extend(("--tmpfs", "/tmp:rw,nosuid,nodev,exec,size=512m,mode=1777"))
        return [*args, "--entrypoint", "/usr/bin/python3"]

    def inspect(self, key, provider):
        """(connected, identity digest or None). The helper opens the volume read-only with no network."""
        if not self.owned(key, provider):
            return False, None
        probe = self.docker("run", "--network", "none", *self.arguments(key, provider, "verify"), self.image,
                            "-IB", "/opt/studio/account_login.py", "verify", provider, check=False)
        try:
            data = json.loads(probe.stdout)
        except ValueError:
            data = None
        if probe.returncode or not isinstance(data, dict) or data.get("status") not in ("connected", "failed"):
            raise JobError("The device connection storage could not be inspected.")
        return data["status"] == "connected", data.get("identity")

    def verify(self, key, provider):
        return self.inspect(key, provider)[0]

    def invalidate(self, key):
        """Drop the stored account so the next use asks the owner to reconnect."""
        self.docker("volume", "rm", self.volume(key), check=False)

    def reconcile(self):
        under = ("--filter", "label=devbox.studio.account=true",
                 "--filter", f"label=devbox.studio.deployment={self.namespace}")
        helpers = self.docker("container", "ls", "--all", "--quiet", *under).stdout.decode().split()
        for container in helpers:
            if re.fullmatch(r"[0-9a-f]{12,64}", container):
                self.docker("container", "rm", "--force", container, check=False)
        for provider in DEVICE_PROVIDERS:
            volumes = self.docker("volume", "ls", "--quiet", *under,
                                  "--filter", f"label=devbox.studio.provider={provider}").stdout.decode().split()
            for volume in volumes:
                if not volume.startswith("studio-account-"):
                    continue
                key = volume.removeprefix("studio-account-")
                if re.fullmatch(r"[0-9a-f]{48}", key):
                    try:
                        if self.owned(key, provider) and not self.verify(key, provider):
                            self.docker("volume", "rm", volume, check=False)
                    except (OSError, ValueError, JobError, subprocess.SubprocessError):
                        # A failed inspection is not proof that the account is incomplete.
                        continue

    def close(self):
        with self.lock:
            self.closed = True
            for key, attempt in self.attempts.items():
                if attempt.finished is None:
                    try:
                        self.docker("container", "rm", "--force", self.volume(key), check=False)
                    except (OSError, subprocess.SubprocessError):
                        continue

    def request(self, operation, payload, *, received_at=None):
        if received_at is None:
            received_at = time.monotonic()
        provider = payload.get("provider")
        key = self.key(payload.get("projectId"), payload.get("connectionId"), provider)
        with self.lock:
            now = time.monotonic()
            while self.forgotten and next(iter(self.forgotten.values())) <= now:
                self.forgotten.popitem(last=False)
            if key in self.forgotten:
                if operation == "forget":
                    self.forgotten[key] = now + FORGOTTEN_SECONDS
                    self.forgotten.move_to_end(key)
                return {"status": "expired"}
            attempt = self.attempts.get(key)
            if operation == "status":
                if attempt and attempt.result["status"] != "connected":
                    return attempt.result
                return {"status": "connected" if self.verify(key, provider) else "expired"}
            if operation == "forget":
                if len(self.forgotten) >= FORGOTTEN_LIMIT:
                    raise JobError("The canceled sign-in limit has been reached. Retry after the oldest cancellation expires.")
                usage = self.usage_lock(key)
                if not usage.acquire(blocking=False):
                    raise JobError("The device connection is in use. Retry after the current job finishes.")
                try:
                    if self.owned(key, provider):
                        if attempt and attempt.finished is None:
                            self.docker("container", "rm", "--force", self.volume(key), check=False)
                        self.docker("volume", "rm", self.volume(key))
                    self.attempts.pop(key, None)
                    self.forgotten[key] = time.monotonic() + FORGOTTEN_SECONDS
                finally:
                    usage.release()
                return {"status": "expired"}
            if self.closed:
                raise JobError("The device login service is shutting down.")
            if now - received_at >= START_ADMISSION_SECONDS:
                return {"status": "expired"}
            if attempt and attempt.finished is None:
                return attempt.result
            if self.verify(key, provider):
                return {"status": "connected"}
            self.prune()
            if sum(item.finished is None for item in self.attempts.values()) >= 4:
                raise JobError("Studio is already waiting for four browser sign-ins.")
            if self.owned(key, provider):
                self.docker("volume", "rm", self.volume(key))
            labels = [argument for label, value in self.labels(provider).items()
                      for argument in ("--label", f"{label}={value}")]
            self.docker("volume", "create", "--driver", "local", *labels, self.volume(key))
            if not self.owned(key, provider):
                raise JobError("Studio could not reserve device connection storage.")
            attempt = self.attempts[key] = Attempt()
            threading.Thread(target=self.login, args=(key, provider, labels, attempt), daemon=True).start()
            return attempt.result

    def prune(self):
        cutoff = time.monotonic() - LOGIN_SECONDS
        stale = [key for key, attempt in self.attempts.items() if attempt.finished is not None and attempt.finished < cutoff]
        for key in stale:
            self.attempts.pop(key)
        if len(self.attempts) >= 32:
            finished = [(key, attempt.finished) for key, attempt in self.attempts.items() if attempt.finished is not None]
            if finished:
                self.attempts.pop(min(finished, key=lambda entry: entry[1])[0])

    def login(self, key, provider, labels, attempt):
        name = self.volume(key)
        status = "failed"
        started = False
        try:
            with self.lock:
                if self.closed or self.attempts.get(key) is not attempt:
                    return
                self.docker("create", "--name", name, "--network", "bridge", *labels,
                            *self.arguments(key, provider, "login"), self.image,
                            "-IB", "/opt/studio/account_login.py", "login", provider)
                started = True
            with subprocess.Popen([*self.executable, "start", "--attach", name], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
                try:
                    deadline = time.monotonic() + LOGIN_SECONDS + 15
                    for raw in records(process, deadline):
                        progress = json.loads(raw)
                        status = progress.get("status")
                        if status == "pending":
                            pending = device_prompt(provider, progress.get("verificationUrl"), progress.get("userCode"))
                            with self.lock:
                                if self.attempts.get(key) is not attempt:
                                    break
                                attempt.result = pending
                    if process.wait(timeout=5) or status not in ("connected", "failed", "expired"):
                        status = "failed"
                finally:
                    if process.poll() is None:
                        process.kill()
        except TimeoutError:
            status = "expired"
        except (OSError, ValueError, AttributeError, JobError, subprocess.SubprocessError):
            status = "failed"
        finally:
            with self.lock:
                if self.attempts.get(key) is attempt:
                    try:
                        if started:
                            self.docker("container", "rm", "--force", name, check=False)
                        if status == "connected" and not self.verify(key, provider):
                            status = "failed"
                        if status != "connected" and self.owned(key, provider):
                            self.docker("volume", "rm", name, check=False)
                    except (OSError, ValueError, JobError, subprocess.SubprocessError):
                        status = "failed"
                    attempt.result = {"status": status}
                    attempt.finished = time.monotonic()

    def job_mount(self, project, grant):
        account = device_grant(grant)
        provider = grant["provider"]
        key = self.key(project, account, provider)
        connected, identity = self.inspect(key, provider)
        if not connected:
            raise MissingConnection(f"Reconnect the personal {provider} device account.")
        # The caller holds the account's usage lock; an agent session reads this as the pre-session identity.
        self.identities[key] = identity
        return f"type=volume,source={self.volume(key)},target={ACCOUNT_MOUNTS / account}"
