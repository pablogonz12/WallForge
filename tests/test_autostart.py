"""Session startup selects systemd without launching a competing daemon."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from wallforge import autostart, daemon


class SessionStartTests(unittest.TestCase):
    def test_desktop_hooks_request_session_start_but_unit_runs_daemon(self):
        with mock.patch.object(autostart, "launcher", return_value="/usr/bin/wallforge"), \
             mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "niri"}):
            self.assertIn("--session-start", autostart.xdg_text())
            self.assertEqual(autostart.niri_spawn(), ["/usr/bin/wallforge", "--session-start"])
            self.assertIn("ExecStart=/usr/bin/wallforge --daemon", autostart.unit_text())
            self.assertNotIn("--session-start", autostart.unit_text())

    def test_systemd_success_does_not_start_direct_daemon(self):
        with mock.patch.object(autostart, "systemd_available", return_value=True), \
             mock.patch.object(autostart, "_systemctl", return_value=SimpleNamespace(returncode=0)) as ctl, \
             mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-test", "NIRI_SOCKET": "/tmp/niri-test"}, clear=True), \
             mock.patch.object(daemon, "main") as direct:
            self.assertEqual(autostart.start_session(), 0)
        self.assertEqual(ctl.call_args_list, [mock.call("import-environment", "WAYLAND_DISPLAY", "NIRI_SOCKET"),
                                              mock.call("start", autostart.UNIT)])
        direct.assert_not_called()

    def test_missing_manager_falls_back(self):
        with mock.patch.object(autostart, "systemd_available", return_value=False), \
             mock.patch.object(autostart, "_systemctl") as ctl, \
             mock.patch.object(daemon, "main", return_value=0) as direct:
            self.assertEqual(autostart.start_session(), 0)
        ctl.assert_not_called()
        direct.assert_called_once_with()

    def test_failed_or_missing_unit_falls_back(self):
        for result in (None, SimpleNamespace(returncode=1)):
            with self.subTest(result=result), \
                 mock.patch.object(autostart, "systemd_available", return_value=True), \
                 mock.patch.object(autostart, "_systemctl", return_value=result), \
                 mock.patch.object(daemon, "main", return_value=0) as direct:
                self.assertEqual(autostart.start_session(), 0)
                direct.assert_called_once_with()
