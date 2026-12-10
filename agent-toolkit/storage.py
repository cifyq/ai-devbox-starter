"""Private, recoverable filesystem transactions for user configuration."""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile


class Conflict(ValueError):
    pass


class RedirectedPath(Conflict):
    """Recovery must retain its current direction until the path is restored."""


def encode(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def content(path):
    if path.is_symlink():
        raise RedirectedPath(f"Symlink at {path}. Restore the original path and rerun the installer.")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


ACL = "system.posix_acl_access"


def access_acl(path_or_fd):
    try:
        return os.getxattr(path_or_fd, ACL).hex()
    except OSError as exc:
        # A filesystem without POSIX ACL support cannot supply an inherited
        # access ACL either. Writing a requested ACL must still succeed below.
        if exc.errno in (errno.ENODATA, errno.ENOTSUP):
            return None
        raise


def set_metadata(fd, mode, uid, gid, acl):
    current = os.fstat(fd)
    if uid is not None and (current.st_uid, current.st_gid) != (uid, gid):
        os.fchown(fd, uid, gid)
    # A temporary file can inherit named grants from the directory's default
    # ACL. Replace or remove them before chmod opens the group-class mask.
    if access_acl(fd) != acl:
        if acl is None:
            os.removexattr(fd, ACL)
        else:
            os.setxattr(fd, ACL, bytes.fromhex(acl))
    # Both writing and chown can clear the set-ID bits on Linux.
    os.fchmod(fd, mode)
    updated = os.fstat(fd)
    if uid is not None and (updated.st_uid, updated.st_gid) != (uid, gid):
        raise PermissionError(f"Cannot preserve file ownership {uid}:{gid}")
    if stat.S_IMODE(updated.st_mode) != mode:
        raise PermissionError(f"Cannot preserve file mode {mode:o}")
    if access_acl(fd) != acl:
        raise PermissionError("Cannot preserve POSIX access ACL")


def file_info(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def check_path(path):
    if not path.is_absolute() or ".." in path.parts:
        raise RedirectedPath(f"Invalid transaction path {path}. Restore the original journal and rerun the installer.")
    for component in (*reversed(path.parents), path):
        info = file_info(component)
        if info is None:
            break
        if stat.S_ISLNK(info.st_mode):
            raise RedirectedPath(f"Symlink at {component}. Restore the original path and rerun the installer.")
        if component != path and not stat.S_ISDIR(info.st_mode):
            raise RedirectedPath(f"Expected a directory at {component}. Restore it and rerun the installer.")


def check_replay_paths(records):
    for row in records:
        path = Path(row["path"])
        if "ancestor" in row and Path(row["ancestor"]) not in path.parents:
            raise RedirectedPath(f"Invalid ancestor for {path}. Restore the original journal and rerun the installer.")
        try:
            check_path(path)
        except PermissionError:
            # An inaccessible untouched row can still trigger normal rollback
            # of the published prefix. Recheck it strictly before row access.
            continue


UNCONDITIONAL = object()


def check_version(path, expected):
    check_path(path)
    if expected is UNCONDITIONAL:
        return
    current = file_info(path)
    if current is None and expected is None:
        return
    if current and expected and os.path.samestat(current, expected) and current.st_ctime_ns == expected.st_ctime_ns:
        return
    raise Conflict(f"{path} changed before publication. Review your edit and retry.")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def existing_parent(path):
    while not path.exists():
        path = path.parent
    return path


def sync_tree(directory, anchor, *, create):
    # The journal records the pre-existing ancestor. On restart, a directory
    # can be visible even though the process died before syncing its parent.
    check_path(directory)
    current = existing_parent(anchor)
    for part in directory.relative_to(current).parts:
        child = current / part
        if create:
            child.mkdir(mode=0o700, exist_ok=True)
        elif not child.is_dir():
            break
        sync_directory(current)
        current = child
    return current


class PublishedError(OSError):
    """The namespace changed, but its directory sync failed."""


class PreservedConflict(Conflict):
    """A competing version was retained in the staging entry for reconciliation."""


class LegacySyncError(OSError):
    """Keep the journal pending until its existing destination tree is durable."""


def sync_legacy_parent(directory, home):
    # A legacy transaction may have created any visible directory below the
    # pre-existing user home or, for external destinations, the mount root.
    try:
        if home is not None and directory.is_relative_to(home):
            anchor = home
        else:
            anchor = existing_parent(directory)
            while not anchor.is_mount():
                anchor = anchor.parent
        parent = sync_tree(directory, anchor, create=False)
        sync_directory(parent)
        return parent
    except OSError as exc:
        raise LegacySyncError(f"Cannot sync the legacy destination tree for {directory}: {exc}") from exc


def publish_file(temp, path, *, create_only):
    if create_only:
        # The complete staging inode is on the same filesystem. link(2)
        # publishes it only if no other writer has claimed the destination.
        try:
            os.link(temp, path)
        except FileExistsError as exc:
            raise Conflict(f"{path} already exists. Preserve the file and retry.") from exc
        try:
            temp.unlink()
        except OSError as exc:
            raise PublishedError(f"Published {path} but could not remove staging file {temp}") from exc
    else:
        os.replace(temp, path)


AT_FDCWD = -100
RENAME_NOREPLACE = 1
RENAME_EXCHANGE = 2


def rename_with_flags(source, destination, flags):
    # Ubuntu's glibc exposes Linux renameat2. Fail before modifying the file
    # when its filesystem cannot perform the requested atomic operation.
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "renameat2"):
        raise OSError(errno.ENOTSUP, "Atomic guarded rename is unavailable", destination)
    if libc.renameat2(AT_FDCWD, os.fsencode(source), AT_FDCWD, os.fsencode(destination), flags) < 0:
        number = ctypes.get_errno()
        if number in (errno.EINVAL, errno.ENOTSUP) and flags in (RENAME_EXCHANGE, RENAME_NOREPLACE):
            # Windows bind mounts (Docker Desktop drvfs/9p) reject renameat2 flags
            # but support hard links and plain rename. Emulate the flag with them.
            # The emulation is not atomic against a concurrent writer.
            emulate_rename(source, destination, flags)
            return
        raise OSError(number, os.strerror(number), destination)


def emulate_rename(source, destination, flags):
    if flags == RENAME_NOREPLACE:
        os.link(source, destination)  # FileExistsError keeps the NOREPLACE contract.
        os.unlink(source)
        return
    destination = Path(destination)
    fd, name = tempfile.mkstemp(prefix=f".devbox-swap-{destination.name[:32]}-", dir=destination.parent)
    os.close(fd)
    hold = Path(name)
    hold.unlink()
    os.link(destination, hold)          # Keep the previous entry.
    try:
        os.replace(source, destination)  # Destination is never absent.
    except OSError:
        hold.unlink()
        raise
    os.replace(hold, source)            # Source now holds the previous entry, as after an exchange.


def regular_version(path):
    # rename changes ctime itself. Compare content, permissions and the file
    # identity across the move, including a writer restoring an old mtime.
    info = file_info(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        fingerprint = hashlib.file_digest(stream, "sha256").digest()
        acl = access_acl(fd)
        if os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
            raise Conflict(f"{path} changed while reading its version.")
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                info.st_nlink, info.st_size, info.st_mtime_ns, fingerprint, acl)


def matches_version(path, version):
    info = file_info(path)
    if info is None or (info.st_dev, info.st_ino) != version[:2]:
        return False
    try:
        return regular_version(path) == version
    except (FileNotFoundError, PermissionError, Conflict):
        # A writer still has this inode open, or has restricted its permissions.
        return False


def publish_existing(temp, path, expected, *, remove):
    previous = regular_version(path)
    staged = None if remove else regular_version(temp)
    check_version(path, expected)
    if previous is None:
        raise Conflict(f"Expected a regular file at {path}.")
    if remove:
        os.replace(path, temp)  # Move the actual entry into our empty staging file.
    else:
        rename_with_flags(temp, path, RENAME_EXCHANGE)
    try:
        if matches_version(temp, previous):
            temp.unlink()
            return
        # Only restore over our own published version. When another save
        # races the restore itself, the second exchange retains that save too.
        if remove:
            try:
                rename_with_flags(temp, path, RENAME_NOREPLACE)
            except FileExistsError:
                pass
        elif matches_version(path, staged):
            rename_with_flags(temp, path, RENAME_EXCHANGE)
            if matches_version(temp, staged):
                temp.unlink()
        sync_directory(path.parent)
    except (OSError, Conflict) as exc:
        raise PublishedError(f"Check {path} and recovery entry {temp} after publication: {exc}") from exc
    if file_info(temp) is not None:
        raise PreservedConflict(f"Concurrent saves at {path}. A competing entry is preserved at {temp}.")
    raise Conflict(f"{path} changed during publication. The concurrent edit was restored.")


def atomic(path, data, mode=0o600, uid=None, gid=None, acl=None, *, expected=UNCONDITIONAL, sync_parent=True):
    check_path(path)
    guarded = expected is not UNCONDITIONAL and expected is not None
    if data is None and not guarded:
        check_version(path, expected)
        if expected is not None:
            path.unlink(missing_ok=True)
    else:
        fd, name = tempfile.mkstemp(prefix=f".devbox-{path.name[:32]}-", dir=path.parent)
        temp = Path(name)
        staging_inode = os.fstat(fd)
        try:
            with os.fdopen(fd, "wb") as f:
                if data is not None:
                    f.write(data)
                    f.flush()
                    set_metadata(f.fileno(), mode, uid, gid, acl)
                    os.fsync(f.fileno())
            if guarded:
                publish_existing(temp, path, expected, remove=data is None)
            else:
                check_version(path, expected)
                publish_file(temp, path, create_only=expected is None)
        except (PublishedError, PreservedConflict):
            raise
        except BaseException as exc:
            # A signal immediately after exchange can leave the user's inode
            # under the temporary name. Only clean up our own staging inode.
            remaining = file_info(temp)
            if remaining is not None and os.path.samestat(staging_inode, remaining) and (
                    not guarded or isinstance(exc, Exception)):
                temp.unlink()
            raise
    if sync_parent:
        try:
            sync_directory(path.parent)
        except OSError as exc:
            raise PublishedError(f"Cannot sync {path.parent} after publishing {path}: {exc}") from exc


def writable_directory(directory, target):
    check_path(directory)
    parent = existing_parent(directory)
    if not parent.is_dir() or not os.access(parent, os.R_OK | os.W_OK | os.X_OK, effective_ids=True):
        raise PermissionError(f"Cannot update {target} through {parent}. Check directory permissions.")
    return parent


def preflight(path, before, *, dry):
    check_path(path)
    if content(path) != before:
        raise Conflict(f"{path} changed during planning. Review your changes and retry.")
    parent = writable_directory(path.parent, path)
    if not dry:
        sync_directory(parent)
    if before is None:
        access_acl(parent)
        return dict(mode=0o600, uid=None, gid=None, acl=None, ancestor=str(parent))
    info = path.stat()
    directory = parent.stat()
    if directory.st_mode & stat.S_ISVTX and os.geteuid() not in (0, directory.st_uid, info.st_uid):
        raise PermissionError(f"Sticky directory permissions prevent updating {path}.")
    mode = stat.S_IMODE(info.st_mode)
    # Exercise the same ownership and mode operations on this filesystem
    # before publishing changes to any of the selected clients.
    try:
        acl = access_acl(path)
        if not dry:
            with tempfile.TemporaryFile(dir=parent) as probe:
                set_metadata(probe.fileno(), mode, info.st_uid, info.st_gid, acl)
    except OSError as exc:
        raise PermissionError(f"Cannot preserve ownership and permissions of {path}: {exc}") from exc
    return dict(mode=mode, uid=info.st_uid, gid=info.st_gid, acl=acl, ancestor=str(parent))


class Plan:
    def __init__(self, state, *, home=None):
        self.state = state
        self.home = home if home is not None else existing_parent(state)
        self.changes = {}
        self.notes = []

    def put(self, path, before, after):
        if before != after:
            if path in self.changes:
                raise Conflict(f"Overlapping destinations at {path}. Select distinct CLI directories.")
            self.changes[path] = (before, after)

    def commit(self, dry):
        for path, (before, after) in self.changes.items():
            verb = "REMOVE" if after is None else "CREATE" if before is None else "UPDATE"
            print(verb, path)
        for note in self.notes:
            print(note)
        if not self.changes:
            print("No changes.")
            return
        records = [
            dict(path=str(path), before=digest(before), after=digest(after), **preflight(path, before, dry=dry))
            for path, (before, after) in self.changes.items()
        ]
        backups = self.state / "backups"
        check_path(self.state / "pending")
        writable_directory(self.state, self.state / "pending")
        existing = writable_directory(backups, backups)
        # sync_tree opens each existing directory between the home and backups.
        for relative in existing.relative_to(self.home).parents:
            directory = self.home / relative
            if not os.access(directory, os.R_OK | os.X_OK, effective_ids=True):
                raise PermissionError(f"Cannot read and search journal directory {directory}. Check directory permissions.")
        if dry:
            return
        sync_tree(backups, self.home, create=True)
        folder = Path(tempfile.mkdtemp(dir=backups))
        sync_directory(backups)
        # All backup files are in one new private directory. The progress
        # publication below syncs their entries together before pending.
        for i, (before, after) in enumerate(self.changes.values()):
            if before is not None:
                atomic(folder / f"{i}.before", before, sync_parent=False)
            if after is not None:
                atomic(folder / f"{i}.after", after, sync_parent=False)
        atomic(folder / "changes.json", encode(records), sync_parent=False)
        atomic(folder / "progress", b"0")
        atomic(self.state / "pending", folder.name.encode())
        recover(self.state, home=self.home, committing=True)
        print("Backups:", folder)


def apply_record(folder, index, row, rollback, home):
    source, target = ("after", "before") if rollback else ("before", "after")
    path = Path(row["path"])
    check_path(path)
    info = file_info(path)
    current = digest(content(path))
    recorded_ancestor = row.get("ancestor")
    ancestor = Path(recorded_ancestor) if recorded_ancestor else sync_legacy_parent(path.parent, home)
    if current == row[target]:
        if recorded_ancestor:
            sync_directory(sync_tree(path.parent, ancestor, create=False))
        return
    if current != row[source]:
        raise Conflict(f"{path} changed during installation. Save your edit separately, reconcile with {folder}, then retry.")
    backup = folder / f"{index}.{target}"
    check_path(backup)
    data = backup.read_bytes() if row[target] is not None else None
    if digest(data) != row[target]:
        raise Conflict(f"Damaged transaction in {folder}; inspect its backup before retrying.")
    mode, uid, gid = row["mode"], row.get("uid"), row.get("gid")
    acl = row.get("acl")
    if info is not None:
        current_metadata = stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, access_acl(path)
        if data is None and not rollback and (mode, uid, gid, acl) != current_metadata:
            raise Conflict(f"Ownership or permissions of {path} changed. Review them and retry.")
        mode, uid, gid, acl = current_metadata
    elif rollback and ("uid" not in row or "acl" not in row):
        raise Conflict(f"Legacy backup {folder} lacks full permissions for deleted {path}. Restore it with its original ownership, mode and ACL and retry.")
    sync_tree(path.parent, ancestor, create=data is not None)
    atomic(path, data, mode, uid, gid, acl, expected=info)


def recover(state, *, home=None, committing=False):
    pointer = state / "pending"
    check_path(pointer)
    name = content(pointer)
    if name is None:
        return
    name = name.decode()
    if not name or name in (".", "..") or Path(name).name != name:
        raise RedirectedPath(f"Invalid transaction name in {pointer}. Restore the original pointer and rerun the installer.")
    folder = state / "backups" / name
    for entry in ("changes.json", "progress", "rollback"):
        check_path(folder / entry)
    sync_directory(sync_tree(folder, home if home is not None else state, create=False))
    records = json.loads((folder / "changes.json").read_bytes())
    check_replay_paths(records)
    rollback = folder / "rollback"
    failure = None
    if not rollback.exists():
        # Only these rows might have reached their destination before a crash.
        # Older journals had no cursor, so all their rows must be inspected.
        progress = folder / "progress"
        saved = content(progress)
        limit = len(records) if saved is None else int(saved)
        try:
            for i, row in enumerate(records):
                path = Path(row["path"])
                check_path(path)
                if i >= limit:
                    atomic(progress, str(i + 1).encode())
                if row["after"] is None and "acl" not in row:
                    # Before an older journal deletes a still-present file,
                    # save the permissions its original writer did not record.
                    info = file_info(path)
                    if info and stat.S_ISREG(info.st_mode):
                        row.setdefault("uid", info.st_uid)
                        row.setdefault("gid", info.st_gid)
                        row["acl"] = access_acl(path)
                        atomic(folder / "changes.json", encode(records))
                try:
                    apply_record(folder, i, row, rollback=False, home=home)
                except PublishedError:
                    limit = max(limit, i + 1)
                    raise
                limit = max(limit, i + 1)
        except (LegacySyncError, RedirectedPath):
            raise
        except (OSError, Conflict) as exc:
            # Record the known prefix and direction before undoing anything.
            check_replay_paths(records)
            atomic(rollback, str(limit).encode())
            failure = exc
    if rollback.exists():
        for i in reversed(range(int(rollback.read_bytes()))):
            apply_record(folder, i, records[i], rollback=True, home=home)
        print("Rolled back transaction:", folder)
    check_replay_paths(records)
    check_path(folder / "changes.json")
    staged_files = list(folder.glob("*.after"))
    for staged in staged_files:
        check_path(staged)
    atomic(pointer, None)
    for staged in staged_files:
        check_path(staged)
        staged.unlink()
    sync_directory(folder)
    if failure and (committing or isinstance(failure, PreservedConflict)):
        raise failure
