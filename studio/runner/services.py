"""Declared service containers: the fixed catalog, manifest validation, connection environment and container arguments.

Standard library only, so the broker image (which has no verification module) can import it. The broker starts the
containers; the job image validates the declaration and the environment it receives.
"""

import re

from common import JobError


class InvalidVerification(JobError):
    """A project check or service definition that can be fixed by the coder."""


DEFAULT_KINDS = "postgres,redis,rabbitmq"
NAME = re.compile(r"[a-z][a-z0-9-]{0,30}\Z")
RESERVED_NAMES = frozenset({"egress", "localhost", "studio"})
SERVICE_LIMIT = 4
TOTAL_MEMORY_BYTES = 2 * 1024 ** 3
ENVIRONMENT_KEY = re.compile(r"(ConnectionStrings__[a-z][a-z0-9-]{0,30}|STUDIO_SERVICE_[A-Z0-9_]{1,60})\Z")
ENVIRONMENT_KEYS = 40
ENVIRONMENT_VALUE = 512
LABEL_SERVICE = "devbox.studio.service=true"
LABEL_RUN = "devbox.studio.service-run"

CATALOG = {
    "postgres": {
        "repository": "docker.io/library/postgres", "tag": "{v}-alpine", "default": "17",
        "pattern": re.compile(r"(1[3-8])(\.[0-9]{1,2})?\Z"), "user": "postgres", "port": 5432,
        "env": {"POSTGRES_USER": "studio", "POSTGRES_PASSWORD": "studio", "POSTGRES_DB": "studio"},
        "health": "pg_isready -U studio -d studio -h 127.0.0.1", "version": ("postgres", "--version"),
        "memory": "512m", "deadline": 60, "tmpfs": ("/var/run/postgresql", "/tmp"),
    },
    "redis": {
        "repository": "docker.io/library/redis", "tag": "{v}-alpine", "default": "7.2",
        "pattern": re.compile(r"(6\.2|7(\.[0-4])?|8(\.[0-9])?)\Z"), "user": "redis", "port": 6379,
        "env": {}, "health": "redis-cli -h 127.0.0.1 ping", "version": ("redis-server", "--version"),
        "memory": "256m", "deadline": 30, "tmpfs": ("/tmp",),
    },
    "rabbitmq": {
        "repository": "docker.io/library/rabbitmq", "tag": "{v}-alpine", "default": "4.1",
        "pattern": re.compile(r"(3\.13|4\.[0-2])\Z"), "user": "rabbitmq", "port": 5672,
        "env": {"RABBITMQ_DEFAULT_USER": "studio", "RABBITMQ_DEFAULT_PASS": "studio"},
        "health": "rabbitmq-diagnostics -q check_port_connectivity", "version": ("rabbitmqctl", "version"),
        "memory": "768m", "deadline": 120, "tmpfs": ("/var/lib/rabbitmq", "/tmp"),
    },
}


def parse_kinds(text):
    """The enabled kinds in catalog order: a comma list; the empty string turns the feature off."""
    wanted = set()
    for item in text.split(","):
        key = item.strip().lower()
        if not key:
            continue
        if key not in CATALOG:
            raise ValueError(f"Unknown service kind in STUDIO_SERVICES: {key}")
        wanted.add(key)
    return tuple(kind for kind in CATALOG if kind in wanted)


def available(kinds):
    return ", ".join(kinds)


