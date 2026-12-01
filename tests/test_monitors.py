"""Output enumeration must distinguish disabled displays from failed queries."""
import json
import os
import subprocess
import unittest
from unittest import mock

from wallforge import monitors


def niri_output(enabled=True, mode=0):
    return {"current_mode": mode if enabled else None,
            "logical": {"width": 1920, "height": 1080} if enabled else None,
            "modes": [{"width": 3840, "height": 2160, "is_preferred": True}],
            "make": "Test", "model": "Display", "serial": "1"}


class MonitorTests(unittest.TestCase):
    def test_niri_ignores_disabled_outputs_and_uses_logical_size(self):
        data = {"HDMI-A-2": niri_output(), "DP-2": niri_output(False)}
        with mock.patch.object(monitors, "_run", return_value=json.dumps(data)):
            [out] = monitors._niri()
        self.assertEqual(out, {"name": "HDMI-A-2", "width": 1920, "height": 1080, "ident": "Test|Display|1"})

    def test_niri_requires_a_mode_and_renderable_logical_output(self):
        for logical, mode in ((None, 0), ({}, 0), ({"width": 0, "height": 1080}, 0),
                              ({"width": 1920, "height": 1080}, None)):
            with self.subTest(logical=logical, mode=mode):
                data = niri_output()
                data.update(logical=logical, current_mode=mode)
                with mock.patch.object(monitors, "_run", return_value=json.dumps({"DP-2": data})):
                    self.assertEqual(monitors._niri(), [])

    def test_successful_empty_backend_does_not_fall_through(self):
        first, other = mock.Mock(return_value=[]), mock.Mock()
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "niri"}), \
             mock.patch.object(monitors, "_BACKENDS", (("niri", first), ("other", other))), \
             mock.patch.object(monitors.shutil, "which", return_value="/bin/tool"), \
             mock.patch.object(monitors, "_gdk") as gdk:
            self.assertEqual(monitors.outputs(), [])
        other.assert_not_called()
        gdk.assert_not_called()

    def test_failed_backend_falls_through(self):
        first = mock.Mock(side_effect=subprocess.CalledProcessError(1, "niri"))
        second = mock.Mock(return_value=[{"name": "DP-1", "width": 1920, "height": 1080}])
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "niri"}), \
             mock.patch.object(monitors, "_BACKENDS", (("niri", first), ("other", second))), \
             mock.patch.object(monitors.shutil, "which", return_value="/bin/tool"):
            [out] = monitors.outputs()
        self.assertEqual(out["name"], "DP-1")
        self.assertFalse(out["ultrawide"])

    def test_successful_empty_mutter_is_authoritative(self):
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}), \
             mock.patch.object(monitors, "_mutter", return_value=[]), \
             mock.patch.object(monitors.shutil, "which") as which, \
             mock.patch.object(monitors, "_gdk") as gdk:
            self.assertEqual(monitors.outputs(), [])
        which.assert_not_called()
        gdk.assert_not_called()

    def test_command_exit_status_is_checked(self):
        with mock.patch.object(monitors.subprocess, "run") as run:
            monitors._run(["niri", "msg", "-j", "outputs"])
        self.assertTrue(run.call_args.kwargs["check"])

    def test_query_distinguishes_missing_session_from_all_outputs_disabled(self):
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "niri"}), \
             mock.patch.object(monitors, "_BACKENDS", ()), \
             mock.patch.object(monitors, "_gdk", side_effect=RuntimeError("no display")):
            self.assertIsNone(monitors.query_outputs())
            self.assertEqual(monitors.outputs(), [])
        with mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "niri"}), \
             mock.patch.object(monitors, "_BACKENDS", ()), \
             mock.patch.object(monitors, "_gdk", return_value=[]):
            self.assertEqual(monitors.query_outputs(), [])
