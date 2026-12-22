import os
import sys
import unittest
from unittest.mock import Mock, patch

from tests.engine import x11_hotkey_fixture


@unittest.skipUnless(sys.platform == "linux" and hasattr(os, "waitid"), "需要 Linux waitid。")
class XvfbReadinessTests(unittest.TestCase):
    def test_timeout_observes_child_exit_without_consuming_it(self):
        message = "Xvfb did not report a private display"
        prefix = "Xvfb child observed after readiness timeout: "
        for observed, expected in (
            (None, [prefix + "no exit reported"]),
            (object(), [prefix + "exited"]),
            (ChildProcessError("synthetic observation failure"), []),
        ):
            with self.subTest(expected=expected):
                process = Mock(pid=101)
                display = x11_hotkey_fixture.XvfbDisplay("synthetic-authority")
                with (
                    patch.object(
                        x11_hotkey_fixture.subprocess, "Popen", return_value=process
                    ) as spawn,
                    patch.object(
                        x11_hotkey_fixture.select, "select", return_value=([], [], [])
                    ) as ready,
                    patch.object(os, "waitid", side_effect=[observed]) as waitid,
                ):
                    with self.assertRaisesRegex(AssertionError, f"^{message}$") as caught:
                        display.start()
                self.assertEqual(getattr(caught.exception, "__notes__", []), expected)
                spawn.assert_called_once()
                self.assertNotIn("stderr", spawn.call_args.kwargs)
                ready.assert_called_once()
                self.assertEqual(ready.call_args.args[1:], ([], [], 10))
                waitid.assert_called_once_with(
                    os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
                )
                process.poll.assert_not_called()
                process.wait.assert_not_called()
                display.stop()
                process.terminate.assert_called_once_with()
                process.wait.assert_called_once_with(timeout=5)

    def test_ready_display_does_not_probe_child_exit(self):
        process = Mock()
        display = x11_hotkey_fixture.XvfbDisplay("synthetic-authority")
        self.addCleanup(display.stop)
        with (
            patch.object(x11_hotkey_fixture.subprocess, "Popen", return_value=process),
            patch.object(x11_hotkey_fixture.select, "select", return_value=([1], [], [])),
            patch.object(os, "read", return_value=b"42\n"),
            patch.object(os, "waitid") as waitid,
        ):
            display.start()
        self.assertEqual(display.display, ":42")
        waitid.assert_not_called()
