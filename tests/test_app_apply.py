"""Exercise Window.apply without importing GTK or starting a renderer."""
import ast
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


def apply_method():
    tree = ast.parse((Path(__file__).resolve().parents[1] / "wallforge" / "app.py").read_text())
    window = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Window")
    method = next(node for node in window.body if isinstance(node, ast.FunctionDef) and node.name == "apply")
    module = ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[]))
    namespace = {"library": SimpleNamespace(Item=object), "threading": threading}
    exec(compile(module, "app.py", "exec"), namespace)
    return namespace["apply"], namespace


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.apply, ns = apply_method()
        self.pending = []
        self.notifications = []
        self.cfg = SimpleNamespace(data={"ultrawide_on_16_9": True, "engine": {"preload_next": False}},
                                   update_outputs=mock.Mock())
        self.it = SimpleNamespace(id="1", broken="", ultrawide=False, kind="video")
        self.window = SimpleNamespace(cfg=self.cfg, sel=self.it, _remember=mock.Mock(), _on_apply_finished=mock.Mock())
        self.engine = SimpleNamespace(use_native=lambda *_: True, start=mock.Mock(), stop=mock.Mock(),
                                      is_stopped=mock.Mock(return_value=False), mark_stopped=mock.Mock())
        self.monitors = mock.Mock(return_value=[{"name": "DP-1", "ident": "A"}, {"name": "DP-2", "ident": "B"}])
        ns.update(monitors=SimpleNamespace(outputs=self.monitors),
                  engine=self.engine, theme=SimpleNamespace(sync=mock.Mock()),
                  GLib=SimpleNamespace(idle_add=lambda *args: self.notifications.append(args)),
                  threading=SimpleNamespace(Thread=lambda target, daemon: SimpleNamespace(start=lambda: self.pending.append(target))))

    def test_initial_save_runs_in_worker_and_reports_errors(self):
        self.cfg.update_outputs.side_effect = OSError("save failed")
        self.apply(self.window, ["DP-1"], sync=False)
        self.cfg.update_outputs.assert_not_called()
        self.pending[0]()
        self.assertEqual(self.notifications[0][-1], "save failed")

    def test_later_start_failure_saves_successful_outputs(self):
        self.engine.start.side_effect = [None, RuntimeError("start failed")]
        self.apply(self.window, ["DP-1", "DP-2"], sync=False)
        self.pending[0]()
        self.assertEqual(self.cfg.update_outputs.call_args_list[-1].args[0], {"DP-1": {"id": "1", "ident": "A"}})
        self.assertEqual(self.notifications[0][-1], "start failed")

    def test_initial_update_uses_current_monitors_not_call_time_snapshot(self):
        self.apply(self.window, ["DP-1"], sync=False)
        current = [{"name": "DP-1", "ident": "C"}]
        self.monitors.return_value = current
        self.pending[0]()
        self.assertEqual(self.cfg.update_outputs.call_args_list[0].args, ({}, current))
        self.assertEqual(self.cfg.update_outputs.call_args_list[1].args, ({"DP-1": {"id": "1", "ident": "C"}}, current))

    def test_monitor_replaced_during_start_does_not_save_old_identity(self):
        self.apply(self.window, ["DP-1"], sync=False)
        self.engine.start.side_effect = lambda *_: setattr(self.monitors, "return_value", [{"name": "DP-1", "ident": "C"}])
        self.pending[0]()
        self.assertEqual(self.cfg.update_outputs.call_count, 1)
        self.engine.stop.assert_called_once_with("DP-1")
        self.window._remember.assert_not_called()
        self.assertTrue(self.notifications[0][-1])

    def test_persistence_failure_stops_started_renderer_and_reports_error(self):
        self.cfg.update_outputs.side_effect = [None, OSError("save failed")]
        self.engine.is_stopped.return_value = True
        self.apply(self.window, ["DP-1"], sync=False)
        self.pending[0]()
        self.engine.stop.assert_called_once_with("DP-1")
        self.engine.mark_stopped.assert_called_once_with("DP-1")
        self.window._remember.assert_not_called()
        self.assertEqual(self.notifications[0][-1], "save failed")

    def test_disconnect_during_start_stops_renderer_without_saving(self):
        self.apply(self.window, ["DP-1"], sync=False)
        self.engine.start.side_effect = lambda *_: setattr(self.monitors, "return_value", [])
        self.pending[0]()
        self.engine.stop.assert_called_once_with("DP-1")
        self.engine.mark_stopped.assert_not_called()
        self.assertEqual(self.cfg.update_outputs.call_count, 1)
        self.assertIn("monitor changed", self.notifications[0][-1])

    def test_each_output_save_uses_fresh_full_monitor_list(self):
        self.apply(self.window, ["DP-1", "DP-2"], sync=False)
        changed = [{"name": "DP-1", "ident": "A"}, {"name": "DP-2", "ident": "C"}]
        self.cfg.update_outputs.side_effect = lambda *args: setattr(self.monitors, "return_value", changed) if args[0] else None
        self.pending[0]()
        self.assertEqual(self.cfg.update_outputs.call_args_list[-1].args, ({"DP-2": {"id": "1", "ident": "C"}}, changed))
        self.assertEqual(self.notifications[0][-1], "")


