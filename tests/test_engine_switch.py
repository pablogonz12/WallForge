"""Switch renderers without starting a process or needing a display."""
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
        return engine.start(None, SimpleNamespace(id="new"), "DP")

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

    def test_exit_preserves_old(self):
        self.proc.poll.return_value = 1
        with self.assertRaises(RuntimeError):
            self.start()
        self.assert_old_state()
        self.assertFalse((self.state / "DP.switch.ready").exists())
        self.proc.kill.assert_not_called()

    def test_spawn_failure_restores_readiness(self):
        engine.subprocess.Popen.side_effect = OSError("cannot start")
        with self.assertRaises(OSError):
            self.start()
        self.assert_old_state()
        self.assertFalse((self.state / "DP.switch.ready").exists())

    def test_timeout_keeps_live_new_renderer(self):
        with (mock.patch.object(engine.time, "monotonic", side_effect=[0, 0, 3]),
              mock.patch.object(engine.time, "sleep")):
            self.assertEqual(self.start(), self.proc.pid)
        engine.os.kill.assert_called_once_with(self.old, signal.SIGTERM)
        self.proc.kill.assert_not_called()
        self.assertEqual((self.state / "DP.pid").read_text(), str(self.proc.pid))
        self.assertFalse(engine.pausable("DP"))
        args = engine.subprocess.Popen.call_args.args[0]
        Path(args[args.index("--ready-file") + 1]).touch()
        self.assertTrue(engine.pausable("DP"))

    def test_promotes_preloaded_spare(self):
        engine.spare.return_value = {"id": "new", "pid": 123456}
        self.assertEqual(self.start(), 123456)
        self.assertEqual(engine.os.kill.call_args_list,
                         [mock.call(123456, signal.SIGUSR1), mock.call(self.old, signal.SIGTERM)])
        self.assertEqual((self.state / "DP.pid").read_text(), "123456")
        engine.subprocess.Popen.assert_not_called()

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
