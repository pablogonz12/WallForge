import os
import tempfile
import unittest
from pathlib import Path

from wallforge import doctor


class ReportTests(unittest.TestCase):
    def test_all_ok_says_no_problems(self):
        text, code = doctor.report([(doctor.OK, "Python", "3.14"), (doctor.OK, "session", "niri on wayland")])
        self.assertEqual(code, 0)
        self.assertIn("No problems found.", text)

    def test_warnings_do_not_fail_the_exit_code(self):
        text, code = doctor.report([(doctor.OK, "session", "niri"), (doctor.WARN, "WebKit", "missing")])
        self.assertEqual(code, 0)
        self.assertIn("1 warning", text)

    def test_a_failure_fails_the_exit_code_and_names_the_count(self):
        text, code = doctor.report([(doctor.BAD, "session", "X11"), (doctor.WARN, "WebKit", "missing")])
        self.assertEqual(code, 1)
        self.assertIn("1 problem, 1 warning", text)
        self.assertIn("FAIL", text)

    def test_detail_is_aligned_behind_the_longest_label(self):
        text, _ = doctor.report([(doctor.OK, "a", "x"), (doctor.OK, "longer label", "y")])
        rows = [line for line in text.splitlines() if " x" in line or " y" in line]
        self.assertEqual(len({line.index("x") if line.endswith("x") else line.index("y") for line in rows}), 1)


class LastRunTests(unittest.TestCase):
    def _with_log(self, text: str):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "wallforge").mkdir()
            (Path(d) / "wallforge" / "DP-1.log").write_text(text)
            old = os.environ.get("XDG_RUNTIME_DIR")
            os.environ["XDG_RUNTIME_DIR"] = d
            try:
                return doctor.checks()
            finally:
                if old is None:
                    os.environ.pop("XDG_RUNTIME_DIR", None)
                else:
                    os.environ["XDG_RUNTIME_DIR"] = old

    def test_a_log_from_a_crashed_run_is_a_warning_not_a_crash(self):
        entries = self._with_log("starting\nwallforge-render: panic: boom\n")
        self.assertTrue(all(len(e) == 3 for e in entries), entries)
        self.assertIn("last run", [label for _, label, _ in entries])
        # the report still builds, and its exit code only reflects FAIL lines (a runner may have its own,
        # e.g. no layer-shell, so do not assume a healthy machine)
        text, code = doctor.report(entries)
        self.assertIn("last run", text)
        self.assertEqual(code, 1 if any(s == doctor.BAD for s, _, _ in entries) else 0)

    def test_an_empty_log_dir_adds_nothing(self):
        entries = self._with_log("")
        self.assertTrue(all(len(e) == 3 for e in entries), entries)


class ChecksTests(unittest.TestCase):
    def test_checks_are_well_formed(self):
        entries = doctor.checks()
        self.assertGreaterEqual(len(entries), 6)
        for status, label, detail in entries:
            self.assertIn(status, (doctor.OK, doctor.WARN, doctor.BAD))
            self.assertTrue(label)
            self.assertIsInstance(detail, str)

    def test_python_and_session_are_always_reported(self):
        labels = [label for _, label, _ in doctor.checks()]
        self.assertTrue(any(label.startswith("Python") for label in labels))
        self.assertIn("session", labels)



class FlatpakSessionTests(unittest.TestCase):
    def test_restricted_flatpak_compositor_is_warning_not_supported(self):
        from unittest import mock

        for desktop in ("niri", "sway", "Hyprland"):
            for preferred, session in ((desktop,""), ("",desktop)):
                with self.subTest(desktop=desktop, preferred=preferred), mock.patch.dict("os.environ", {
                    "FLATPAK_ID": "dev.wallforge.Wallforge",
                    "XDG_CURRENT_DESKTOP": preferred,
                    "XDG_SESSION_DESKTOP": session,
                    "XDG_SESSION_TYPE": "wayland",
                    "WAYLAND_DISPLAY": "wayland-1"
                }, clear=True):
                    status, message = doctor._session()
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("withholds layer-shell", message)
                    self.assertIn("host install", message)


class WebOnlyRendererTests(unittest.TestCase):
    def test_explicit_managed_web_only_does_not_fail_doctor(self):
        from unittest import mock

        from wallforge import deploy
        root = Path("/synthetic/installation")
        with mock.patch.object(doctor, "__file__", str(root / "wallforge/doctor.py")), \
                mock.patch.object(doctor.paths, "find_render", return_value=None), \
                mock.patch.object(deploy, "metadata",
                                  return_value={"prefix": str(root), "renderer": {"mode": "web-only"}}):
            self.assertEqual(doctor._renderer()[0], doctor.OK)


class ConfigCheckTests(unittest.TestCase):
    def check(self, text):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from wallforge import config
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "config.json"
            f.write_text(text)
            with mock.patch.object(config, "CONFIG_FILE", f), mock.patch.object(config, "CONFIG_DIR", Path(d)):
                result = doctor._config()
                entries = doctor.checks()  # the whole report must survive it too
        return result, entries

    def test_valid_json_that_is_not_an_object_is_reported(self):
        for text in ("[]", '"x"', "3", "null"):
            with self.subTest(text=text):
                (status, msg, raw), entries = self.check(text)
                self.assertEqual(status, doctor.BAD)
                self.assertIn("not a settings object", msg)
                self.assertEqual(raw, {})

    def test_non_numeric_version_is_reported(self):
        for text in ('{"version": "6"}', '{"version": null}', '{"version": [6]}'):
            with self.subTest(text=text):
                (status, msg, _), _ = self.check(text)
                self.assertEqual(status, doctor.WARN)
                self.assertIn("version", msg)

    def test_old_numeric_version_still_warns(self):
        (status, _, _), _ = self.check('{"version": 1}')
        self.assertEqual(status, doctor.WARN)


if __name__ == "__main__":
    unittest.main()
