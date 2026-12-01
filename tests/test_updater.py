"""In-app update checks and staging against disposable local Git repositories."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy_fixture import compiler, make_source

from wallforge import deploy, updater


@unittest.skipUnless(shutil.which("git"), "git required")
class UpdaterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = make_source(self.root / "upstream")
        self.prefix = self.root / "opt/wallforge"
        patch = mock.patch.dict(os.environ, {"HOME": str(self.root / "home"), "PATH": compiler(self.root / "tools"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid", "FAKE_BUILD_FAIL": "0", "FAKE_PROBE_FAIL": "0"})
        patch.start()
        self.addCleanup(patch.stop)
        self.git("init", "-q", "-b", "main")
        self.old = self.commit("first")
        deploy.install(self.source, self.prefix)
        for name, value in (("ROOT", self.prefix), ("REPO", self.source.as_uri())):
            patch = mock.patch.object(updater, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.source), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def release(self):
        (self.source / "wallforge/release.txt").write_text("v2\n")
        return self.commit("second")

    def test_managed_source_install_is_updatable_with_known_revision(self):
        self.assertEqual(updater.kind(), "managed")
        self.assertEqual(updater.current_commit(), self.old)
        self.assertFalse(updater.check()["available"])
        latest = self.release()
        self.assertTrue(updater.check()["available"])
        self.assertIn(latest[:12], updater.update())
        self.assertEqual(updater.current_commit(), latest)
        self.assertFalse(updater.check()["available"])

    def test_build_failure_preserves_old_app_renderer_and_metadata(self):
        self.release()
        before = deploy.installation_state(self.prefix)
        with mock.patch.dict(os.environ, {"FAKE_BUILD_FAIL": "1"}), self.assertRaisesRegex(RuntimeError, "compiler failure"):
            updater.update()
        self.assertEqual(deploy.installation_state(self.prefix), before)
        self.assertEqual(updater.current_commit(), self.old)

    def test_modified_sources_have_unknown_status_and_are_not_overwritten(self):
        self.release()
        (self.prefix / "wallforge/config.py").write_text("USER_CHANGE = True\n")
        self.assertIsNone(updater.check()["available"])
        with self.assertRaisesRegex(RuntimeError, "Local changes"):
            updater.update()
        self.assertIn("USER_CHANGE", (self.prefix / "wallforge/config.py").read_text())

    def test_update_rejects_snapshot_changing_during_eligibility_check(self):
        baseline = deploy.installation_state(self.prefix)
        changed = {**baseline, "git_branch": "topic"}
        with mock.patch.object(deploy, "installation_state", side_effect=[baseline, changed]), \
                self.assertRaisesRegex(RuntimeError, "changed during update eligibility"):
            updater.update()
        self.assertEqual(updater.current_commit(), self.old)

    def test_unknown_revision_is_not_reported_as_up_to_date(self):
        with mock.patch.object(updater, "current_commit", return_value=None):
            self.assertIsNone(updater.check()["available"])

    def test_local_only_commits_are_not_replaced_by_auto_update(self):
        self.git("checkout", "-qb", "local")
        (self.source / "wallforge/release.txt").write_text("local work\n")
        local = self.commit("local work")
        deploy.install(self.source, self.prefix)
        self.git("checkout", "-q", "main")
        self.release()
        with self.assertRaisesRegex(RuntimeError, "not an ancestor"):
            updater.update()
        self.assertEqual(updater.current_commit(), local)

    def test_web_only_updates_remain_web_only_without_building(self):
        deploy.install(self.source, self.prefix, mode="web-only")
        latest = self.release()
        with mock.patch.dict(os.environ, {"FAKE_BUILD_FAIL": "1"}):
            updater.update()
        self.assertEqual(updater.current_commit(), latest)
        self.assertFalse((self.prefix / deploy.RENDERER).exists())

    def test_managed_renderer_is_never_rebuilt_in_place(self):
        (self.prefix / deploy.RENDERER).unlink()
        with mock.patch.object(deploy, "_run") as run:
            self.assertFalse(updater.ensure_render())
        run.assert_not_called()
        self.assertIn("reinstall", updater.BUILD_ERROR)

    def test_web_only_does_not_trigger_an_automatic_build(self):
        deploy.install(self.source, self.prefix, mode="web-only")
        with mock.patch.object(deploy, "_run") as run:
            self.assertFalse(updater.ensure_render())
        run.assert_not_called()

    def test_unknown_remote_revision_is_an_error(self):
        with mock.patch.object(updater, "_git", return_value=""), self.assertRaisesRegex(RuntimeError, "valid main revision"):
            updater.latest_commit()

    def test_restart_uses_active_install_not_old_working_directory(self):
        with mock.patch.object(updater.os, "chdir") as cd, mock.patch.object(updater.os, "execv") as execute:
            updater.restart()
        cd.assert_called_once_with(self.prefix)
        execute.assert_called_once()

    def test_edit_during_build_is_detected_before_activation(self):
        self.release()
        original = deploy._build
        def build(*args):
            result = original(*args)
            (self.prefix / "wallforge/config.py").write_text("LATE_EDIT = True\n")
            return result
        with mock.patch.object(deploy, "_build", side_effect=build), self.assertRaisesRegex(RuntimeError, "changed while"):
            updater.update()
        self.assertIn("LATE_EDIT", (self.prefix / "wallforge/config.py").read_text())
        self.assertEqual((self.prefix / "wallforge/release.txt").read_text(), "v1\n")

    def test_invalid_manifest_disables_automatic_build_and_update(self):
        (self.prefix / deploy.MANIFEST).write_text("[]")
        self.assertIsNone(updater.current_commit())
        self.assertEqual(updater.kind(), "other")
        with mock.patch.object(deploy, "_run") as run:
            self.assertFalse(updater.ensure_render())
        run.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "Not an updatable"):
            updater.update()
