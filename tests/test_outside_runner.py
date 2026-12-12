import os
import signal
import subprocess
import sys
import textwrap
import time

from helpers import ROOT, TrioTestCase

# Starts its arguments as a child under a process whose command line holds
# `triolib.runner j999`, as a trio job's tool is; prints the child's return code
# (negative: killed by that signal) and exits with it.
_FAKE_RUNNER = ("import signal,subprocess,sys; "
                "signal.signal(signal.SIGINT, lambda *a: None); "
                "rc = subprocess.call(sys.argv[3:]); print(rc); sys.exit(rc)")

_PROBE = textwrap.dedent("""\
    import os
    import signal
    import time
    import unittest
    from pathlib import Path

    import helpers
    from triolib.context import runner_ancestors


    class Probe(unittest.TestCase):
        def test_no_runner_above(self):
            self.assertEqual(runner_ancestors(), [])

        def test_outcome(self):
            {body}
    """)


class OutsideRunnerTest(TrioTestCase):
    """Tests started under a trio runner restart outside it and relay the exit status."""

    def start_probe(self, body: str, *unittest_args: str) -> subprocess.Popen:
        (self.tmp / "test_probe.py").write_text(_PROBE.format(body=body))
        env = dict(os.environ,
                   PYTHONPATH=os.pathsep.join([str(ROOT.parent), str(ROOT)]))
        proc = subprocess.Popen(
            [sys.executable, "-c", _FAKE_RUNNER, "triolib.runner", "j999",
             sys.executable, "-W", "error", "-m", "unittest", "-v", *unittest_args,
             "test_probe"],
            cwd=self.tmp, env=env, stdin=subprocess.DEVNULL, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._stop, proc)
        return proc

    @staticmethod
    def _stop(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()

    def run_probe(self, body: str, *unittest_args: str):
        out, err = self.start_probe(body, *unittest_args).communicate(timeout=120)
        return out.strip().splitlines()[-1], err

    def test_passing_module_sees_no_runner_and_exits_0(self):
        rc, err = self.run_probe("self.assertTrue(True)")
        self.assertEqual(rc, "0", err)
        self.assertIn("test_no_runner_above (test_probe.Probe.test_no_runner_above) ... ok",
                      err)
        self.assertIn("Ran 2 tests", err)
        self.assertNotIn("running under a trio runner", err)

    def test_failing_module_exit_status_comes_back(self):
        rc, err = self.run_probe("self.assertTrue(False)")
        self.assertNotEqual(rc, "0", err)
        self.assertIn("test_no_runner_above (test_probe.Probe.test_no_runner_above) ... ok",
                      err)
        self.assertIn("FAILED (failures=1)", err)

    def test_tests_killed_by_a_signal_end_the_same_way(self):
        rc, err = self.run_probe("os.kill(os.getpid(), signal.SIGKILL)")
        self.assertEqual(rc, str(-signal.SIGKILL), err)
        self.assertNotIn("Traceback", err)

    def test_ctrl_c_is_left_to_the_tests(self):
        started = self.tmp / "started"
        proc = self.start_probe(
            f"Path({str(started)!r}).touch(); time.sleep(1)", "-c")
        deadline = time.monotonic() + 60
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(started.exists())
        os.killpg(proc.pid, signal.SIGINT)   # what a Ctrl-C in a terminal does
        out, err = proc.communicate(timeout=60)
        self.assertEqual(out.strip().splitlines()[-1], "0", err)
        self.assertIn("Ran 2 tests", err)
        self.assertNotIn("exit status", err)
        self.assertNotIn("Warning", err)
