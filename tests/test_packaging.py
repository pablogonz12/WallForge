"""Execute the workflow's tag resolution against a disposable repository."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("git"), "git is required")
class ReleaseSourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = {**os.environ, "HOME": str(self.root), "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
                    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
                    "GITHUB_WORKSPACE": str(self.root), "GITHUB_OUTPUT": str(self.root / "output")}
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-qm", "release", "--allow-empty")
        self.release = self.git("rev-parse", "HEAD").strip()
        self.git("tag", "-a", "v1.2.3", "-m", "release")
        self.git("commit", "-qm", "unreleased", "--allow-empty")
        text = (ROOT / ".github/workflows/arch-repo.yml").read_text()
        step = text.split("      - name: Work out the version\n", 1)[1].split("      - name:", 1)[0]
        self.script = "\n".join(line[10:] for line in step.split("        run: |\n", 1)[1].splitlines())

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True, text=True, capture_output=True).stdout

    def resolve(self, tag):
        return subprocess.run(["bash", "-c", self.script], cwd=self.root,
                              env={**self.env, "REQUESTED_TAG": tag}, text=True, capture_output=True)

    def test_manual_tag_checks_out_its_exact_commit(self):
        result = self.resolve("v1.2.3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.release)
        self.assertIn("ver=1.2.3", (self.root / "output").read_text())

    def test_default_tag_also_checks_out_release_not_workflow_tip(self):
        result = self.resolve("")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.release)

    def test_invalid_or_missing_tag_fails_without_checking_out_other_source(self):
        before = self.git("rev-parse", "HEAD")
        for tag in ("v9.9.9", "--help", "v1.2.3;touch INJECTED", "$(touch INJECTED)"):
            with self.subTest(tag=tag):
                self.assertNotEqual(self.resolve(tag).returncode, 0)
                self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertFalse((self.root / "INJECTED").exists())
