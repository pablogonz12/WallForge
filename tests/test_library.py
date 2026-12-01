"""Library scan with malformed project.json files (no GTK, no Steam)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wallforge import library, paths


class MalformedProjectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "workshop"
        self.root.mkdir()
        for name, value in (("workshop_dirs", [self.root]), ("we_dirs", [])):
            p = mock.patch.object(paths, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {"WALLFORGE_LIBRARY": str(Path(tmp.name) / "lib")})
        p.start()
        self.addCleanup(p.stop)

    def project(self, name, data):
        d = self.root / name
        d.mkdir()
        (d / "project.json").write_text(json.dumps(data))
        return d

    def test_one_bad_project_does_not_hide_the_rest(self):
        self.project("100", {"type": "video", "file": "a.mp4", "title": "Good"})
        bad = [
            {"type": 5, "title": "numeric type"},
            {"type": "video", "tags": "anime", "title": "string tags"},
            {"type": "video", "tags": 7, "title": "numeric tags"},
            {"type": "video", "preview": 3, "title": "numeric preview"},
            {"type": "video", "preview": "../../outside.jpg", "title": "escaping preview"},
            {"type": "scene", "preset": [1, 2], "title": "list preset"},
            {"type": "scene", "general": ["not", "a", "dict"], "title": "list general"},
            {"type": "scene", "general": {"properties": {"p": "not a dict"}}, "title": "bad property"},
            {"type": "video", "title": ["list", "title"]},
            {"type": "video", "dependency": {"x": 1}, "title": "dict dependency"},
        ]
        for i, data in enumerate(bad):
            self.project(str(200 + i), data)
        items = library.scan()
        self.assertIn("Good", [i.title for i in items])
        self.assertEqual(len(items), 1 + len(bad))
        for it in items:  # everything the grid and the detail panel read must work
            self.assertIsInstance(it.kind, str)
            self.assertTrue(all(isinstance(t, str) for t in it.tags))
            self.assertIsInstance(it.preset, dict)
            self.assertIsInstance(it.title, str)
            it.ultrawide, it.anime, it.defaults(), it.base_defaults(), it.properties()
            if it.preview is not None:
                self.assertTrue(it.preview.resolve().is_relative_to(it.dir.resolve()))

    def test_malformed_scene_general_does_not_abort_scan(self):
        self.project("100", {"type": "video", "title": "Good"})
        for i, general in enumerate(([1], "bad", 7, True, None)):
            d = self.project(str(200 + i), {"type": "scene"})
            (d / "scene.json").write_text(json.dumps({"general": general, "camera": {"center": "0 0 0"}}))
        items = library.scan()
        self.assertEqual(len(items), 6)
        self.assertIn("Good", [item.title for item in items])
        self.assertTrue(all(item.broken for item in items if item.kind == "scene"))

    def test_preset_with_malformed_base_type_does_not_abort_scan(self):
        self.project("100", {"type": {"bad": "type"}})
        self.project("101", {"dependency": "100"})
        items = library.scan()
        self.assertEqual(len(items), 2)
        self.assertEqual(next(item for item in items if item.id == "101").kind, "unknown")

    def test_preview_symlink_outside_the_item_is_ignored(self):
        outside = self.root.parent / "outside.jpg"
        outside.write_bytes(b"x")
        d = self.project("400", {"type": "video", "title": "T"})  # no "preview": falls back to preview.*
        (d / "preview.jpg").symlink_to(outside)
        (d / "preview.png").write_bytes(b"inside")
        [it] = library.scan()
        self.assertEqual(it.preview, d / "preview.png")

    def test_project_json_symlink_outside_library_is_not_loaded(self):
        target = self.root.parent / "private.json"
        target.write_text(json.dumps({"type": "video", "title": "Outside"}))
        d = self.root / "300"
        d.mkdir()
        (d / "project.json").symlink_to(target)
        self.project("100", {"type": "video", "title": "Inside"})
        self.assertEqual([i.title for i in library.scan()], ["Inside"])

    def test_scene_json_symlink_outside_is_not_read(self):
        target = self.root.parent / "external-scene.json"
        target.write_text('{"general":{"orthogonalprojection":{}},"camera":{}}')
        d = self.project("300", {"type": "scene"})
        (d / "scene.json").symlink_to(target)
        self.assertIsNone(library._scene_json(d))

    def test_archive_valid_entry_and_invalid_sizes(self):
        import struct

        d = self.project("300", {"type": "scene"})
        scene = json.dumps({"general": {"orthogonalprojection": {"width": 1920, "height": 1080}},
                            "camera": {"center": "0 0 0"}}).encode()
        name = b"scene.json"
        header = (struct.pack("<I", 8) + b"PKGV0001" + struct.pack("<I", 1)
                  + struct.pack("<I", len(name)) + name)
        pkg = d / "scene.pkg"
        pkg.write_bytes(header + struct.pack("<II", 0, len(scene)) + scene)
        self.assertIsInstance(library._scene_json(d), dict)
        self.assertEqual([i.kind for i in library.scan()], ["scene"])
        # The archive cannot claim a negative-sized JSON region or a huge table
        # that does not actually fit in the file.
        pkg.write_bytes(header + struct.pack("<II", 0, 0xFFFFFFFF) + scene)
        self.assertIsNone(library._scene_json(d))
        pkg.write_bytes(struct.pack("<I", 8) + b"PKGV0001" + struct.pack("<I", 900_000))
        self.assertIsNone(library._scene_json(d))
        with mock.patch.object(library, "MAX_SCENE_JSON_BYTES", 8):
            pkg.write_bytes(header + struct.pack("<II", 0, len(scene)) + scene)
            self.assertIsNone(library._scene_json(d))

    def test_metadata_limits_and_fifo_do_not_block_scan(self):
        d = self.project("100", {"type": "video", "title": "Good"})
        with mock.patch.object(library, "MAX_PROJECT_JSON_BYTES", 8):
            self.assertIsNone(library._load_json(d / "project.json"))
        if hasattr(os, "mkfifo"):
            fifo = self.root / "200"
            fifo.mkdir()
            os.mkfifo(fifo / "project.json")
            self.assertEqual([item.title for item in library.scan()], ["Good"])

    def test_string_tags_are_not_split_into_letters(self):
        self.project("300", {"type": "video", "tags": "Anime", "title": "T"})
        [it] = library.scan()
        self.assertEqual(it.tags, ["Anime"])
        self.assertTrue(it.anime)


if __name__ == "__main__":
    unittest.main()
