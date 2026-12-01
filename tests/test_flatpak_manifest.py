"""Static release-safety assertions for the Flatpak recipe without SDK access."""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROOT_MANIFEST = ROOT / "packaging/flatpak/dev.wallforge.Wallforge.json"


class FlatpakManifestTests(unittest.TestCase):
    def test_app_and_renderer_are_built_from_sources_with_offline_cargo(self):
        x = json.loads(ROOT_MANIFEST.read_text())
        self.assertEqual(x["app-id"], "dev.wallforge.Wallforge")
        self.assertEqual(x["runtime"], "org.gnome.Platform")
        self.assertEqual(x["runtime-version"], "51")
        self.assertEqual(x["modules"][0]["name"], "gtk4-layer-shell")
        self.assertEqual(x["modules"][1:3], [
            "python3-pybind11.json", "python3-wallforge-deps.json",
        ])
        module = x["modules"][-1]
        cmds = module["build-commands"]
        self.assertTrue(any("cargo build --release --offline --locked" in c for c in cmds))
        self.assertTrue(any("install -Dm755 render/target/release/wallforge-render" in c for c in cmds))
        self.assertTrue(any("cp -a wallforge " in c for c in cmds))
        self.assertEqual(module["sources"][1], "cargo-sources.json")
        self.assertEqual(module["build-options"]["env"]["CARGO_NET_OFFLINE"], "true")
        self.assertIn("llvm22", module["build-options"]["build-args"][0])

    def test_no_unbounded_host_home_or_privileged_wayland_bypass(self):
        grants = json.loads(ROOT_MANIFEST.read_text())["finish-args"]
        self.assertIn("--socket=wayland", grants)
        self.assertIn("--device=dri", grants)
        self.assertIn("--filesystem=xdg-data/Steam/steamapps/workshop/content/431960:ro", grants)
        self.assertIn("--filesystem=xdg-data/Steam/steamapps/common/wallpaper_engine/assets:ro", grants)
        self.assertNotIn("--filesystem=xdg-data/Steam:ro", grants)
        self.assertNotIn("--filesystem=~/.steam:ro", grants)
        self.assertNotIn("--filesystem=home", grants)
        self.assertNotIn("--filesystem=host", grants)
        self.assertNotIn("--socket=inherit-wayland-socket", grants)
        self.assertFalse(any(x.startswith("--system-talk-name=") for x in grants))

    def test_all_dependency_archives_have_digest_pin(self):
        for file in ("cargo-sources.json", "python3-pybind11.json", "python3-wallforge-deps.json"):
            path = ROOT_MANIFEST.parent / file
            x = json.loads(path.read_text())

            def visit(node):
                if isinstance(node, dict):
                    if node.get("url"):
                        self.assertEqual(len(node["sha256"]), 64, f"{file}: {node['url']}")
                    for value in node.values():
                        visit(value)
                elif isinstance(node, list):
                    for item in node:
                        visit(item)

            visit(x)


if __name__ == "__main__":
    unittest.main()
