"""Staged installs on real temporary filesystems, with a fake native compiler."""
import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from deploy_fixture import compiler, make_source

from wallforge import deploy


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = make_source(self.root / "source")
        self.prefix = self.root / "opt/wallforge"
        self.env = {"HOME": str(self.root / "home"), "PATH": compiler(self.root / "tools"),
                    "XDG_CONFIG_HOME": str(self.root / "config"), "XDG_DATA_HOME": str(self.root / "data"),
                    "XDG_BIN_HOME": str(self.root / "bin"), "FAKE_BUILD_FAIL": "0", "FAKE_PROBE_FAIL": "0"}
        patch = mock.patch.dict(os.environ, self.env)
        patch.start()
        self.addCleanup(patch.stop)

    def install(self, **kwargs):
        return deploy.install(self.source, self.prefix, **kwargs)

    def snapshot(self, root=None):
        root = root or self.prefix
        return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mode) for p in root.rglob("*") if p.is_file()}

    def baseline(self):
        self.install()
        (self.prefix / "notes.txt").write_bytes(b"\x00\xffuntracked work")
        (self.source / "wallforge/release.txt").write_text("v2\n")
        return self.snapshot()

    def test_fresh_install_records_both_source_and_binary_identity(self):
        result = self.install()
        self.assertIsNone(result["backup"])
        meta = deploy.metadata(self.prefix)
        self.assertEqual(meta["files"], deploy.payload(self.prefix))
        self.assertEqual(meta["source"]["sha256"], deploy.tree_digest(meta["files"]))
        self.assertEqual(meta["renderer"]["binary_sha256"], deploy.digest(self.prefix / deploy.RENDERER))
        self.assertEqual(meta["renderer"]["source_sha256"], deploy.tree_digest(meta["files"], "render/"))
        self.assertIsNone(meta["source"]["commit"])
        self.assertTrue((self.prefix / "update.sh").is_file())
        self.assertFalse((self.prefix / ".git").exists())

    def test_complete_old_install_is_retained_on_every_update(self):
        before = self.baseline()
        original_inode = deploy._identity(self.prefix)
        result = self.install()
        backup = Path(result["backup"])
        self.assertEqual(self.snapshot(backup), before)
        self.assertEqual(deploy._identity(backup), original_inode)
        self.assertEqual((self.prefix / "wallforge/release.txt").read_text(), "v2\n")
        self.assertFalse((self.prefix / "notes.txt").exists())
        self.assertNotEqual(deploy._identity(self.prefix), original_inode)

    def test_build_failure_preserves_every_byte_and_directory_identity(self):
        before = self.baseline()
        inode = deploy._identity(self.prefix)
        with mock.patch.dict(os.environ, {"FAKE_BUILD_FAIL": "1"}), self.assertRaisesRegex(RuntimeError, "compiler failure"):
            self.install()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(deploy._identity(self.prefix), inode)
        self.assertEqual(list(self.prefix.parent.glob("wallforge.backup-*")), [])

    def test_invalid_python_never_reaches_activation(self):
        before = self.baseline()
        (self.source / "wallforge/config.py").write_text("def broken(:\n")
        with self.assertRaises(RuntimeError):
            self.install()
        self.assertEqual(self.snapshot(), before)

    def test_failed_light_import_never_reaches_activation(self):
        before = self.baseline()
        (self.source / "wallforge/config.py").write_text("raise RuntimeError('bad import')\n")
        with self.assertRaisesRegex(RuntimeError, "bad import"):
            self.install()
        self.assertEqual(self.snapshot(), before)

    def test_renderer_probe_failure_preserves_old(self):
        before = self.baseline()
        with mock.patch.dict(os.environ, {"FAKE_PROBE_FAIL": "1"}), self.assertRaises(RuntimeError):
            self.install()
        self.assertEqual(self.snapshot(), before)

    def test_unreadable_source_subtree_fails_before_activation(self):
        self.baseline()
        old = self.snapshot()

        def unreadable(_root, **kwargs):
            kwargs["onerror"](PermissionError("source tree unreadable"))
            raise AssertionError("walk returned after permission failure")

        with mock.patch.object(deploy.os, "walk", side_effect=unreadable):
            with self.assertRaisesRegex(PermissionError, "source tree unreadable"):
                self.install(mode="web-only")
        self.assertEqual(self.snapshot(), old)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO requires Unix")
    def test_fifo_manifest_is_rejected_without_blocking(self):
        self.install(mode="web-only")
        manifest = self.prefix / deploy.MANIFEST
        manifest.unlink()
        os.mkfifo(manifest)
        self.assertIsNone(deploy.metadata(self.prefix))
        with self.assertRaisesRegex(RuntimeError, "manifest is unreadable"):
            deploy.validate(self.prefix)

    def test_installer_rejects_python_310_before_mutating_install(self):
        shim = self.root / "shim"
        shim.mkdir()
        python = shim / "python3"
        python.write_text("#!/bin/sh\nexit 1\n")
        python.chmod(0o755)
        result = subprocess.run(["bash", str(self.source / "install.sh"), "--prefix", str(self.prefix)],
                                env={**self.env, "PATH": str(shim) + os.pathsep + self.env["PATH"]},
                                capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Python 3.11 or newer", result.stderr)
        self.assertFalse(self.prefix.exists())

    def test_no_cargo_is_an_error_not_a_mixed_install(self):
        before = self.baseline()
        with mock.patch.object(deploy.shutil, "which", return_value=None), self.assertRaisesRegex(RuntimeError, "cargo is required"):
            self.install()
        self.assertEqual(self.snapshot(), before)

    def test_web_only_is_explicit_and_has_no_renderer(self):
        self.install(mode="web-only")
        self.assertEqual(deploy.metadata(self.prefix)["renderer"]["mode"], "web-only")
        self.assertFalse((self.prefix / deploy.RENDERER).exists())

    def test_no_build_without_attested_binary_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "--no-build requires"):
            self.install(mode="reuse")
        self.assertFalse(self.prefix.exists())

    def test_no_build_reuses_matching_binary_for_python_only_changes(self):
        self.baseline()
        binary = (self.prefix / deploy.RENDERER).read_bytes()
        with mock.patch.dict(os.environ, {"FAKE_BUILD_FAIL": "1"}):
            self.install(mode="reuse")
        self.assertEqual((self.prefix / deploy.RENDERER).read_bytes(), binary)
        self.assertEqual((self.prefix / "wallforge/release.txt").read_text(), "v2\n")

    def test_no_build_rejects_changed_rust_sources(self):
        before = self.baseline()
        (self.source / "render/src/main.rs").write_text("fn changed() {}\n")
        with self.assertRaisesRegex(RuntimeError, "--no-build requires"):
            self.install(mode="reuse")
        self.assertEqual(self.snapshot(), before)

    def test_no_build_rejects_corrupted_installed_binary(self):
        self.baseline()
        (self.prefix / deploy.RENDERER).write_text("modified executable")
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "--no-build requires"):
            self.install(mode="reuse")
        self.assertEqual(self.snapshot(), before)

    def test_unsupported_atomic_exchange_never_uses_two_renames(self):
        before = self.baseline()
        with mock.patch.object(deploy, "_rename", side_effect=OSError(errno.EOPNOTSUPP, "unsupported")) as rename:
            with self.assertRaisesRegex(RuntimeError, "previous installation restored"):
                self.install()
        rename.assert_called_once()
        self.assertEqual(self.snapshot(), before)

    def test_post_activation_validation_failure_rolls_back(self):
        before = self.baseline()
        real = deploy.validate
        def check(root):
            if root == self.prefix:
                raise RuntimeError("post-activation failure")
            real(root)
        with mock.patch.object(deploy, "validate", side_effect=check), self.assertRaisesRegex(RuntimeError, "previous installation restored"):
            self.install()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(json.loads(deploy._journal(self.prefix).read_text())["state"], "recovered")

    def test_manual_rollback_preserves_the_replaced_candidate(self):
        before = self.baseline()
        result = self.install()
        candidate = self.snapshot()
        deploy.rollback(self.prefix, Path(result["backup"]))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot(Path(result["backup"])), candidate)

    def test_corrupted_backup_is_not_activated(self):
        self.baseline()
        result = self.install()
        before = self.snapshot()
        backup = Path(result["backup"])
        (backup / "wallforge/config.py").write_text("tampered")
        with self.assertRaisesRegex(RuntimeError, "differs from its manifest"):
            deploy.rollback(self.prefix, backup)
        self.assertEqual(self.snapshot(), before)

    def test_existing_install_can_stage_itself_through_a_symlink(self):
        self.install()
        alias = self.root / "alias"
        alias.symlink_to(self.prefix, target_is_directory=True)
        result = deploy.install(alias, alias, mode="reuse")
        self.assertEqual(result["prefix"], str(self.prefix))
        self.assertTrue(alias.is_symlink())
        deploy.validate(self.prefix)

    def test_unrelated_prefix_is_never_replaced(self):
        self.prefix.mkdir(parents=True)
        (self.prefix / "important.txt").write_text("mine")
        with self.assertRaisesRegex(RuntimeError, "Not a WallForge"):
            self.install()
        self.assertEqual((self.prefix / "important.txt").read_text(), "mine")

    def test_source_symlink_is_rejected_without_following_it(self):
        (self.source / "wallforge/external").symlink_to(self.root)
        with self.assertRaisesRegex(RuntimeError, "symlinks"):
            self.install()
        self.assertFalse(self.prefix.exists())

    def test_competing_installation_is_rejected(self):
        self.prefix.parent.mkdir(parents=True)
        with deploy.installation_lock(self.prefix):
            result = subprocess.run([sys.executable, str(self.source / "wallforge/deploy.py"), "--source", str(self.source),
                                     "--prefix", str(self.prefix), "--web-only", "--no-desktop"],
                                    capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already in progress", result.stderr)
        self.assertFalse(self.prefix.exists())

    def test_process_killed_after_exchange_recovers_old_install(self):
        before = self.baseline()
        marker = self.root / "after-swap"
        script = '''import sys,time
from pathlib import Path
from wallforge import deploy
source,prefix,marker = map(Path,sys.argv[1:])
original=deploy.validate
def check(root):
    if root == prefix:
        marker.touch()
        time.sleep(60)
    original(root)
deploy.validate=check
deploy.install(source,prefix)
'''
        process = subprocess.Popen([sys.executable, "-c", script, str(self.source), str(self.prefix), str(marker)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 15
            while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            process.kill()
            process.wait(timeout=5)
            self.assertTrue(deploy.recover(self.prefix))
            self.assertEqual(self.snapshot(), before)
            self.assertFalse(deploy.recover(self.prefix))
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

    def test_recovery_refuses_changed_paths(self):
        self.baseline()
        other = self.prefix.with_name("wallforge.backup-test")
        other.mkdir()
        deploy._json(deploy._journal(self.prefix), {"state": "prepared", "other": str(other),
                     "before": [1, 2], "candidate": deploy._identity(other)})
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "changed outside"):
            deploy.recover(self.prefix)
        self.assertEqual(self.snapshot(), before)

    def test_fresh_install_post_activation_failure_returns_to_absent(self):
        real = deploy.validate
        with mock.patch.object(deploy, "validate", side_effect=lambda root: real(root) if root != self.prefix else
                               (_ for _ in ()).throw(RuntimeError("failure"))):
            with self.assertRaisesRegex(RuntimeError, "previous installation restored"):
                self.install()
        self.assertFalse(self.prefix.exists())

    def test_shell_entrypoint_installs_desktop_files_after_success(self):
        result = subprocess.run(["bash", str(self.source / "install.sh"), "--prefix", str(self.prefix)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "bin/wallforge").resolve(), self.prefix / "wallforge.sh")
        self.assertIn(f'Exec="{self.prefix}/wallforge.sh"',
                      (self.root / "data/applications/dev.wallforge.Wallforge.desktop").read_text())

    def test_build_failure_never_touches_desktop_integration(self):
        with mock.patch.dict(os.environ, {"FAKE_BUILD_FAIL": "1"}):
            result = subprocess.run(["bash", str(self.source / "install.sh"), "--prefix", str(self.prefix)],
                                    capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "bin").exists())
        self.assertFalse((self.root / "data").exists())

    @unittest.skipUnless(shutil.which("git"), "git required")
    def test_git_identity_detects_edits_hidden_by_index_flags(self):
        def git(*args):
            return subprocess.run(["git", "-C", str(self.source), *args], check=True, capture_output=True, text=True).stdout
        git("init", "-q")
        git("add", "-A")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
        head = git("rev-parse", "HEAD").strip()
        self.install()
        self.assertEqual(deploy.metadata(self.prefix)["source"]["commit"], head)
        git("update-index", "--assume-unchanged", "wallforge/config.py")
        (self.source / "wallforge/config.py").write_text("LOCAL_CHANGE = True\n")
        self.assertEqual(git("status", "--porcelain"), "")
        self.install()
        source = deploy.metadata(self.prefix)["source"]
        self.assertIsNone(source["commit"])
        self.assertEqual(source["base_commit"], head)
        self.assertTrue(source["dirty"])

    def test_journal_failure_after_its_commit_write_still_restores_old(self):
        before = self.baseline()
        original = deploy._json
        def write(path, value):
            original(path, value)
            if path == deploy._journal(self.prefix) and value.get("state") == "committed":
                raise OSError("simulated journal fsync failure")
        with mock.patch.object(deploy, "_json", side_effect=write), self.assertRaisesRegex(RuntimeError, "previous installation restored"):
            self.install()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(json.loads(deploy._journal(self.prefix).read_text())["state"], "recovered")

    def test_unreadable_journal_fails_closed(self):
        self.baseline()
        before = self.snapshot()
        deploy._journal(self.prefix).write_text("[]")
        with self.assertRaisesRegex(RuntimeError, "Unreadable transaction journal"):
            self.install()
        self.assertEqual(self.snapshot(), before)

    def test_snapshot_reader_sees_only_complete_old_or_new_pairs(self):
        import threading
        self.baseline()
        results, errors = set(), []
        done = threading.Event()
        old_seen, new_seen = threading.Event(), threading.Event()
        def reader():
            while not done.is_set():
                try:
                    fd = os.open(self.prefix, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        source = os.open("wallforge/release.txt", os.O_RDONLY, dir_fd=fd)
                        binary = os.open(deploy.RENDERER, os.O_RDONLY, dir_fd=fd)
                        with os.fdopen(source) as a, os.fdopen(binary) as b:
                            pair = (a.read().strip(), b.read().split("Native fixture version: ")[1][0])
                            results.add(pair)
                            if pair == ("v1", "1"):
                                old_seen.set()
                            if pair == ("v2", "2"):
                                new_seen.set()
                    finally:
                        os.close(fd)
                except Exception as error:
                    errors.append(error)
                done.wait(0.001)
        worker = threading.Thread(target=reader)
        worker.start()
        try:
            self.assertTrue(old_seen.wait(5), "reader did not see the old generation")
            with mock.patch.dict(os.environ, {"FAKE_RENDER_VERSION": "2"}):
                self.install()
            self.assertTrue(new_seen.wait(5), "reader did not see the new generation")
        finally:
            done.set()
            worker.join(timeout=5)
        self.assertFalse(errors, errors)
        self.assertEqual(results, {("v1", "1"), ("v2", "2")})

    def test_old_unsafe_source_revision_is_not_installed(self):
        before = self.baseline()
        (self.source / "wallforge/deploy.py").unlink()
        with self.assertRaisesRegex(RuntimeError, "does not support staged"):
            self.install()
        self.assertEqual(self.snapshot(), before)

    def test_desktop_failure_is_reported_as_post_activation_not_build_failure(self):
        with mock.patch.object(deploy, "desktop_files", side_effect=OSError("desktop is read-only")):
            code = deploy.main(["--source", str(self.source), "--prefix", str(self.prefix)])
        self.assertEqual(code, 3)
        deploy.validate(self.prefix)

    def test_managed_renderer_ignores_invalid_external_override(self):
        from wallforge import paths
        self.install()
        with mock.patch.object(paths, "__file__", str(self.prefix / "wallforge/paths.py")), \
                mock.patch.object(paths.shutil, "which", return_value="/usr/bin/foreign-renderer") as which:
            self.assertEqual(paths.find_render("/nonexistent/override"), self.prefix / deploy.RENDERER)
        which.assert_not_called()

    def test_managed_web_only_does_not_fall_back_to_system_renderer(self):
        from wallforge import paths
        self.install(mode="web-only")
        with mock.patch.object(paths, "__file__", str(self.prefix / "wallforge/paths.py")), \
                mock.patch.object(paths.shutil, "which", return_value="/usr/bin/foreign-renderer") as which:
            self.assertIsNone(paths.find_render())
        which.assert_not_called()

    def test_doctor_reports_manifest_pair_and_corrupt_renderer(self):
        from wallforge import doctor
        self.install()
        status, detail = doctor._installation(self.prefix)
        self.assertEqual(status, doctor.WARN)  # fixture source has no Git revision
        self.assertIn("hashes recorded", detail)
        (self.prefix / deploy.RENDERER).write_bytes(b"not the built renderer")
        status, detail = doctor._installation(self.prefix)
        self.assertEqual(status, doctor.BAD)
        self.assertIn("renderer missing or modified", detail)

    def test_invalid_manifest_never_bypasses_identity_validation(self):
        self.install()
        (self.prefix / deploy.MANIFEST).write_text("not json")
        with self.assertRaisesRegex(RuntimeError, "manifest is unreadable"):
            deploy.validate(self.prefix)

    def test_manifest_change_after_exchange_rolls_back(self):
        before = self.baseline()
        original = deploy._rename
        tampered = False
        def rename(source, destination, exchange=False):
            nonlocal tampered
            original(source, destination, exchange)
            if exchange and not tampered:
                tampered = True
                (destination / deploy.MANIFEST).write_text("{}")
        with mock.patch.object(deploy, "_rename", side_effect=rename), self.assertRaisesRegex(RuntimeError, "previous installation restored"):
            self.install()
        self.assertEqual(self.snapshot(), before)
