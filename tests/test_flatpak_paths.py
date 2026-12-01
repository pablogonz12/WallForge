"""Discover host Steam data even when a Flatpak has a private XDG data home."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wallforge import paths


class FlatpakSteamPathsTests(unittest.TestCase):
    def test_host_steam_root_remains_discoverable(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            root = home / ".local/share/Steam"
            (root / "steamapps/workshop/content/431960").mkdir(parents=True)
            sandbox_data = home / ".var/app/dev.wallforge.Wallforge/data"
            sandbox_data.mkdir(parents=True)
            with mock.patch.object(paths, "HOME", home), \
                 mock.patch.object(paths, "DATA", sandbox_data), \
                 mock.patch.dict("os.environ", {"WALLFORGE_STEAM": ""}):
                self.assertEqual(paths.steam_roots(), [root.resolve()])
                self.assertEqual(paths.workshop_dirs(),
                                 [root / "steamapps/workshop/content/431960"])

    def test_sandbox_data_and_host_duplicates_deduplicated(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            root = home / ".local/share/Steam"
            (root / "steamapps").mkdir(parents=True)
            sandbox_data = home / ".var/app/dev.wallforge.Wallforge/data"
            sandbox_data.mkdir(parents=True)
            (sandbox_data / "Steam").symlink_to(root, target_is_directory=True)
            with mock.patch.object(paths, "HOME", home), \
                 mock.patch.object(paths, "DATA", sandbox_data), \
                 mock.patch.dict("os.environ", {"WALLFORGE_STEAM": str(root)}):
                self.assertEqual(paths.steam_roots(), [root.resolve()])


if __name__ == "__main__":
    unittest.main()
