"""Flatpak cannot invoke host Steam or stop a visible wallpaper to unsubscribe."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from test_app_async import methods

from wallforge import uninstall, workshop


class WorkshopSandboxTests(unittest.TestCase):
    def test_flatpak_subscribe_does_not_call_host_steam(self):
        with mock.patch.dict(os.environ, {"FLATPAK_ID": "dev.wallforge.Wallforge"}), \
             mock.patch.object(workshop.subprocess, "Popen",
                               side_effect=AssertionError("launched forbidden Steam")):
            self.assertTrue(workshop.in_flatpak())
            self.assertEqual(workshop.subscribe("1234567890"), "manual-flatpak")
            with self.assertRaisesRegex(RuntimeError, "host Steam"):
                workshop.open_in_steam("1234567890")

    def test_direct_unsubscribe_rejects_missing_host_capability(self):
        it = SimpleNamespace(workshop_id="1234567890")
        plan = uninstall.Plan("unsubscribe", "Unsubscribe?", "", "")
        with mock.patch.dict(os.environ, {"FLATPAK_ID": "dev.wallforge.Wallforge"}), \
             mock.patch.object(uninstall, "plan", return_value=plan), \
             mock.patch.object(uninstall.subprocess, "Popen",
                               side_effect=AssertionError("launched forbidden Steam")):
            with self.assertRaisesRegex(RuntimeError, "Unsubscribe through Steam"):
                uninstall.run(it)

    def test_flatpak_get_uses_portal_not_stalled_worker(self):
        window, ns = methods("_on_get")
        ui = mock.Mock()
        window.toasts = SimpleNamespace(add_toast=mock.Mock())
        launch = mock.Mock()
        ns.update(workshop=SimpleNamespace(in_flatpak=lambda: True,
                                           item_url=lambda _: "https://steamcommunity.com/123",
                                           subscribe=mock.Mock(side_effect=AssertionError("subscribed"))),
                  Gio=SimpleNamespace(AppInfo=SimpleNamespace(launch_default_for_uri=launch)),
                  Adw=SimpleNamespace(Toast=lambda **kw: kw))
        window._on_get(ui, {"id": "1234567890"})
        launch.assert_called_once_with("https://steamcommunity.com/123", None)
        ui.set_sensitive.assert_not_called()
        ui.set_label.assert_not_called()
        window.toasts.add_toast.assert_called_once()

    def test_flatpak_unsubscribe_preserves_active_wallpaper(self):
        window, ns = methods("uninstall_item")
        window.toasts = SimpleNamespace(add_toast=mock.Mock())
        window._active_outputs = mock.Mock(
            side_effect=AssertionError("unnecessary active monitor lookup"))
        window.stop_output = mock.Mock()
        launch = mock.Mock()
        ns.update(uninstall=SimpleNamespace(
                      plan=lambda _: SimpleNamespace(action="unsubscribe")),
                  workshop=SimpleNamespace(in_flatpak=lambda: True,
                                           item_url=lambda _: "https://steamcommunity.com/123"),
                  Gio=SimpleNamespace(AppInfo=SimpleNamespace(launch_default_for_uri=launch)),
                  Adw=SimpleNamespace(Toast=lambda **kw: kw))
        window.uninstall_item(SimpleNamespace(workshop_id="1234567890"))
        launch.assert_called_once_with("https://steamcommunity.com/123", None)
        window._active_outputs.assert_not_called()
        window.stop_output.assert_not_called()
        window.toasts.add_toast.assert_called_once()

    def test_portal_failure_does_not_stop_wallpaper(self):
        window, ns = methods("uninstall_item")
        window.toasts = SimpleNamespace(add_toast=mock.Mock())
        window.stop_output = mock.Mock()
        ns.update(uninstall=SimpleNamespace(
                      plan=lambda _: SimpleNamespace(action="unsubscribe")),
                  workshop=SimpleNamespace(in_flatpak=lambda: True,
                                           item_url=lambda _: "https://steamcommunity.com/123"),
                  Gio=SimpleNamespace(AppInfo=SimpleNamespace(
                      launch_default_for_uri=mock.Mock(side_effect=RuntimeError("blocked portal")))),
                  Adw=SimpleNamespace(Toast=lambda **kw: kw))
        window.uninstall_item(SimpleNamespace(workshop_id="1234567890"))
        window.stop_output.assert_not_called()
        self.assertIn("blocked portal",
                      window.toasts.add_toast.call_args.args[0]["title"])


if __name__ == "__main__":
    unittest.main()
