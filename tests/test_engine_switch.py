"""Switch renderers without starting a process or needing a display."""
import json
import os
import signal
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from wallforge import engine


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.old = os.getpid()
        self.proc = mock.Mock(pid=123456)
        self.proc.poll.return_value = None
        patches = [
            mock.patch.object(engine, "STATE", self.state),
            mock.patch.object(engine, "spare", return_value=None),
            mock.patch.object(engine, "find_pids", return_value=[self.old]),
            mock.patch.object(engine, "stop"),
            mock.patch.object(engine, "use_web", return_value=False),
            mock.patch.object(engine, "use_native", return_value=True),
            mock.patch.object(engine, "build_native_args", return_value=["/renderer"]),
            mock.patch.object(engine.subprocess, "Popen", return_value=self.proc),
            mock.patch.object(engine.os, "kill"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        engine.subprocess.Popen.side_effect = lambda *args, **kwargs: (kwargs["stdout"].close(), self.proc)[1]
        (self.state / "DP.pid").write_text(str(self.old))
        engine._marker("DP").write_text("native")
        engine._layer_file("DP").write_text("background")
        (self.state / "DP.ready").write_text("1")

    def start(self):
        return engine.start(None, SimpleNamespace(id="new", kind="video"), "DP")

    def assert_old_state(self):
        self.assertEqual((self.state / "DP.pid").read_text(), str(self.old))
        self.assertEqual(engine._marker("DP").read_text(), "native")
        self.assertEqual(engine._layer_file("DP").read_text(), "background")
        self.assertTrue(engine.pausable("DP"))
        engine.os.kill.assert_not_called()

    def test_ready_swaps(self):
        def ready(_):
            args = engine.subprocess.Popen.call_args.args[0]
            Path(args[args.index("--ready-file") + 1]).touch()
        with mock.patch.object(engine.time, "sleep", side_effect=ready):
            self.assertEqual(self.start(), self.proc.pid)
        engine.os.kill.assert_called_once_with(self.old, signal.SIGTERM)
        self.assertEqual((self.state / "DP.pid").read_text(), str(self.proc.pid))
        self.assertTrue(engine.pausable("DP"))

    def test_unavailable_web_never_spawns_a_legacy_renderer_or_retires_old(self):
        web = SimpleNamespace(id="web", kind="web")
        with mock.patch.object(engine, "web_missing", return_value="GNOME has no layer-shell"):
            with self.assertRaisesRegex(RuntimeError, "GNOME has no layer-shell"):
                engine.start(None, web, "DP")
        engine.subprocess.Popen.assert_not_called()
        engine.stop.assert_not_called()
        self.assert_old_state()

    def test_missing_webkit_is_guarded_for_daemon_restore_as_well(self):
        web = SimpleNamespace(id="web", kind="web")
        with mock.patch.object(engine, "web_missing", return_value="webkitgtk-6.0"):
            with self.assertRaisesRegex(RuntimeError, "webkitgtk-6.0"):
                engine.start(None, web, "DP")
        engine.subprocess.Popen.assert_not_called()
        self.assert_old_state()

    def test_exit_preserves_old(self):
        self.proc.poll.return_value = 1
        with self.assertRaises(RuntimeError):
            self.start()
        self.assert_old_state()
        self.assertFalse((self.state / "DP.switch.ready").exists())
        self.proc.kill.assert_not_called()

    def test_old_ready_during_wait_does_not_hide_new_exit(self):
        (self.state / "DP.ready").unlink()
        self.proc.poll.side_effect = [None, 1, 1]
        with mock.patch.object(engine.time, "sleep", side_effect=lambda _: (self.state / "DP.ready").touch()):
            with self.assertRaises(RuntimeError):
                self.start()
        self.assertEqual((self.state / "DP.pid").read_text(), str(self.old))
        self.assertTrue((self.state / "DP.ready").exists())
        engine.os.kill.assert_not_called()

    def test_spawn_failure_restores_readiness(self):
        engine.subprocess.Popen.side_effect = OSError("cannot start")
        with self.assertRaises(OSError):
            self.start()
        self.assert_old_state()
        self.assertFalse((self.state / "DP.switch.ready").exists())

    def test_timeout_stops_unacknowledged_renderer_and_keeps_old(self):
        with (mock.patch.object(engine.time, "monotonic", side_effect=[0, 0, engine.READY_TIMEOUT + 1]),
              mock.patch.object(engine.time, "sleep")):
            with self.assertRaisesRegex(RuntimeError, "kept the previous"):
                self.start()
        self.assert_old_state()
        self.proc.kill.assert_called_once()
        self.proc.wait.assert_called_once()
        args = engine.subprocess.Popen.call_args.args[0]
        self.assertFalse(Path(args[args.index("--ready-file") + 1]).exists())

    def make_spare(self):
        ready = self.state / "DP.ready.spare"
        ready.touch()  # deliberately stale: promotion must require a new acknowledgement
        engine.spare.return_value = {"id": "new", "pid": 123456, "ready": str(ready),
                                     "revision": engine._native_revision(["/renderer"])}
        return ready

    def test_promotes_preloaded_spare_after_fresh_acknowledgement(self):
        ready = self.make_spare()
        def acknowledge(_):
            self.assertFalse(ready.exists())
            self.assertNotIn(mock.call(self.old, signal.SIGTERM), engine.os.kill.call_args_list)
            ready.touch()
        with mock.patch.object(engine, "_pid_alive", return_value=True), \
             mock.patch.object(engine.time, "sleep", side_effect=acknowledge):
            self.assertEqual(self.start(), 123456)
        self.assertEqual(engine.os.kill.call_args_list,
                         [mock.call(123456, signal.SIGUSR1), mock.call(self.old, signal.SIGTERM)])
        self.assertEqual((self.state / "DP.pid").read_text(), "123456")
        self.assertEqual((self.state / "DP.ready").resolve(), ready)
        engine.subprocess.Popen.assert_not_called()

    def test_spare_bookkeeping_failure_restores_old_renderer_ownership(self):
        ready = self.make_spare()
        old_pid = engine._pidfile("DP").read_bytes()
        old_marker = engine._marker("DP").read_bytes()
        old_layer = engine._layer_file("DP").read_bytes()
        original = Path.write_text

        def fail_layer(path, content, *args, **kwargs):
            if path == engine._layer_file("DP") and content == "bottom":
                raise OSError("disk write failed")
            return original(path, content, *args, **kwargs)

        def ack(_):
            ready.touch()

        with mock.patch.object(engine, "_pid_alive", return_value=True), \
                mock.patch.object(engine.time, "sleep", side_effect=ack), \
                mock.patch.object(Path, "write_text", fail_layer):
            # Render settings default to /renderer (bottom), while existing
            # ownership says background, so the injected write is specific.
            with self.assertRaisesRegex(OSError, "disk write failed"):
                self.start()
        self.assertEqual(engine._pidfile("DP").read_bytes(), old_pid)
        self.assertEqual(engine._marker("DP").read_bytes(), old_marker)
        self.assertEqual(engine._layer_file("DP").read_bytes(), old_layer)
        self.assertTrue((self.state / "DP.ready").exists())
        self.assertNotIn(mock.call(self.old, signal.SIGTERM), engine.os.kill.call_args_list)
        self.assertIn(mock.call(123456, signal.SIGTERM), engine.os.kill.call_args_list)

    def test_cold_switch_bookkeeping_failure_keeps_old_renderer(self):
        def ack(_):
            args = engine.subprocess.Popen.call_args.args[0]
            Path(args[args.index("--ready-file") + 1]).touch()
        original = Path.write_text
        def fail_layer(path, content, *args, **kwargs):
            if path == engine._layer_file("DP") and content == "bottom":
                raise OSError("disk write failed")
            return original(path, content, *args, **kwargs)
        with mock.patch.object(engine.time, "sleep", side_effect=ack), \
                mock.patch.object(Path, "write_text", fail_layer), \
                self.assertRaisesRegex(OSError, "disk write failed"):
            self.start()
        self.proc.kill.assert_called_once()
        self.assert_old_state()

    def test_spare_timeout_does_not_retire_old_renderer(self):
        self.make_spare()
        with mock.patch.object(engine, "_pid_alive", return_value=True), \
             mock.patch.object(engine.time, "monotonic", side_effect=[0, 0, engine.READY_TIMEOUT + 1]), \
             mock.patch.object(engine.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "kept the previous"):
                self.start()
        self.assertNotIn(mock.call(self.old, signal.SIGTERM), engine.os.kill.call_args_list)
        self.assertIn(mock.call(123456, signal.SIGTERM), engine.os.kill.call_args_list)
        self.assertEqual((self.state / "DP.pid").read_text(), str(self.old))
        self.assertTrue((self.state / "DP.ready").exists())

    def test_changed_launch_settings_invalidate_spare(self):
        self.make_spare()
        engine.build_native_args.return_value = ["/renderer", "--volume", "20"]
        with mock.patch.object(engine, "stop_spare") as stop:
            self.assertFalse(engine.promote(None, SimpleNamespace(id="new"), "DP"))
        stop.assert_called_once_with("DP")
        engine.os.kill.assert_not_called()

    def test_renderer_binary_change_invalidates_revision(self):
        binary = self.state / "renderer"
        binary.write_bytes(b"old")
        old = engine._native_revision([str(binary)])
        binary.write_bytes(b"new renderer")
        self.assertNotEqual(old, engine._native_revision([str(binary)]))

    def test_web_stops_first(self):
        engine.use_web.return_value = True
        with mock.patch.object(engine, "build_web_args", return_value=["/web"]):
            self.assertEqual(self.start(), self.proc.pid)
        engine.stop.assert_called_once_with("DP")
        engine.os.kill.assert_not_called()
        self.assertEqual(engine._marker("DP").read_text(), "web")

    def test_first_start_does_not_wait(self):
        engine.find_pids.return_value = []
        with mock.patch.object(engine.time, "sleep") as sleep:
            self.assertEqual(self.start(), self.proc.pid)
        sleep.assert_not_called()
        self.assertEqual((self.state / "DP.pid").read_text(), str(self.proc.pid))


    def test_ready_link_failure_stops_the_replacement_and_keeps_the_old(self):
        launched = []
        def ready(_):
            args = engine.subprocess.Popen.call_args.args[0]
            launched.append(Path(args[args.index("--ready-file") + 1]))
            launched[-1].touch()
        with mock.patch.object(engine.time, "sleep", side_effect=ready), \
             mock.patch.object(engine.os, "replace", side_effect=OSError("read-only")), \
             self.assertRaises(OSError):
            self.start()
        self.proc.kill.assert_called_once()
        self.proc.wait.assert_called()
        self.assertFalse(launched[0].exists())
        self.assert_old_state()
        self.assertEqual((self.state / "DP.ready").read_text(), "1")  # the old renderer's signal is untouched
        self.assertEqual(sorted(p.name for p in self.state.iterdir() if "ready" in p.name), ["DP.ready"])

class ReadyFileCleanupTests(unittest.TestCase):
    """Every launch gets its own ready file; stopping must not leave them behind in the runtime folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        for patch in (mock.patch.object(engine, "STATE", self.state), mock.patch.object(engine.os, "kill"),
                      mock.patch.object(engine, "find_pids", return_value=[])):
            patch.start()
            self.addCleanup(patch.stop)

    def leftovers(self):
        return sorted(p.name for p in self.state.iterdir() if ".ready" in p.name)

    def spare_file(self, ready, pid):
        engine._spare_file("DP").write_text(json.dumps({"id": "x", "pid": pid, "ready": str(ready)}))

    def test_stop_removes_the_current_ready_link_and_its_file(self):
        launch = engine._new_ready("DP")
        launch.touch()
        engine._point_ready("DP", launch)
        engine.stop("DP", wait=0)
        self.assertEqual(self.leftovers(), [])

    def test_stop_spare_removes_the_spare_ready_file(self):
        launch = engine._new_ready("DP")
        launch.touch()
        self.spare_file(launch, os.getpid())
        engine.stop_spare("DP")
        self.assertEqual(self.leftovers(), [])

    def test_stop_spare_all_removes_ready_files_even_of_dead_spares(self):
        launch = engine._new_ready("DP")
        launch.touch()
        self.spare_file(launch, 2 ** 22 + 1)
        engine.stop_spare_all()
        self.assertEqual(self.leftovers(), [])

    def test_only_this_outputs_files_inside_state_are_removed(self):
        outside = self.state.parent / "DP.ready.keep"
        outside.touch()
        other = engine._new_ready("HDMI")
        other.touch()
        self.spare_file(outside, 1)
        engine.stop_spare("DP")
        self.assertTrue(outside.exists())
        self.assertTrue(other.exists())

    def test_cleanup_failure_after_the_link_swap_is_not_an_error(self):
        old, new = engine._new_ready("DP"), engine._new_ready("DP")
        old.touch()
        new.touch()
        engine._point_ready("DP", old)
        real_unlink = Path.unlink
        def unlink(path, *args, **kwargs):
            if path.name == old.name:
                raise OSError("busy")
            return real_unlink(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", unlink):
            engine._point_ready("DP", new)  # the swap has happened: a leftover file must not undo it
        self.assertEqual(os.readlink(self.state / "DP.ready"), new.name)
        self.assertTrue((self.state / "DP.ready").exists())


class OutputLockTests(unittest.TestCase):
    def test_nested_calls_on_one_output_do_not_deadlock(self):
        import threading
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        completed = threading.Event()
        def nested():
            with engine._output_lock("DP"):
                with engine._output_lock("DP"):
                    completed.set()
        with mock.patch.object(engine, "STATE", Path(temp.name)):
            worker = threading.Thread(target=nested, daemon=True)
            worker.start()
            self.assertTrue(completed.wait(2))
            worker.join(2)

    def test_separate_process_cannot_enter_while_output_is_locked(self):
        import select
        import subprocess
        import sys
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(__file__).resolve().parents[1]
        script = """import sys
from pathlib import Path
from wallforge import engine
engine.STATE = Path(sys.argv[1])
print('waiting', flush=True)
with engine._output_lock('DP'):
    print('entered', flush=True)
"""
        with mock.patch.object(engine, "STATE", Path(temp.name)):
            with engine._output_lock("DP"):
                child = subprocess.Popen([sys.executable, "-c", script, temp.name], cwd=root,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.addCleanup(lambda: child.kill() if child.poll() is None else None)
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                self.assertEqual(child.stdout.readline().strip(), "waiting")
                self.assertFalse(select.select([child.stdout], [], [], 0.1)[0])
            stdout, stderr = child.communicate(timeout=5)
        self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual(stdout.strip(), "entered")
