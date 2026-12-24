"""Run-local Git snapshots with no inherited Git configuration or credentials."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
from urllib.parse import urlsplit

from common import ARTIFACT_LIMIT, SNAPSHOT_ID, JobError, oauth_repository, origin, relative_parts


STATE = Path("/state")
BARE = STATE / "repository.git"
BASE = "refs/studio/base"
HEAD = "refs/heads/studio"
CONFLICT_REFS = "refs/studio/merge-conflicts"
GIT_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp/home", "LC_ALL": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
    "GIT_LFS_SKIP_SMUDGE": "1", "GIT_AUTHOR_NAME": "Devbox Studio", "GIT_AUTHOR_EMAIL": "studio@devbox.invalid",
    "GIT_COMMITTER_NAME": "Devbox Studio", "GIT_COMMITTER_EMAIL": "studio@devbox.invalid",
}


def git(*args, cwd=None, data=None, extra_env=None, accepted=(0,), timeout=90,
        message="Git could not access the run snapshot.", failure=None):
    env = GIT_ENV | (extra_env or {})
    call = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "http.followRedirects=false", *map(str, args)],
                          cwd=cwd, env=env, input=data, capture_output=True, timeout=timeout)
    if call.returncode not in accepted:
        if failure is not None:
            raise failure(call.stderr)
        raise JobError(message)
    return call


def bare(*args, **kwargs):
    return git("--git-dir", BARE, *args, **kwargs)


def credential_environment(remote, item):
    if not item:
        return {}
    provider = item["provider"]
    default = "https://dev.azure.com" if provider == "azure-devops" else "https://github.com"
    endpoint = item.get("endpoint") or default
    if origin(endpoint) != origin(remote):
        raise JobError("The Git connection is bound to a different repository origin.")
    if provider == "azure-devops" and origin(remote) != default:
        raise JobError("Azure DevOps connections currently support dev.azure.com.")
    if provider == "github" and origin(remote) == "https://dev.azure.com":
        raise JobError("Use an Azure DevOps connection for this remote.")
    if item.get("authMode") == "oauth":
        identity = oauth_repository(remote)
        if (identity[0] != provider or not item.get("repositoryLocation")
                or oauth_repository(item["repositoryLocation"]) != identity
                or item.get("repositoryPurpose") not in ("checkout", "pull-request")):
            raise JobError("The OAuth credential is not bound to this repository and operation.")
        if provider == "azure-devops":
            return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{remote}.extraheader",
                    "GIT_CONFIG_VALUE_0": "Authorization: Bearer " + item["secret"]}
    return {"GIT_ASKPASS": "/opt/studio/askpass", "STUDIO_GIT_PASSWORD": item["secret"]}


class GitFetchError(JobError):
    messages = {
        "git_ref_not_found": "The Git reference was not found. Check the branch name, tag or commit SHA in Project settings.",
        "git_access_denied": "Git could not access the repository. Verify the URL and choose a source connection with read access.",
        "git_unavailable": "Git could not reach the repository service. Check the runner network and provider availability, then retry.",
        "git_fetch_failed": "The registered Git reference could not be fetched. Check its URL, reference and source connection.",
    }

    def __init__(self, code, source):
        super().__init__(self.messages[code])
        self.code = code
        self.source = {"kind": "git", "location": source["location"], "ref": source["ref"]}


def fetch_code(stderr):
    detail = stderr[-32_768:].decode("utf-8", errors="replace").casefold()
    if re.search(r"could(?:n't| not) find remote ref|not our ref|unadvertised object", detail):
        return "git_ref_not_found"
    if re.search(r"requested url returned error: (?:401|403|404)\b|authentication failed|access denied|repository not found|"
                 r"could not read (?:username|password)|terminal prompts disabled|tf401019|tf401027|permission denied|"
                 r"(?:repository|project) .{1,256}(?:not found|does not exist)", detail):
        return "git_access_denied"
    if re.search(r"requested url returned error: (?:429|5\d\d)\b|could not resolve (?:host|proxy)|"
                 r"failed to connect|timed out|connection (?:reset|refused)|ssl certificate problem|"
                 r"ssl connection timeout|gnutls|network is unreachable", detail):
        return "git_unavailable"
    return "git_fetch_failed"


def fetch_source(source, conn):
    remote = source["location"]
    try:
        env = credential_environment(remote, conn)
    except JobError:
        raise GitFetchError("git_access_denied", source) from None
    try:
        bare("-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "fetch", "--no-tags", "--depth=1",
             "--", remote, source["ref"], extra_env=env, timeout=240,
             failure=lambda stderr: GitFetchError(fetch_code(stderr), source))
    except subprocess.TimeoutExpired:
        raise GitFetchError("git_unavailable", source) from None


def capture_source(payload, transfer, work):
    source = payload["source"]
    manifest = STATE / "source.json"
    if manifest.exists():
        raise JobError("This run already has an initialized source.")
    bare("init", "--bare", "--initial-branch=studio", BARE)
    if source["kind"] in {"local", "empty"}:
        directory = work / "import"
        directory.mkdir()
        if source["kind"] == "local":
            with tarfile.open(fileobj=transfer, mode="r|") as incoming:
                for member in incoming:
                    relative_parts(member.name, "Imported file")
                    if not member.isfile():
                        raise JobError("The local source contains an unsupported archive member.")
                    incoming.extract(member, directory, filter="data")
        git("init", "--initial-branch=studio", cwd=directory)
        git("add", "--all", cwd=directory)
        git("commit", "--allow-empty", "-m", "Initialize Studio source", cwd=directory)
        git("push", "--atomic", BARE, f"HEAD:{HEAD}", f"HEAD:{BASE}", cwd=directory)
    else:
        conn = next(iter(payload["connections"]), None)
        fetch_source(source, conn)
        revision = bare("rev-parse", "FETCH_HEAD^{commit}").stdout.decode().strip()
        if SNAPSHOT_ID.fullmatch(source["ref"]) and revision != source["ref"]:
            raise JobError("The fetched source differs from the requested Git commit.")
        bare("update-ref", BASE, revision)
        bare("update-ref", HEAD, revision)
    temporary = manifest.with_suffix(".tmp")
    temporary.write_text(json.dumps(source))
    temporary.replace(manifest)
    return snapshot()


def ensure_source(source):
    try:
        recorded = json.loads((STATE / "source.json").read_text())
    except (OSError, ValueError):
        raise JobError("The run source was interrupted before initialization. Start a fresh run.") from None
    if recorded != source:
        raise JobError("The registered source changed after this run started. Start a fresh run for the new source.")


def snapshot(ref=HEAD):
    return bare("rev-parse", "--verify", f"{ref}^{{commit}}").stdout.decode().strip()


def require_snapshot(expected):
    current = snapshot()
    if current != expected:
        raise JobError("The current Git snapshot no longer matches the review correction.")
    return current


def checkout(destination):
    git("clone", "--shared", "--branch=studio", "--", BARE, destination)
    return destination


def review_marker(node_id):
    return STATE / "reviews" / (hashlib.sha256(node_id.encode()).hexdigest() + ".json")


def record_review(node_id, revision, cli):
    marker = review_marker(node_id)
    marker.parent.mkdir(exist_ok=True)
    temp = marker.with_suffix(".tmp")
    temp.write_text(json.dumps({"revision": revision, "cli": cli}))
    temp.replace(marker)


def has_review(revision):
    return any(json.loads(path.read_text()).get("revision") == revision for path in (STATE / "reviews").glob("*.json"))


def record_test(node_id, revision, status):
    if revision != snapshot() or status not in ("succeeded", "failed"):
        raise JobError("The test evidence does not identify the current snapshot and pass/fail outcome.")
    directory = STATE / "tests"
    directory.mkdir(exist_ok=True)
    marker = directory / (hashlib.sha256(node_id.encode()).hexdigest() + ".json")
    temporary = marker.with_suffix(".tmp")
    temporary.write_text(json.dumps({"revision": revision, "status": status}))
    temporary.replace(marker)


def has_passing_tests(revision):
    evidence = [json.loads(path.read_text()) for path in (STATE / "tests").glob("*.json")]
    current = [entry["status"] for entry in evidence if entry.get("revision") == revision]
    return bool(current) and all(status == "succeeded" for status in current)


def was_coded(node_id, repair=None):
    ref = coder_ref(node_id, repair)
    if bare("show-ref", "--verify", "--quiet", ref, accepted=(0, 1)).returncode == 0:
        revision = snapshot(ref)
        if repair:
            require_snapshot(revision)
            expected = repair["expectedSnapshot"]
            if snapshot(ref + "-base") != expected:
                raise JobError("The saved correction does not start from the rejected snapshot.")
        return revision
    return None


def coder_ref(node_id, repair=None):
    if repair:
        key = [repair["reviewerId"], node_id, repair["round"]]
        if "mergeConflict" in repair:
            conflict = repair["mergeConflict"]
            key.extend([conflict["reviewedSnapshot"], conflict["targetSnapshot"]])
        identity = json.dumps(key).encode()
        return "refs/studio/repair/" + hashlib.sha256(identity).hexdigest()
    return "refs/studio/coder/" + hashlib.sha256(node_id.encode()).hexdigest()


def record_unchanged(node_id, repair):
    if "mergeConflict" in repair:
        raise JobError("Target conflict resolution requires a new implementation on the updated target.")
    expected = repair["expectedSnapshot"]
    ref = coder_ref(node_id, repair)
    commands = f"verify {HEAD} {expected}\ncreate {ref} {expected}\ncreate {ref}-base {expected}\n"
    bare("update-ref", "--stdin", data=commands.encode(),
         message="The rejected snapshot or saved correction changed before recording the evidence-only repair.")
    return expected


class PatchApplyError(JobError):
    def __init__(self, message, detail):
        super().__init__(message)
        self.detail = detail


PATCH_REJECTIONS = (
    (1, re.compile(rb"error: (?:patch failed: .+:[0-9]+|.+: patch does not apply)"),
     "A diff hunk does not match the pinned file contents."),
    (1, re.compile(rb"error: .+: (?:does not exist|already exists) in index"),
     "A file path or file operation does not match the pinned snapshot."),
    (128, re.compile(rb'error: (?:No valid patches in input \(allow with "--allow-empty"\)|'
                     rb'(?:corrupt patch|patch with only garbage) at (?:line |<stdin>:)[0-9]+|'
                     rb'git diff header lacks filename information(?: when removing [0-9]+ leading pathname components?)?'
                     rb'(?: at <stdin>:[0-9]+| \(line [0-9]+\)))'),
     "The diff has a malformed header or hunk."),
    (128, re.compile(rb"error: new file .+ depends on old contents"),
     "A hunk for a new file references old contents."),
    (128, re.compile(rb"error: deleted file .+ still has contents"),
     "A hunk for a deleted file leaves contents behind."),
)


def patch_rejection(check):
    details = set()
    for line in check.stderr.split(b"\n"):
        if not line.startswith((b"error: ", b"fatal: ")):
            continue
        for code, pattern, detail in PATCH_REJECTIONS:
            if check.returncode == code and pattern.fullmatch(line):
                details.add(detail)
                break
        else:
            return ""
    return " ".join(sorted(details))


def record_patch(node_id, patch, directory, repair=None):
    old = require_snapshot(repair["expectedSnapshot"]) if repair else snapshot()
    if repair and git("rev-parse", "HEAD", cwd=directory).stdout.decode().strip() != old:
        raise JobError("The coder checkout does not match the review correction.")
    message = "The native coder response did not apply as a Git diff to the current snapshot."
    check = git("apply", "--index", "--recount", "--check", "-", cwd=directory, data=patch.encode(),
                accepted=(0, 1, 128), message=message)
    if check.returncode:
        if detail := patch_rejection(check):
            raise PatchApplyError(message, detail)
        raise JobError(message)
    git("apply", "--index", "--recount", "-", cwd=directory, data=patch.encode(), message=message)
    if git("diff", "--cached", "--quiet", cwd=directory, accepted=(0, 1)).returncode == 0:
        raise JobError("The coder proposed no changes to the project.")
    git("commit", "-m", "Apply Studio coder changes", cwd=directory)
    revision = git("rev-parse", "HEAD", cwd=directory).stdout.decode().strip()
    if len(diff(old, "HEAD", directory).encode()) > ARTIFACT_LIMIT:
        raise JobError("The native coder change exceeds the artifact limit. Submit a smaller change.")
    ref = coder_ref(node_id, repair)
    leases = [f"--force-with-lease={HEAD}:{old}"]
    refspecs = [f"HEAD:{HEAD}", f"HEAD:{ref}"]
    if repair:
        leases.extend([f"--force-with-lease={ref}:", f"--force-with-lease={ref}-base:"])
        refspecs.append(f"{old}:{ref}-base")
    git("push", "--atomic", *leases, BARE, *refspecs, cwd=directory)
    return revision


def diff(before, after, directory=None):
    args = ("diff", "--no-ext-diff", "--no-textconv", "--binary", before, after, "--")
    data = (git(*args, cwd=directory) if directory is not None else bare(*args)).stdout
    return data.decode("utf-8", errors="replace")


def remote_branch(source, branch, connection):
    remote = source["location"]
    env = credential_environment(remote, connection)
    target = f"refs/heads/{branch}"
    ref = bare("-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "ls-remote", "--refs",
               "--", remote, target, extra_env=env,
               message="The delivery branch could not be read. Check the repository connection and its permissions.").stdout
    if not ref:
        return None
    lines = ref.decode().splitlines()
    if len(lines) != 1 or "\t" not in lines[0]:
        raise JobError("Git returned ambiguous data for the delivery branch.")
    revision, actual = lines[0].split("\t", 1)
    if actual != target or not SNAPSHOT_ID.fullmatch(revision):
        raise JobError("Git returned a different delivery reference.")
    return revision


def conflict_ref(reviewed, target):
    return f"{CONFLICT_REFS}/snapshots/{reviewed}/{target}"


def active_conflict_ref(node_id):
    return f"{CONFLICT_REFS}/deliveries/{hashlib.sha256(node_id.encode()).hexdigest()}"


def optional_snapshot(ref):
    return (snapshot(ref) if bare("show-ref", "--verify", "--quiet", ref, accepted=(0, 1)).returncode == 0
            else None)


def read_conflict(anchor):
    commit = bare("cat-file", "commit", anchor).stdout.decode()
    headers, body = commit.split("\n\n", 1)
    parents = [line.removeprefix("parent ") for line in headers.splitlines() if line.startswith("parent ")]
    if len(parents) != 3 or not all(SNAPSHOT_ID.fullmatch(parent) for parent in parents):
        raise JobError("The retained merge conflict references are invalid.")
    details = json.loads(body)
    return (*parents, details)


def finish_conflict(node_id):
    anchor = optional_snapshot(active_conflict_ref(node_id))
    if not anchor:
        return None
    reviewed, old_base, target, details = read_conflict(anchor)
    if optional_snapshot(conflict_ref(reviewed, target)) != anchor:
        raise JobError("The retained merge conflict evidence is missing.")
    head, base = snapshot(), snapshot(BASE)
    if head not in (reviewed, target) or base not in (old_base, target):
        # A correction was already committed on the updated target.
        return None
    if head != target or base != target:
        # Broker serializes jobs on the run volume. Recover stale ref locks left
        # by an interrupted job before completing its journaled transition.
        for ref in (HEAD, BASE):
            (BARE / f"{ref}.lock").unlink(missing_ok=True)
        commands = f"update {HEAD} {target} {head}\nupdate {BASE} {target} {base}\n"
        bare("update-ref", "--stdin", data=commands.encode(),
             message="The run snapshot changed while recording the updated delivery target.")
    return reviewed, old_base, target, details


def previous_conflict_link(node_id):
    anchor = optional_snapshot(active_conflict_ref(node_id))
    return read_conflict(anchor)[3]["pullRequestUrl"] if anchor else None


def conflict_count():
    return len(bare("for-each-ref", "--format=%(refname)", f"{CONFLICT_REFS}/snapshots").stdout.splitlines())


def prepare_conflict(source, branch, connection, node_id, reviewed, old_base, target, pull_url):
    protocols = ("-c", "protocol.allow=never", "-c", "protocol.https.allow=always")
    bare(*protocols, "fetch", "--no-tags", "--depth=128", "--", source["location"], f"refs/heads/{branch}",
         extra_env=credential_environment(source["location"], connection), timeout=240,
         message="The updated delivery target could not be fetched. Verify repository access and retry.")
    if snapshot("FETCH_HEAD") != target or remote_branch(source, branch, connection) != target:
        raise JobError("The target moved again while fetching the new snapshot. Retry after the branch stabilizes.")
    if bare("merge-base", "--is-ancestor", old_base, target, accepted=(0, 1)).returncode != 0:
        raise JobError(f"The target branch {branch} could not be verified as an advance from the reviewed base. Start a fresh run.")
    if snapshot() != reviewed or snapshot(BASE) != old_base:
        raise JobError("The run changed while verifying the updated target.")
    journal = conflict_ref(reviewed, target)
    details = {"branch": branch, "pullRequestUrl": pull_url}
    anchor = optional_snapshot(journal)
    if anchor:
        if read_conflict(anchor) != (reviewed, old_base, target, details):
            raise JobError("The saved merge conflict identifies a different target.")
    else:
        # A single commit permanently pins the reviewed head, old base and new
        # target before the working refs are moved.
        anchor = bare("commit-tree", f"{target}^{{tree}}", "-p", reviewed, "-p", old_base, "-p", target,
                      data=json.dumps(details).encode()).stdout.decode().strip()
        (BARE / f"{journal}.lock").unlink(missing_ok=True)
        bare("update-ref", journal, anchor, "")
    active = active_conflict_ref(node_id)
    (BARE / f"{active}.lock").unlink(missing_ok=True)
    bare("update-ref", active, anchor, optional_snapshot(active) or "")
    return finish_conflict(node_id)


def conflict_evidence(repair):
    conflict = repair["mergeConflict"]
    reviewed, target = conflict["reviewedSnapshot"], conflict["targetSnapshot"]
    anchor = optional_snapshot(conflict_ref(reviewed, target))
    if not anchor:
        raise JobError("The retained merge conflict evidence does not exist for these snapshots.")
    saved_reviewed, old_base, saved_target, details = read_conflict(anchor)
    if (saved_reviewed, saved_target, snapshot(BASE)) != (reviewed, target, target) or not has_review(reviewed):
        raise JobError("The retained conflict no longer matches the reviewed change and current target.")
    patch = diff(old_base, reviewed)
    paths = bare("diff", "--name-only", "--no-renames", "-z", old_base, reviewed, "--").stdout
    return details["branch"], patch, paths.decode(errors="replace").split("\0")[:-1]


def delivery_attempt(node_id, revision):
    digest = hashlib.sha256(f"{node_id}:{revision}".encode()).hexdigest()
    return STATE / "merge-attempts" / digest


def verify_remote_base(source, branch, imported_revision, connection):
    if remote_branch(source, branch, connection) != imported_revision:
        raise JobError("The target branch differs from the imported revision. Start a fresh run from the intended target branch.")


def published_branch(source, revision, branch, connection):
    remote = source["location"]
    env = credential_environment(remote, connection)
    target = f"refs/heads/{branch}"
    protocols = ("-c", "protocol.allow=never", "-c", "protocol.https.allow=always")
    failure = "The delivery branch could not be pushed. Check the repository connection and its write permissions."
    current = remote_branch(source, branch, connection)
    if current:
        if current != revision:
            raise JobError("The delivery branch already exists with a different snapshot.")
        return
    bare(*protocols, "push", f"--force-with-lease={target}:", "--", remote, f"{revision}:{target}",
         extra_env=env, timeout=240, message=failure)


def repository_context(revision, paths, budget=42_000, *, priority_paths=(), exclude=()):
    listing = bare("ls-tree", "-r", "-z", revision).stdout.decode("utf-8", errors="replace").split("\0")
    entries = {}
    for line in listing:
        if "\t" in line:
            attrs, path = line.split("\t", 1)
            mode, kind, oid = attrs.split()
            if kind == "blob" and mode in {"100644", "100755"} and safe_context_file(path):
                entries[path] = oid
    if paths is not None:
        if not isinstance(paths, list) or len(paths) > 30:
            raise JobError("Context files must be an array of at most 30 relative paths.")
        for path in paths:
            relative_parts(path, "Context file")
            if path not in entries and not priority_paths:
                raise JobError("A selected context file cannot be read as safe text from the snapshot.")
    order = paths if paths is not None else sorted(entries, key=context_priority)
    order = dict.fromkeys(path for path in [*priority_paths, *order] if path in entries and path not in exclude)
    shown_names = "\n".join(name for name in sorted(entries)[:300])[:8000]
    context = f"Source snapshot {revision}.\n\nTracked file paths (up to 300):\n{shown_names}\n"
    for path in order:
        if len(context.encode()) >= budget - 500:
            break
        oid = entries[path]
        if int(bare("cat-file", "-s", oid).stdout) > 12_000:
            continue
        blob = bare("cat-file", "blob", oid).stdout
        if b"\0" in blob:
            continue
        try:
            content = blob.decode()
        except UnicodeError:
            continue
        section = f"\n--- Source file {path} ---\n{content}\n"
        if len(context.encode()) + len(section.encode()) <= budget:
            context += section
    return context


def safe_context_file(path):
    name = Path(path).name.lower()
    return (not any(ord(char) < 32 for char in path)
            and not name.startswith((".env", "id_rsa", "id_ed25519"))
            and not name.endswith((".pem", ".key", ".pfx", ".lock", ".png", ".jpg", ".zip")))


KEY_FILE_NAMES = {"package.json", "pyproject.toml", "go.mod", "cargo.toml", "pom.xml", "global.json",
                  "directory.build.props"}


def context_priority(path):
    name = Path(path).name.lower()
    is_key_file = (name.startswith(("readme", "program.")) or name.endswith((".csproj", ".sln", ".fsproj"))
                   or name in KEY_FILE_NAMES or (name.startswith("requirements") and name.endswith(".txt")))
    return (not is_key_file, path.count("/"), path)


def tracked_paths(revision):
    """Names of all tracked paths in a snapshot, or an empty list when it cannot be read."""
    try:
        listing = bare("ls-tree", "-r", "-z", "--name-only", revision).stdout
    except (JobError, OSError, subprocess.SubprocessError):
        return []
    return [path for path in listing.decode("utf-8", errors="replace").split("\0") if path]


def read_snapshot_texts(revision, names, limit=65_536):
    """Read named regular UTF-8 files from a snapshot with git cat-file. Unreadable files are omitted."""
    texts = {}
    try:
        listing = bare("ls-tree", "-z", revision, "--", *names).stdout.decode("utf-8", errors="replace")
        for line in listing.split("\0"):
            if "\t" not in line:
                continue
            attrs, path = line.split("\t", 1)
            mode, kind, oid = attrs.split()
            if path not in names or kind != "blob" or mode not in {"100644", "100755"}:
                continue
            if int(bare("cat-file", "-s", oid).stdout) > limit:
                continue
            blob = bare("cat-file", "blob", oid).stdout
            try:
                if b"\0" not in blob:
                    texts[path] = blob.decode()
            except UnicodeError:
                continue
    except (JobError, OSError, ValueError, subprocess.SubprocessError):
        return {}
    return texts
