"""Exercise delayed UI callbacks without importing GTK or using network/renderers."""
import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


def methods(*names):
    tree = ast.parse((Path(__file__).resolve().parents[1] / "wallforge" / "app.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Window")
    body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    namespace = {"library": SimpleNamespace(Item=object)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])), "app.py", "exec"), namespace)
    instance = type("Window", (), {name: namespace[name] for name in names})()
    return instance, namespace


class PropertyDebounceTests(unittest.TestCase):
    def setUp(self):
        self.window, self.ns = methods("_queue_live_apply", "_live_apply", "_on_edit", "_on_volume")
        self.a, self.b = SimpleNamespace(id="A"), SimpleNamespace(id="B")
        self.window.sel = self.a
        self.window._live_sources = {}
        self.window.cfg = SimpleNamespace(set_value=mock.Mock(), save=mock.Mock(),
            data={"volumes": {}, "outputs": {"DP-1": {"id": "A"}, "DP-2": {"id": "B"}}})
        self.window.apply = mock.Mock()
        self.callbacks = {}
        self.sequence = 0

        def schedule(_delay, callback, *args):
            self.sequence += 1
            self.callbacks[self.sequence] = (callback, args)
            return self.sequence

        self.ns.update(GLib=SimpleNamespace(timeout_add=schedule, source_remove=lambda n: self.callbacks.pop(n)),
                       engine=SimpleNamespace(running=lambda _: True))

    def fire_all(self):
        for key, (callback, args) in list(self.callbacks.items()):
            self.callbacks.pop(key)
            self.assertFalse(callback(*args))

    def test_edit_a_then_select_b_applies_a_only(self):
        self.window._on_edit("color", "red")
        self.window.sel = self.b
        self.fire_all()
        self.window.cfg.set_value.assert_called_once_with("A", "color", "red")
        self.window.apply.assert_called_once_with(["DP-1"], quiet=True, it=self.a)

    def test_editing_two_items_keeps_both_pending(self):
        self.window._on_edit("color", "red")
        self.window.sel = self.b
        self.window._on_edit("color", "blue")
        self.fire_all()
        self.assertEqual(self.window.apply.call_args_list,
                         [mock.call(["DP-1"], quiet=True, it=self.a), mock.call(["DP-2"], quiet=True, it=self.b)])

    def test_repeated_edits_to_one_item_coalesce(self):
        self.window._on_edit("color", "red")
        self.window._on_edit("color", "blue")
        self.assertEqual(len(self.callbacks), 1)
        self.fire_all()
        self.window.apply.assert_called_once()

    def test_volume_uses_the_item_that_scheduled_it(self):
        self.window._on_volume(30)
        self.window.sel = self.b
        self.fire_all()
        self.assertEqual(self.window.cfg.data["volumes"], {"A": 30})
        self.window.apply.assert_called_once_with(["DP-1"], quiet=True, it=self.a)

    def test_stopped_output_is_not_restarted_by_pending_edit(self):
        self.window._on_edit("color", "red")
        self.ns["engine"].running = lambda _: False
        self.fire_all()
        self.window.apply.assert_not_called()
        self.window.cfg.save.assert_called_once()


class AsyncStopTests(unittest.TestCase):
    def test_stop_marks_intent_and_runs_renderer_teardown_off_the_ui_thread(self):
        window, ns = methods("stop_output")
        window._forget = mock.Mock()
        started = []
        stopped = mock.Mock()
        ns["engine"] = SimpleNamespace(mark_stopped=mock.Mock(), stop=stopped)
        ns["threading"] = SimpleNamespace(Thread=lambda **kw: SimpleNamespace(start=lambda: started.append(kw["target"])))
        window.stop_output("DP-1")
        window._forget.assert_called_once_with("DP-1")
        stopped.assert_not_called()
        ns["engine"].mark_stopped.assert_called_once_with("DP-1")
        started.pop()()
        stopped.assert_called_once_with("DP-1")
        self.assertEqual(ns["engine"].mark_stopped.call_count, 2)


class DiscoverGenerationTests(unittest.TestCase):
    def test_stale_success_or_error_cannot_modify_new_search(self):
        window, _ = methods("_deliver_web")
        window._web_generation = 2
        for callback in (mock.Mock(), mock.Mock()):
            self.assertFalse(window._deliver_web(1, callback, "old result"))
            callback.assert_not_called()

    def test_current_completion_is_delivered(self):
        window, _ = methods("_deliver_web")
        window._web_generation = 2
        callback = mock.Mock(return_value=False)
        self.assertFalse(window._deliver_web(2, callback, {"items": []}))
        callback.assert_called_once_with({"items": []})

    def test_all_search_worker_completions_use_generation_guard(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "wallforge" / "app.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Window")
        callbacks = 0
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name not in ("web_search", "_commons_search", "_open_link"):
                continue
            for call in ast.walk(method):
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "idle_add":
                    callbacks += 1
                    self.assertEqual(ast.unparse(call.args[0]), "self._deliver_web")
                    self.assertEqual(ast.unparse(call.args[1]), "request")
        self.assertEqual(callbacks, 7)


