"""update.sh against disposable git repositories: an update never throws away local work."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from deploy_fixture import compiler, make_source

UPDATE = Path(__file__).resolve().parents[1] / "update.sh"


@unittest.skipUnless(shutil.which("git"), "git is required")
class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {**os.environ, "HOME": str(self.root / "home"), "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_TERMINAL_PROMPT": "0",
                    "PATH": compiler(self.root / "tools"), "XDG_CONFIG_HOME": str(self.root / "config"),
                    "XDG_DATA_HOME": str(self.root / "data"), "XDG_BIN_HOME": str(self.root / "bin")}
        self.upstream = self.root / "upstream"
        self.git("init", "-q", "-b", "main", str(self.upstream))
        make_source(self.upstream)
        self.commit(self.upstream, "v1")
        self.dest = self.root / "opt" / "wallforge"
        self.dest.parent.mkdir()
        self.git("clone", "-q", str(self.upstream), str(self.dest))

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True, text=True).stdout

    def commit(self, repo, msg):
        self.git("add", "-A", cwd=repo)
        self.git("commit", "-qm", msg, cwd=repo)

    def release(self, text="v2\n"):
        (self.upstream / "wallforge/release.txt").write_text(text)
        self.commit(self.upstream, text.strip())

    def update(self):
        env = {**self.env, "WALLFORGE_REPO": self.upstream.as_uri(), "WALLFORGE_PREFIX": str(self.dest)}
        return subprocess.run(["bash", str(UPDATE)], env=env, capture_output=True, text=True, timeout=60)

    def backups(self):
        return sorted(p for p in self.dest.parent.iterdir() if p.name.startswith("wallforge.backup-"))

    def test_clean_install_is_staged_and_previous_tree_is_retained(self):
        self.release()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.dest / "wallforge/release.txt").read_text(), "v2\n")
        self.assertIn(f"Activated complete installation: {self.dest}", r.stdout)
        [backup] = self.backups()
        self.assertEqual((backup / "wallforge/release.txt").read_text(), "v1\n")

    def test_local_edit_is_kept_in_a_backup(self):
        (self.dest / "wallforge/release.txt").write_text("my fix\n")
        self.release()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.dest / "wallforge/release.txt").read_text(), "v2\n")
        [backup] = self.backups()
        self.assertEqual((backup / "wallforge/release.txt").read_text(), "my fix\n")
        self.assertIn(str(backup), r.stdout)

    def test_local_commit_is_kept_in_a_backup(self):
        (self.dest / "mine.txt").write_text("work\n")
        self.commit(self.dest, "local work")
        self.release()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        [backup] = self.backups()
        self.assertEqual((backup / "mine.txt").read_text(), "work\n")
        self.assertFalse((self.dest / "mine.txt").exists())

    def test_rewritten_upstream_without_local_work_is_replaced(self):
        self.git("commit", "-q", "--amend", "-m", "v1 rewritten", cwd=self.upstream)  # e.g. a force-push
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        metadata = json.loads((self.dest / ".wallforge-install.json").read_text())
        self.assertEqual(metadata["source"]["commit"], self.git("rev-parse", "HEAD", cwd=self.upstream).strip())
        # The old commit is no longer upstream, so it cannot be proven safe: the copy is kept rather than guessed about.
        [backup] = self.backups()
        self.assertEqual(self.git("log", "-1", "--format=%s", cwd=backup).strip(), "v1")

    def block_fast_forward(self):
        """An untracked file at a path the release adds: the merge refuses, the tracked tree stays clean."""
        (self.upstream / "new.txt").write_text("upstream\n")
        self.commit(self.upstream, "adds new.txt")
        (self.dest / "new.txt").write_text("mine, untracked\n")

    def test_commit_on_another_branch_is_kept(self):
        self.git("switch", "-q", "-c", "topic", cwd=self.dest)
        (self.dest / "topic.txt").write_text("work\n")
        self.commit(self.dest, "topic work")
        self.git("switch", "-q", "main", cwd=self.dest)
        self.block_fast_forward()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        [backup] = self.backups()
        self.assertIn("topic work", self.git("log", "topic", "--format=%s", cwd=backup))

    def test_commit_kept_only_by_a_tag_is_kept(self):
        (self.dest / "tagged.txt").write_text("work\n")
        self.commit(self.dest, "tagged work")
        self.git("tag", "my-work", cwd=self.dest)
        self.git("reset", "-q", "--hard", "HEAD~1", cwd=self.dest)
        self.block_fast_forward()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        [backup] = self.backups()
        self.assertIn("tagged work", self.git("log", "my-work", "-1", "--format=%s", cwd=backup))

    def test_upstream_tag_does_not_allow_deleting_untracked_collision(self):
        self.git("tag", "v1", cwd=self.dest)  # a tag on a commit that is upstream
        self.block_fast_forward()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        [backup] = self.backups()
        self.assertEqual((backup / "new.txt").read_bytes(), b"mine, untracked\n")

    def test_fallback_retains_ignored_files_as_well(self):
        (self.dest / ".git" / "info" / "exclude").write_text("private-cache/\n")
        cache = self.dest / "private-cache" / "original.bin"
        cache.parent.mkdir()
        cache.write_bytes(b"\x00\xffrecover me")
        self.block_fast_forward()
        result = self.update()
        self.assertEqual(result.returncode, 0, result.stderr)
        [backup] = self.backups()
        self.assertEqual((backup / "private-cache" / "original.bin").read_bytes(), b"\x00\xffrecover me")

    def test_unreadable_index_keeps_the_backup(self):
        self.block_fast_forward()
        (self.dest / ".git" / "index").write_bytes(b"not an index")
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.backups()), 1)

    def test_edit_hidden_by_index_flags_is_kept(self):
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag):
                self.setUp()
                (self.dest / "wallforge/release.txt").write_text("hidden edit\n")
                self.git("update-index", flag, "wallforge/release.txt", cwd=self.dest)
                self.assertEqual(self.git("status", "--porcelain", cwd=self.dest), "")  # status cannot see it
                self.block_fast_forward()
                self.assertEqual(self.update().returncode, 0)
                [backup] = self.backups()
                self.assertEqual((backup / "wallforge/release.txt").read_text(), "hidden edit\n")

    def test_stash_is_kept(self):
        (self.dest / "wallforge/release.txt").write_text("stashed\n")
        self.git("stash", "-q", cwd=self.dest)
        self.block_fast_forward()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        [backup] = self.backups()
        self.assertTrue(self.git("stash", "list", cwd=backup).strip())

    def test_failed_fetch_keeps_the_backup(self):
        (self.dest / "mine.txt").write_text("work\n")
        self.commit(self.dest, "local work")
        (self.dest / ".git" / "FETCH_HEAD").mkdir()  # fetch cannot record what it fetched
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        [backup] = self.backups()
        self.assertTrue((backup / "mine.txt").is_file())

    def test_prefix_with_trailing_slash(self):
        (self.dest / "wallforge/release.txt").write_text("my fix\n")
        self.release()
        env = {**self.env, "WALLFORGE_REPO": self.upstream.as_uri(), "WALLFORGE_PREFIX": f"{self.dest}/"}
        r = subprocess.run(["bash", str(UPDATE)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.dest / "wallforge/release.txt").read_text(), "v2\n")
        self.assertEqual(len(self.backups()), 1)

    def test_two_fallbacks_in_the_same_second_get_separate_backups(self):
        for text in ("first\n", "second\n"):
            (self.dest / "wallforge/release.txt").write_text(text)
            self.release(f"{text.strip()} release\n")
            self.assertEqual(self.update().returncode, 0)
        self.assertEqual(sorted((b / "wallforge/release.txt").read_text() for b in self.backups()), ["first\n", "second\n"])

    def test_unreachable_upstream_leaves_the_install_alone(self):
        (self.dest / "wallforge/release.txt").write_text("my fix\n")
        env = {**self.env, "WALLFORGE_REPO": (self.root / "missing").as_uri(), "WALLFORGE_PREFIX": str(self.dest)}
        r = subprocess.run(["bash", str(UPDATE)], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.dest / "wallforge/release.txt").read_text(), "my fix\n")
        self.assertEqual(self.backups(), [])


    def test_failed_build_never_changes_live_git_head_or_origin(self):
        old_head = self.git("rev-parse", "HEAD", cwd=self.dest)
        old_origin = self.git("remote", "get-url", "origin", cwd=self.dest)
        self.release()
        self.env["FAKE_BUILD_FAIL"] = "1"
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.dest), old_head)
        self.assertEqual(self.git("remote", "get-url", "origin", cwd=self.dest), old_origin)
        self.assertEqual((self.dest / "wallforge/release.txt").read_text(), "v1\n")

    def test_downloaded_legacy_installer_is_refused(self):
        (self.upstream / "wallforge/deploy.py").unlink()
        self.commit(self.upstream, "legacy revision")
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not support staged installation", result.stderr)
        self.assertEqual(self.backups(), [])


if __name__ == "__main__":
    unittest.main()
