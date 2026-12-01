"""GNOME must not offer layer-shell web wallpapers merely because Gtk is installed."""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from wallforge import webplayer


class WebPlayerCapabilityTests(unittest.TestCase):
    def test_gnome_is_blocked_before_loading_GTK(self):
        for desktop in ("GNOME", "ubuntu:GNOME", "gnome"):
            with self.subTest(desktop=desktop), mock.patch.dict(
                os.environ, {"XDG_CURRENT_DESKTOP": desktop, "XDG_SESSION_DESKTOP": ""}
            ), mock.patch.dict(sys.modules, {"gi": None}):
                self.assertIn("GNOME Shell", webplayer.available())

    def test_session_desktop_also_recognized(self):
        with mock.patch.dict(os.environ, {
            "XDG_CURRENT_DESKTOP": "", "XDG_SESSION_DESKTOP": "gnome"
        }), mock.patch.dict(sys.modules, {"gi": None}):
            self.assertIn("layer-shell", webplayer.available())

    def test_flatpak_on_restricted_compositor_reports_protocol_limitation(self):
        for desktop in ("niri", "Sway", "Hyprland"):
            with self.subTest(desktop=desktop), mock.patch.dict(os.environ, {
                "FLATPAK_ID": "dev.wallforge.Wallforge", "XDG_CURRENT_DESKTOP": desktop,
                "XDG_SESSION_DESKTOP": ""
            }), mock.patch.dict(sys.modules, {"gi": None}):
                self.assertIn("security context", webplayer.available())

    def test_supported_compositor_uses_installed_typelibs(self):
        gi = SimpleNamespace(require_version=mock.Mock())
        with mock.patch.dict(os.environ, {
            "XDG_CURRENT_DESKTOP": "sway", "XDG_SESSION_DESKTOP": "sway", "FLATPAK_ID": ""
        }), mock.patch.object(webplayer.Path, "is_file", return_value=False), mock.patch.dict(sys.modules, {"gi": gi}):
            self.assertEqual(webplayer.available(), "")
            self.assertEqual(gi.require_version.call_count, 2)

    def test_missing_typelib_is_named_on_other_compositors(self):
        def require(ns, ver):
            if ns == "Gtk4LayerShell":
                raise ValueError("not installed")
        gi = SimpleNamespace(require_version=require)
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "niri",
                                         "XDG_SESSION_DESKTOP": "", "FLATPAK_ID": ""}), mock.patch.object(
                                             webplayer.Path, "is_file", return_value=False
                                         ), mock.patch.dict(sys.modules, {"gi": gi}):
            self.assertEqual(webplayer.available(), "gtk4-layer-shell")


if __name__ == "__main__":
    unittest.main()
