import contextlib
import errno
import io
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL))
import storage


def metadata(path):
    info = path.stat()
    return info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)


def linux_acl(named_permissions, other_permissions, owner_permissions=6):
    # linux/posix_acl_xattr.h: version 2, then tag/permissions/id entries.
    no_id = 0xffffffff
    entries = ((1, owner_permissions, no_id), (2, named_permissions, 65534), (4, 0, no_id),
               (16, 4, no_id), (32, other_permissions, no_id))
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


class Transactions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="toolkit storage ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.state = self.home / ".local/share/devbox-agent-toolkit"
        self.codex = self.home / ".codex"
        self.claude = self.home / ".claude"
        self.codex.mkdir()
        self.claude.mkdir()

    def unprivileged_home(self):
        self.credentials = {}
        if os.geteuid() == 0:
            self.credentials = dict(user=65534, group=65534, extra_groups=[])
            for path in [self.home, *self.home.rglob("*")]:
                os.chown(path, 65534, 65534)

    def run_tool(self, *args, ok=True):
        process = subprocess.run(
            [str(TOOL / "install.py"), *args, "--home", str(self.home)],
            cwd=self.home, env=dict(os.environ, HOME=str(self.home)), capture_output=True,
            text=True, **getattr(self, "credentials", {}),
        )
        self.assertEqual(process.returncode == 0, ok, process.stdout + process.stderr)
        return process

    def install_acl(self, path, name, acl):
        try:
            os.setxattr(path, name, acl)
        except OSError as exc:
            if exc.errno == errno.ENOTSUP:
                self.skipTest("temporary filesystem does not support Linux POSIX ACLs")
            raise

    def test_access_acl_and_absence_of_inherited_grants_survive_install_uninstall(self):
        self.home.chmod(0o755)
        settings = self.claude / "settings.json"
        settings.write_bytes(b"{}")
        guide = self.claude / "CLAUDE.md"
        guide.write_text("Personal guidance.\n")
        guide.chmod(0o640)
        deny = linux_acl(named_permissions=0, other_permissions=4)
        self.install_acl(settings, storage.ACL, deny)
        self.install_acl(self.claude, "system.posix_acl_default", linux_acl(4, 0, owner_permissions=7))
        for operation in ("install", "uninstall"):
            self.run_tool(operation, "--cli", "claude")
            self.assertEqual(os.getxattr(settings, storage.ACL), deny)
            with self.assertRaises(OSError) as missing:
                os.getxattr(guide, storage.ACL)
            self.assertEqual(missing.exception.errno, errno.ENODATA)
            if os.geteuid() == 0:
                for path in (settings, guide):
                    attempt = subprocess.run(["/usr/bin/test", "-r", str(path)], user=65534,
                                             group=65534, extra_groups=[])
                    self.assertEqual(attempt.returncode, 1, path)

    def test_acl_read_error_stops_before_publication(self):
        target = self.claude / "config"
        target.write_bytes(b"original")
        plan = storage.Plan(self.state, home=self.home)
        plan.put(target, b"original", b"updated")
        with contextlib.redirect_stdout(io.StringIO()):
            with patch.object(os, "getxattr", side_effect=PermissionError(errno.EACCES, "denied")):
                for dry in (True, False):
                    with self.assertRaisesRegex(PermissionError, "Cannot preserve"):
                        plan.commit(dry)
        self.assertFalse(self.state.exists())
        self.assertEqual(target.read_bytes(), b"original")

    def test_published_unlink_sync_error_rolls_back_acl_and_syncs_rollback_intent_first(self):
        path = self.codex / "remove"
        path.write_bytes(b"original")
        acl = linux_acl(0, 4)
        self.install_acl(path, storage.ACL, acl)
        plan = storage.Plan(self.state, home=self.home)
        plan.put(path, b"original", None)
        sync = storage.sync_directory
        fail = True
        rollback_synced = False

        def fail_after_delete(directory):
            nonlocal fail, rollback_synced
            if directory == self.codex and not path.exists() and fail:
                fail = False
                raise OSError("injected directory sync error after unlink")
            if directory.parent == self.state / "backups" and (directory / "rollback").exists():
                rollback_synced = True
            if directory == self.codex and not fail and path.exists():
                self.assertTrue(rollback_synced)
            sync(directory)

        with contextlib.redirect_stdout(io.StringIO()), patch.object(storage, "sync_directory", fail_after_delete):
            with self.assertRaisesRegex(OSError, "after unlink"):
                plan.commit(False)
        self.assertFalse(fail)
        self.assertTrue(rollback_synced)
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(os.getxattr(path, storage.ACL), acl)
        self.assertFalse((self.state / "pending").exists())

    def test_recovery_syncs_visible_directory_created_before_interruption(self):
        path = self.codex / "agents/nested/role"
        plan = storage.Plan(self.state, home=self.home)
        plan.put(path, None, b"installed")
        sync = storage.sync_directory

        def interrupt_after_mkdir(directory):
            if directory == self.codex and (directory / "agents").is_dir():
                raise KeyboardInterrupt()
            sync(directory)

        with contextlib.redirect_stdout(io.StringIO()), patch.object(storage, "sync_directory", interrupt_after_mkdir):
            with self.assertRaises(KeyboardInterrupt):
                plan.commit(False)
        self.assertFalse(path.exists())
        synced = []
        publish = storage.publish_file

        def record(directory):
            sync(directory)
            synced.append(directory)

        def require_synced_ancestors(temp, destination, *, create_only):
            if destination == path:
                self.assertIn(self.codex, synced)
                self.assertIn(self.codex / "agents", synced)
            publish(temp, destination, create_only=create_only)

        with patch.object(storage, "sync_directory", record), patch.object(storage, "publish_file", require_synced_ancestors):
            storage.recover(self.state, home=self.home)
        self.assertEqual(path.read_bytes(), b"installed")
        self.assertIn(path.parent, synced)
        self.assertNotIn(self.home.parent, synced)

    def test_journal_and_cross_volume_destination_sync_before_pending_removal_and_cleanup(self):
        shared = Path("/dev/shm")
        if not shared.is_dir() or shared.stat().st_dev == self.home.stat().st_dev:
            self.skipTest("requires a second writable filesystem")
        temp = tempfile.TemporaryDirectory(dir=shared)
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "config"
        plan = storage.Plan(self.state, home=self.home)
        plan.put(path, None, b"installed")
        events = []
        sync = storage.sync_directory
        publish = storage.publish_file
        unlink = os.unlink
        pointer = self.state / "pending"

        def record_sync(directory):
            sync(directory)
            events.append(("sync", directory))

        def record_publish(src, dst, *, create_only):
            publish(src, dst, create_only=create_only)
            events.append(("publish", dst))
            if dst == path:
                raise KeyboardInterrupt()  # the file is visible, the directory is still unsynced

        def record_unlink(target, *args, **kwargs):
            unlink(target, *args, **kwargs)
            events.append(("unlink", target))

        with contextlib.redirect_stdout(io.StringIO()), patch.object(storage, "sync_directory", record_sync):
            with patch.object(storage, "publish_file", record_publish), self.assertRaises(KeyboardInterrupt):
                plan.commit(False)
            folder = self.state / "backups" / pointer.read_text()
            with patch.object(os, "unlink", record_unlink):
                storage.recover(self.state, home=self.home)
        sequence = [
            ("sync", self.home), ("sync", self.state), ("sync", folder.parent),
            ("publish", folder / "0.after"), ("publish", folder / "changes.json"),
            ("publish", folder / "progress"), ("sync", folder), ("publish", pointer),
            ("sync", self.state), ("publish", folder / "progress"), ("sync", folder),
            ("publish", path), ("sync", path.parent), ("unlink", pointer),
            ("sync", self.state), ("unlink", folder / "0.after"), ("sync", folder),
        ]
        position = 0
        for event in sequence:
            position = events.index(event, position) + 1
        self.assertEqual(path.read_bytes(), b"installed")

    def test_pending_unlink_sync_failure_retains_staged_data(self):
        path = self.codex / "config"
        plan = storage.Plan(self.state, home=self.home)
        plan.put(path, None, b"installed")
        pointer = self.state / "pending"
        sync = storage.sync_directory

        def fail_after_unlink(directory):
            if directory == self.state and path.exists() and not pointer.exists():
                raise OSError("injected failure after pending was unlinked")
            sync(directory)

        with contextlib.redirect_stdout(io.StringIO()), patch.object(storage, "sync_directory", fail_after_unlink):
            with self.assertRaisesRegex(OSError, "after pending was unlinked"):
                plan.commit(False)
        folder, = (self.state / "backups").iterdir()
        self.assertEqual((folder / "0.after").read_bytes(), b"installed")
        self.assertEqual(path.read_bytes(), b"installed")

    def test_read_only_second_client_fails_before_installing_first(self):
        self.unprivileged_home()
        self.claude.chmod(0o555)
        self.addCleanup(self.claude.chmod, 0o700)
        for flags in (["--dry-run"], []):
            failure = self.run_tool("install", "--cli", "both", *flags, ok=False)
            self.assertIn(str(self.claude), failure.stderr)
            self.assertFalse(list(self.codex.iterdir()))
            self.assertFalse(self.state.exists())
        self.run_tool("install", "--cli", "codex")
        self.run_tool("uninstall", "--cli", "codex")

    def test_preview_inspects_metadata_without_probe_or_sync(self):
        path = self.claude / "settings.json"
        path.write_bytes(b"before")
        plan = storage.Plan(self.state, home=self.home)
        plan.put(path, b"before", b"after")
        with (contextlib.redirect_stdout(io.StringIO()), patch.object(os, "fsync", side_effect=AssertionError),
              patch.object(tempfile, "TemporaryFile", side_effect=AssertionError),
              patch.object(tempfile, "mkstemp", side_effect=AssertionError),
              patch.object(storage, "access_acl", wraps=storage.access_acl) as acl):
            plan.commit(True)
        acl.assert_called_with(path)
        self.assertFalse(self.state.exists())
        self.assertEqual(path.read_bytes(), b"before")

    def test_unprivileged_preview_checks_existing_backup_directory(self):
        backups = self.state / "backups"
        backups.mkdir(parents=True)
        self.unprivileged_home()
        backups.chmod(0o555)
        self.addCleanup(backups.chmod, 0o700)
        failure = self.run_tool("install", "--cli", "codex", "--dry-run", ok=False)
        self.assertIn(str(backups), failure.stderr)
        backups.chmod(0o700)
        self.run_tool("install", "--cli", "codex", "--dry-run")
        self.assertFalse(list(backups.iterdir()))
        self.assertFalse(list(self.codex.iterdir()))

    def test_unprivileged_journal_ancestors_require_read_and_search(self):
        backups = self.state / "backups"
        backups.mkdir(parents=True)
        local = self.home / ".local"
        other = self.home / "external config root"
        config = other / "selected"
        config.mkdir(parents=True)
        self.unprivileged_home()
        local.chmod(0o311)
        self.addCleanup(local.chmod, 0o700)
        for present in (True, False):
            if not present:
                backups.rmdir()
            for flags in (["--dry-run"], []):
                with self.subTest(backups_present=present, flags=flags):
                    failure = self.run_tool("install", "--cli", "claude", *flags, ok=False)
                    self.assertIn(str(local), failure.stderr)
                    self.assertEqual(backups.exists(), present)
                    self.assertFalse((self.state / "pending").exists())
                    self.assertFalse(list(self.claude.iterdir()))

        local.chmod(0o700)
        other.chmod(0o111)
        self.addCleanup(other.chmod, 0o700)
        for flags in (["--dry-run"], []):
            self.run_tool("install", "--cli", "claude", "--claude-dir", str(config), *flags)
        self.assertTrue((config / "settings.json").is_file())

    def pause_before_replay(self, plan):
        with (contextlib.redirect_stdout(io.StringIO()), patch.object(storage, "recover", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            plan.commit(False)
        return self.state / "backups" / (self.state / "pending").read_text()

    def test_redirected_replay_paths_preserve_files_and_journal_direction(self):
        cases = [
            ("already applied", False, 0, False, False),
            ("later dangling directory", False, 1, True, False),
            ("legacy deletion", False, 1, False, True),
            ("rollback", True, 0, False, False),
        ]
        for label, rollback, redirected, dangling, legacy in cases:
            with self.subTest(label=label), contextlib.redirect_stdout(io.StringIO()):
                parent = self.home / label
                paths = [parent / name / "config" for name in ("one", "two")]
                plan = storage.Plan(self.state, home=self.home)
                for path in paths:
                    path.parent.mkdir(parents=True)
                    path.write_bytes(b"before")
                    plan.put(path, b"before", None if legacy and path == paths[1] else b"after")
                folder = self.pause_before_replay(plan)
                changes = folder / "changes.json"
                if legacy:
                    rows = json.loads(changes.read_bytes())
                    for row in rows:
                        del row["acl"], row["ancestor"]
                    changes.write_bytes(storage.encode(rows))
                if rollback:
                    (folder / "rollback").write_bytes(b"2")
                if rollback or label == "already applied":
                    paths[0].write_bytes(b"after")
                if rollback:
                    paths[1].write_bytes(b"after")
                journal = {p.name: p.read_bytes() for p in folder.iterdir()}
                before = [p.read_bytes() for p in paths]
                live = paths[redirected].parent
                held = parent / "saved directory"
                live.rename(held)
                live.symlink_to(parent / "missing" if dangling else held, target_is_directory=True)
                with self.assertRaisesRegex(storage.RedirectedPath, "Restore"):
                    storage.recover(self.state, home=self.home)
                self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, journal)
                self.assertEqual((self.state / "pending").read_text(), folder.name)
                live.unlink()
                held.rename(live)
                self.assertEqual([p.read_bytes() for p in paths], before)
                storage.recover(self.state, home=self.home)
                expected = [b"before", b"before"] if rollback else [b"after", None if legacy else b"after"]
                self.assertEqual([storage.content(p) for p in paths], expected)
                self.assertFalse((self.state / "pending").exists())

    def test_redirected_journal_components_require_restoration(self):
        target = self.codex / "config"
        plan = storage.Plan(self.state, home=self.home)
        plan.put(target, None, b"after")
        folder = self.pause_before_replay(plan)
        pointer = self.state / "pending"
        for component in (folder, folder.parent, pointer):
            with self.subTest(component=component.name):
                held = component.with_name("saved")
                component.rename(held)
                component.symlink_to(component.with_name("missing") if component == pointer else held)
                failure = self.run_tool("uninstall", "--cli", "codex", ok=False)
                self.assertIn("Restore", failure.stderr)
                self.assertFalse(target.exists())
                self.assertTrue(component.is_symlink())
                component.unlink()
                held.rename(component)
        storage.recover(self.state, home=self.home)
        self.assertEqual(target.read_bytes(), b"after")
        self.assertFalse(pointer.exists())

    @unittest.skipUnless(os.geteuid() == 0, "requires chown to create a foreign-owned config")
    def test_unpreservable_owner_fails_before_installing_other_client(self):
        self.unprivileged_home()
        settings = self.claude / "settings.json"
        settings.write_bytes(b"{}")
        settings.chmod(0o644)
        original = metadata(settings)
        failure = self.run_tool("install", "--cli", "both", ok=False)
        self.assertIn(str(settings), failure.stderr)
        self.assertFalse(list(self.codex.iterdir()))
        self.assertFalse(self.state.exists())
        self.assertEqual((settings.read_bytes(), metadata(settings)), (b"{}", original))

    @unittest.skipUnless(os.geteuid() == 0, "requires chown to create a foreign-owned config")
    def test_install_and_uninstall_preserve_foreign_owner_group_and_mode(self):
        settings = self.claude / "settings.json"
        settings.write_bytes(b'{"theme":"dark"}')
        os.chown(settings, 65534, 65533)
        settings.chmod(0o2640)
        original = metadata(settings)
        self.run_tool("install", "--cli", "claude")
        self.assertIn("hooks", json.loads(settings.read_bytes()))
        self.assertEqual(metadata(settings), original)
        self.run_tool("uninstall", "--cli", "claude")
        self.assertEqual(json.loads(settings.read_bytes()), {"theme": "dark"})
        self.assertEqual(metadata(settings), original)

    def recover_partial_install(self, legacy):
        first = self.codex / "legacy-generated"
        second = self.claude / "legacy-generated"
        first.write_bytes(b"installed")
        folder = self.state / "backups/old"
        folder.mkdir(parents=True)
        records = []
        for i, path in enumerate((first, second)):
            row = dict(path=str(path), before=None, after=storage.digest(b"installed"), mode=0o600)
            if not legacy:
                row.update(uid=None, gid=None)
            records.append(row)
            (folder / f"{i}.after").write_bytes(b"installed")
        (folder / "changes.json").write_bytes(storage.encode(records))
        if not legacy:
            (folder / "progress").write_bytes(b"1")
        (self.state / "pending").write_bytes(b"old")
        self.unprivileged_home()
        self.claude.chmod(0o555 if legacy else 0)
        self.addCleanup(self.claude.chmod, 0o700)
        self.run_tool("uninstall", "--cli", "codex")
        self.claude.chmod(0o700)
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertFalse((self.state / "pending").exists())

    def test_legacy_partial_install_can_roll_back_with_read_only_second_client(self):
        self.recover_partial_install(legacy=True)

    def test_legacy_recovery_syncs_home_and_external_ancestors_before_retiring_journal(self):
        mount = Path("/dev/shm")
        if not mount.is_mount() or mount.stat().st_dev == self.home.stat().st_dev:
            self.skipTest("requires a second writable filesystem")
        temp = tempfile.TemporaryDirectory(dir=mount)
        self.addCleanup(temp.cleanup)
        external = Path(temp.name)
        sync = storage.sync_directory
        for rollback in (False, True):
            with self.subTest(rollback=rollback), contextlib.redirect_stdout(io.StringIO()):
                name = "rollback" if rollback else "forward"
                local = self.codex / name / "agents/role"
                outside = external / name / "client/agents/role"
                local.parent.mkdir(parents=True)
                local.write_bytes(b"role")
                if rollback:
                    # The previous process has already removed the external
                    # file and its leaf directory, leaving a visible prefix.
                    outside.parent.parent.mkdir(parents=True)
                else:
                    outside.parent.mkdir(parents=True)
                    outside.write_bytes(b"role")
                folder = self.state / "backups" / name
                folder.mkdir(parents=True)
                records = [
                    dict(path=str(path), before=None, after=storage.digest(b"role"), mode=0o600)
                    for path in (local, outside)
                ]
                (folder / "changes.json").write_bytes(storage.encode(records))
                if rollback:
                    (folder / "rollback").write_text("2")
                pointer = self.state / "pending"
                pointer.write_text(name)
                blocked = outside.parent.parent

                def deny(directory):
                    if directory == blocked:
                        raise PermissionError("injected legacy ancestor sync failure")
                    sync(directory)

                with patch.object(storage, "sync_directory", deny), self.assertRaisesRegex(OSError, "legacy"):
                    storage.recover(self.state, home=self.home)
                self.assertEqual(pointer.read_text(), name)
                self.assertEqual((folder / "rollback").exists(), rollback)
                self.assertTrue(local.exists())
                synced = []

                def record(directory):
                    sync(directory)
                    if pointer.exists():
                        synced.append(directory)

                with patch.object(storage, "sync_directory", record):
                    storage.recover(self.state, home=self.home)
                for directory in (self.codex, local.parent.parent, local.parent, mount, external,
                                  outside.parent.parent.parent, outside.parent.parent):
                    self.assertIn(directory, synced)
                if not rollback:
                    self.assertIn(outside.parent, synced)
                self.assertNotIn(self.home.parent, synced)
                self.assertNotIn(mount.parent, synced)
                self.assertEqual(local.exists(), not rollback)
                self.assertEqual(outside.exists(), not rollback)
                self.assertFalse(pointer.exists())

    def test_recovery_can_roll_back_if_untouched_client_becomes_unsearchable(self):
        self.recover_partial_install(legacy=False)

    def test_interrupted_rollback_restores_deleted_file_and_its_metadata(self):
        first = self.codex / "first"
        second = self.claude / "second"
        first.write_bytes(b"original")
        if os.geteuid() == 0:
            os.chown(first, 65534, 65533)
        first.chmod(0o640)
        original = metadata(first)
        plan = storage.Plan(self.state)
        plan.put(first, b"original", None)
        plan.put(second, None, b"new")
        publish = storage.publish_file

        def interrupt(src, dst, *, create_only):
            if dst == second:
                raise OSError("late write failure")
            if dst == first:
                raise KeyboardInterrupt()
            publish(src, dst, create_only=create_only)

        with contextlib.redirect_stdout(io.StringIO()):
            with patch.object(storage, "publish_file", interrupt), self.assertRaises(KeyboardInterrupt):
                plan.commit(False)
            self.assertFalse(first.exists())
            self.assertTrue((self.state / "pending").exists())
            storage.recover(self.state)
        self.assertEqual((first.read_bytes(), metadata(first)), (b"original", original))
        self.assertFalse(second.exists())
        self.assertFalse((self.state / "pending").exists())

    def test_interrupted_install_resumes_with_latest_metadata(self):
        target = self.claude / "settings.json"
        target.write_bytes(b"before")
        if os.geteuid() == 0:
            os.chown(target, 65534, 65533)
        target.chmod(0o640)
        plan = storage.Plan(self.state)
        plan.put(target, b"before", b"after")
        with contextlib.redirect_stdout(io.StringIO()):
            with patch.object(storage, "recover", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                plan.commit(False)
            if os.geteuid() == 0:
                os.chown(target, 65533, 65534)
            target.chmod(0o604)
            latest = metadata(target)
            storage.recover(self.state)
        self.assertEqual((target.read_bytes(), metadata(target)), (b"after", latest))
        self.assertFalse((self.state / "pending").exists())

    def test_concurrent_edit_during_staging_survives_failed_install(self):
        first = self.codex / "first"
        second = self.claude / "second"
        second.write_bytes(b"original")
        plan = storage.Plan(self.state)
        plan.put(first, None, b"installed")
        plan.put(second, b"original", b"installed")
        check_version = storage.check_version

        def edit_before_publication(path, expected):
            if path == second:
                second.write_bytes(b"personal change")
            check_version(path, expected)

        with contextlib.redirect_stdout(io.StringIO()):
            with patch.object(storage, "check_version", edit_before_publication), self.assertRaises(storage.Conflict):
                plan.commit(False)
        self.assertFalse(first.exists())
        self.assertEqual(second.read_bytes(), b"personal change")
        self.assertFalse((self.state / "pending").exists())

    def test_late_editor_save_survives_update_delete_and_rollback(self):
        path = self.codex / "settings.json"
        check = storage.check_version
        for after in (b"update", None):
            for rollback in (False, True):
                with self.subTest(after=after, rollback=rollback):
                    path.write_bytes(b"original")
                    plan = storage.Plan(self.state, home=self.home)
                    plan.put(path, b"original", after)
                    later = self.claude / "later"
                    if rollback:
                        plan.put(later, None, b"later")
                    fired = False

                    def race(target, expected):
                        nonlocal fired
                        check(target, expected)
                        if rollback and target == later:
                            raise storage.Conflict("force rollback")
                        if target != path or fired:
                            return
                        if rollback and not any(self.state.glob("backups/*/rollback")):
                            return
                        if rollback and after is None and expected is not None:
                            return
                        fired = True
                        editor = path.with_name("editor-save")
                        editor.write_bytes(b"personal")
                        os.replace(editor, path)

                    with contextlib.redirect_stdout(io.StringIO()), patch.object(storage, "check_version", race):
                        with self.assertRaises(storage.Conflict):
                            plan.commit(False)
                    self.assertTrue(fired)
                    self.assertEqual(path.read_bytes(), b"personal")
                    if (self.state / "pending").exists():
                        # The user's competing edit remains active until reconciliation.
                        if after is None:
                            path.unlink()
                        else:
                            path.write_bytes(after)
                        with contextlib.redirect_stdout(io.StringIO()):
                            storage.recover(self.state)
                    # Use independent journals for each forward/rollback scenario.
                    self.state = self.state.with_name(self.state.name + "-next")

    def test_in_place_edit_with_same_size_and_mtime_after_check_is_restored(self):
        path = self.codex / "settings"
        path.write_bytes(b"before")
        expected = path.stat()
        check = storage.check_version

        def race(target, version):
            check(target, version)
            target.write_bytes(b"editor")
            os.utime(target, ns=(expected.st_atime_ns, expected.st_mtime_ns))

        with patch.object(storage, "check_version", race), self.assertRaises(storage.Conflict):
            storage.atomic(path, b"updated", expected=expected)
        self.assertEqual(path.read_bytes(), b"editor")

    def test_second_save_at_restore_boundary_preserves_both_edits(self):
        path = self.codex / "decision.md"
        path.write_bytes(b"pending")
        expected = path.stat()
        native = storage.rename_with_flags
        saves = iter((b"first edit", b"second edit"))

        def race(temp, target, flags):
            self.assertEqual(flags, 2)
            editor = path.with_name("editor-save")
            editor.write_bytes(next(saves))
            os.replace(editor, target)
            native(temp, target, flags)

        with patch.object(storage, "rename_with_flags", race), self.assertRaises(storage.PreservedConflict) as err:
            storage.atomic(path, b"final decision", expected=expected)
        held, = self.codex.glob(".devbox-decision.md-*")
        self.assertIn(str(held), str(err.exception))
        self.assertEqual((path.read_bytes(), held.read_bytes()), (b"first edit", b"second edit"))


class UnsupportedRenameFlags(unittest.TestCase):
    # Docker Desktop's Windows bind mounts (drvfs over 9p) reject renameat2 flags with EINVAL.
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="toolkit rename ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

        class Libc:
            def renameat2(self, *args):
                return -1

        self.libc = patch.object(storage.ctypes, "CDLL", return_value=Libc())
        self.errno = patch.object(storage.ctypes, "get_errno", return_value=errno.EINVAL)
        self.libc.start()
        self.errno.start()
        self.addCleanup(self.libc.stop)
        self.addCleanup(self.errno.stop)

    def test_exchange_is_emulated(self):
        source, target = self.root / "staged", self.root / "decision.md"
        source.write_bytes(b"new")
        target.write_bytes(b"old")
        storage.rename_with_flags(source, target, storage.RENAME_EXCHANGE)
        self.assertEqual((target.read_bytes(), source.read_bytes()), (b"new", b"old"))
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["decision.md", "staged"])

    def test_noreplace_is_emulated(self):
        source, target = self.root / "staged", self.root / "state.json"
        source.write_bytes(b"new")
        storage.rename_with_flags(source, target, storage.RENAME_NOREPLACE)
        self.assertEqual(target.read_bytes(), b"new")
        self.assertFalse(source.exists())

    def test_noreplace_keeps_an_existing_target(self):
        source, target = self.root / "staged", self.root / "state.json"
        source.write_bytes(b"new")
        target.write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            storage.rename_with_flags(source, target, storage.RENAME_NOREPLACE)
        self.assertEqual((target.read_bytes(), source.read_bytes()), (b"old", b"new"))

    def test_other_errors_still_fail(self):
        self.errno.stop()
        with patch.object(storage.ctypes, "get_errno", return_value=errno.EACCES), self.assertRaises(PermissionError):
            storage.rename_with_flags(self.root / "a", self.root / "b", storage.RENAME_EXCHANGE)
        self.errno.start()