class LibraryScanTests(unittest.TestCase):
    def test_scan_is_deferred_off_ui_thread(self):
        window, ns = methods("reload_library")
        window._library_generation = 0
        window.sort_dd = SimpleNamespace(get_selected=lambda: 0)
        window.cfg = SimpleNamespace(data={"favorites": []})
        window._library_loaded = mock.Mock()
        pending = []
        ns.update(threading=SimpleNamespace(Thread=lambda target, daemon: SimpleNamespace(start=lambda: pending.append(target))),
                  monitors=SimpleNamespace(outputs=mock.Mock(return_value=[])),
                  library=SimpleNamespace(scan=mock.Mock(return_value=[])), GLib=SimpleNamespace(idle_add=mock.Mock()))
        window.reload_library()
        ns["library"].scan.assert_not_called()
        pending.pop()()
        ns["library"].scan.assert_called_once()
        ns["GLib"].idle_add.assert_called_once_with(window._library_loaded, 1, [], [], False, "")

    def test_stale_scan_and_card_batches_do_not_modify_ui(self):
        window, _ = methods("_library_loaded", "_append_library_cards")
        window._library_generation = 2
        # No widgets on this object: any attempted UI mutation would fail.
        self.assertFalse(window._library_loaded(1, [], [], False, ""))
        self.assertFalse(window._append_library_cards(1, [], set(), 0, False))

    def test_scan_error_preserves_existing_items(self):
        window, ns = methods("_library_loaded")
        window._library_generation = 1
        window.items = ["existing"]
        window.toasts = SimpleNamespace(add_toast=mock.Mock())
        ns["Adw"] = SimpleNamespace(Toast=lambda **kw: kw)
        self.assertFalse(window._library_loaded(1, [], [], False, "unreadable"))
        self.assertEqual(window.items, ["existing"])
        window.toasts.add_toast.assert_called_once()


class LibraryWatchReentrancyTests(unittest.TestCase):
    def test_periodic_watch_never_supersedes_a_pending_scan(self):
        window, ns = methods("_watch")
        window._library_scan_pending = True
        ns["paths"] = SimpleNamespace(workshop_dirs=mock.Mock(side_effect=AssertionError("scanned while busy")))
        window.reload_library = mock.Mock()
        self.assertTrue(window._watch())
        window.reload_library.assert_not_called()

    def test_success_and_failure_clear_the_current_pending_scan(self):
        window, ns = methods("_library_loaded")
        window._library_generation = 2
        window._library_scan_pending = True
        window.toasts = SimpleNamespace(add_toast=mock.Mock())
        ns["Adw"] = SimpleNamespace(Toast=lambda **kw: kw)
        self.assertFalse(window._library_loaded(1, [], [], False, "stale"))
        self.assertTrue(window._library_scan_pending)
        self.assertFalse(window._library_loaded(2, [], [], False, "scan failed"))
        self.assertFalse(window._library_scan_pending)
        window.toasts.add_toast.assert_called_once()


class PreloadPlanTests(unittest.TestCase):
    def test_rotation_consumes_the_items_actually_scheduled_for_preload(self):
        from wallforge import rotation
        window, ns = methods("_rotation_plan", "_prepare_preloads", "_rotate_step")
        window._next_plan = {}
        window._preload_generation = 0
        window._mons = [{"name": "DP"}, {"name": "HDMI"}]
        window._stopped = set()
        window.cfg = SimpleNamespace(data={"engine": {"preload_next": True}, "rotate_shuffle": False,
                                          "outputs": {"DP": {"id": "1"}, "HDMI": {"id": "2"}}})
        pool = [SimpleNamespace(id=str(i)) for i in range(1, 6)]
        window._rotate_pool = lambda: pool
        window.apply = mock.Mock()
        window.select = mock.Mock()
        pending = []
        preload = mock.Mock()
        ns.update(rotation=rotation, engine=SimpleNamespace(preload=preload),
                  threading=SimpleNamespace(Thread=lambda target, daemon: SimpleNamespace(start=lambda: pending.append(target))))
        window._prepare_preloads()
        pending.pop()()
        scheduled = {call.args[2]: call.args[1].id for call in preload.call_args_list}
        window._rotate_step()
        applied = {call.args[0][0]: call.kwargs["it"].id for call in window.apply.call_args_list}
        self.assertEqual(applied, scheduled)
        self.assertEqual(window._next_plan, {})