class CompletionTests(unittest.TestCase):
    def setUp(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "wallforge" / "app.py").read_text())
        window = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Window")
        init = next(n for n in window.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
        # Execute the actual literal state initializers, not a hand-written mock of the callback.
        state = []
        for node in init.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                try:
                    ast.literal_eval(node.value)
                except (ValueError, TypeError):
                    continue
                state.append(node)
        methods = [n for n in window.body if isinstance(n, ast.FunctionDef)
                   and n.name in ("_on_apply_finished", "_remember", "_forget")]
        # Python 3.12 evaluates attribute annotations such as list[library.Item]
        # when these constructor statements are executed. Python 3.14 defers them.
        ns = {"library": SimpleNamespace(Item=object),
              "Adw": SimpleNamespace(Toast=lambda **kw: kw), "GLib": SimpleNamespace(timeout_add_seconds=mock.Mock()),
              "time": SimpleNamespace(monotonic=lambda: 0)}
        cls = type("Window", (), {})
        instance = cls()
        ns["self"] = instance
        exec(compile(ast.fix_missing_locations(ast.Module(body=state + methods, type_ignores=[])), "app.py", "exec"), ns)
        for method in methods:
            setattr(cls, method.name, ns[method.name])
        self.window = instance
        self.window.toasts = SimpleNamespace(add_toast=mock.Mock())
        self.window.refresh_playing = mock.Mock()
        self.window._check_crash = mock.Mock()
        self.ns = ns

    def test_instance_state_does_not_shadow_completion(self):
        callback = self.window._on_apply_finished
        self.assertTrue(callable(callback))
        self.assertIsInstance(self.window._applied_ids, dict)
        self.assertFalse(callback(SimpleNamespace(title="Scene"), ["DP-1"], False))
        self.window.refresh_playing.assert_called_once()
        self.ns["GLib"].timeout_add_seconds.assert_called_once_with(3, self.window._check_crash, ["DP-1"])

    def test_error_completion_is_callable_and_reports_error(self):
        self.assertFalse(self.window._on_apply_finished(None, ["DP-1"], False, "start failed"))
        self.window.toasts.add_toast.assert_called_once_with({"title": "start failed"})
        self.ns["GLib"].timeout_add_seconds.assert_not_called()

    def test_real_glib_accepts_initialized_callback(self):
        try:
            from gi.repository import GLib
        except ImportError:
            self.skipTest("GLib is not installed")
        source = GLib.idle_add(self.window._on_apply_finished, None, [], True, "test error")
        self.addCleanup(lambda: GLib.source_remove(source))
        self.assertGreater(source, 0)

    def test_no_constructor_attribute_shadows_a_window_method(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "wallforge" / "app.py").read_text())
        window = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Window")
        methods = {n.name for n in window.body if isinstance(n, ast.FunctionDef)}
        init = next(n for n in window.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
        assigned = {n.attr for n in ast.walk(init) if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)
                    and isinstance(n.value, ast.Name) and n.value.id == "self"}
        self.assertEqual(assigned & methods, set())