def parse(value, enabled_kinds):
    """The normalized [{name, kind, version}] of a manifest `services` value; every error is an InvalidVerification."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > SERVICE_LIMIT:
        raise InvalidVerification(f"services must be a list of at most {SERVICE_LIMIT} service objects.")
    if value and not enabled_kinds:
        raise InvalidVerification(
            "Services are not enabled in this Studio. Remove the services entry and any checks that need them.")
    names, kinds, result = set(), set(), []
    for item in value:
        if (not isinstance(item, dict) or not {"name", "kind"} <= item.keys() or item.keys() - {"name", "kind", "version"}):
            raise InvalidVerification("Each service allows only name, kind and an optional version.")
        name, kind = item["name"], item["kind"]
        if (not isinstance(name, str) or not NAME.match(name) or name in RESERVED_NAMES
                or name.startswith("studio-")):
            raise InvalidVerification(
                "A service name must match [a-z][a-z0-9-]{0,30} and cannot be egress, localhost, studio or start with studio-.")
        if name in names:
            raise InvalidVerification(f"Service name repeats: {name}")
        if not isinstance(kind, str) or kind not in CATALOG or kind not in enabled_kinds:
            shown = kind if isinstance(kind, str) else "?"
            raise InvalidVerification(f"Service kind {shown} is not available. Available: {available(enabled_kinds)}.")
        if kind in kinds:
            raise InvalidVerification(f"Service kind appears more than once: {kind}")
        version = item.get("version", CATALOG[kind]["default"])
        if not isinstance(version, str) or not CATALOG[kind]["pattern"].match(version):
            raise InvalidVerification(
                f"Service {name} has an unsupported {kind} version. Accepted {kind} versions: {accepted_versions(kind)}.")
        names.add(name)
        kinds.add(kind)
        result.append({"name": name, "kind": kind, "version": version})
    return result


def accepted_versions(kind):
    """The versions the catalog pattern of a kind accepts, as readable text derived from the pattern itself."""
    pattern = CATALOG[kind]["pattern"]
    groups = []
    for major in range(0, 40):
        bare = bool(pattern.match(str(major)))
        minors = [minor for minor in range(100) if pattern.match(f"{major}.{minor}")]
        if not bare and not minors:
            continue
        shape = (bare, minors[:1], minors[-1:], len(minors))
        if groups and groups[-1][0] == shape and groups[-1][2] == major - 1:
            groups[-1][2] = major
        else:
            groups.append([shape, major, major])
    parts = []
    for (bare, first, last, count), low, high in groups:
        majors = str(low) if low == high else f"{low} to {high}"
        if not count:
            parts.append(majors)
        elif not bare and count == 1:
            parts.append(f"{majors}.{first[0]}" if low == high else f"{majors} with minor {first[0]}")
        else:
            span = f"{first[0]}" if count == 1 else f"{first[0]} to {last[0]}"
            parts.append(f"{majors}" + (" with an optional" if bare else " with a") + f" minor ({span})")
    return "; ".join(parts)


def versions_text(kinds):
    return " ".join(f"{kind}: {accepted_versions(kind)}." for kind in kinds)


def image_reference(kind, version):
    entry = CATALOG[kind]
    return f"{entry['repository']}:{entry['tag'].format(v=version)}"


def variable_name(name):
    return name.upper().replace("-", "_")


def connection_environment(items):
    """The variables the project reads for the started services (fixed, non-secret credentials)."""
    env = {}
    for item in items:
        name, kind = item["name"], item["kind"]
        port = CATALOG[kind]["port"]
        prefix = f"STUDIO_SERVICE_{variable_name(name)}_"
        env[prefix + "HOST"], env[prefix + "PORT"] = name, str(port)
        if kind == "postgres":
            env[f"ConnectionStrings__{name}"] = f"Host={name};Port={port};Database=studio;Username=studio;Password=studio"
            env[prefix + "USER"] = env[prefix + "PASSWORD"] = "studio"
            env[prefix + "URL"] = f"postgresql://studio:studio@{name}:{port}/studio"
        elif kind == "redis":
            env[f"ConnectionStrings__{name}"] = f"{name}:{port}"
            env[prefix + "URL"] = f"redis://{name}:{port}"
        else:
            url = f"amqp://studio:studio@{name}:{port}/"
            env[f"ConnectionStrings__{name}"] = url
            env[prefix + "USER"] = env[prefix + "PASSWORD"] = "studio"
            env[prefix + "URL"] = url
    env["STUDIO_SERVICE_NAMES"] = ",".join(item["name"] for item in items)
    return env


def validate_environment(value):
    """The service environment a job receives, or a JobError."""
    if (not isinstance(value, dict) or len(value) > ENVIRONMENT_KEYS):
        raise JobError("The service environment is invalid.")
    for key, text in value.items():
        if (not isinstance(key, str) or not ENVIRONMENT_KEY.match(key) or not isinstance(text, str)
                or len(text) > ENVIRONMENT_VALUE or any(ord(char) < 32 or ord(char) == 127 for char in text)):
            raise JobError("The service environment is invalid.")
    return dict(value)


def environment_names(env):
    """The started service names in a (validated) environment."""
    return [name for name in env.get("STUDIO_SERVICE_NAMES", "").split(",") if name]


def memory_bytes(text):
    return int(text[:-1]) * {"m": 1024 ** 2, "g": 1024 ** 3}[text[-1]]


def labels(namespace, run_key):
    return ["--label", "devbox.studio.agent=true", "--label", LABEL_SERVICE,
            "--label", f"devbox.studio.deployment={namespace}", "--label", f"{LABEL_RUN}={run_key}"]


def tmpfs_options(path, memory, uid, gid):
    if path == "/tmp":
        return f"{path}:rw,nosuid,nodev,size=64m,mode=1777"
    return f"{path}:rw,nosuid,nodev,size={memory},uid={uid},gid={gid},mode=0700"


def create_arguments(name, container, kind, network, image_id, volumes, uid, gid, namespace, run_key):
    """Every argument of `docker create` for one service. Nothing is published, bound or supplied by the project."""
    entry = CATALOG[kind]
    memory = entry["memory"]
    args = ["create", "--name", container, "--network", network, "--network-alias", name,
            "--security-opt", "no-new-privileges", "--cap-drop", "ALL", "--user", f"{uid}:{gid}", "--read-only",
            "--pids-limit", "256", "--cpus", "1", "--memory", memory, "--memory-swap", memory]
    for path in dict.fromkeys([*volumes, *entry["tmpfs"]]):
        args.extend(("--tmpfs", tmpfs_options(path, memory, uid, gid)))
    args.extend(("--log-driver", "json-file", "--log-opt", "max-size=1m", "--log-opt", "max-file=1",
                 "--health-cmd", entry["health"], "--health-interval", "2s", "--health-timeout", "5s",
                 "--health-retries", "1000", "--health-start-period", "0s", "--pull", "never",
                 *labels(namespace, run_key)))
    for key, text in entry["env"].items():
        args.extend(("-e", f"{key}={text}"))
    args.append(image_id)
    return args
