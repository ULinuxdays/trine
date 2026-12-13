import contextlib
import errno
import io
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest import mock

import outside_runner
from helpers import ROOT, TrioTestCase
from lookalike import fake_runner

# Starts its arguments as a child under a process whose command line holds
# `triolib.runner j999`, as a trio job's tool is; writes the child's pid to
# `original.pid` in its folder, prints the child's return code (negative: killed by
# that signal) and exits with it.
_FAKE_RUNNER = ("import signal,subprocess,sys; "
                "signal.signal(signal.SIGINT, lambda *a: None); "
                "child = subprocess.Popen({command!r}); "
                "open('original.pid', 'w').write(str(child.pid)); "
                "rc = child.wait(); print(rc); sys.exit(rc)")
# The same, made a child subreaper: an orphan below it is re-parented to it, so a
# restarted run still has the runner above it.
_SUBREAPER = "import ctypes; ctypes.CDLL(None).prctl(36, 1); "   # PR_SET_CHILD_SUBREAPER

_PROBE = textwrap.dedent("""\
    import os
    import signal
    import time
    import unittest
    from pathlib import Path

    import helpers
    from triolib.context import runner_ancestors

    HERE = Path(__file__).resolve().parent


    class Probe(unittest.TestCase):
        def test_no_runner_above(self):
            self.assertEqual(runner_ancestors(), [])

        def test_outcome(self):
    {body}
    """)

# Notes this process's pid (the tests) and its parent's (the keeper), then waits to be
# stopped.
_NOTE_PIDS_AND_WAIT = """\
(HERE / "pids.tmp").write_text(f"{os.getpid()} {os.getppid()}")
(HERE / "pids.tmp").rename(HERE / "pids")
time.sleep(600)
"""

_TIMEOUT = 120


def _parent(pid: int) -> int:
    return int(Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[1])


def _cmdline(pid: int) -> bytes:
    return Path(f"/proc/{pid}/cmdline").read_bytes()


def _gone(pid: int) -> bool:
    """True when `pid` no longer runs (no such process, or only a zombie is left)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return True
    return stat.rsplit(b")", 1)[1].split()[0] == b"Z"


class OutsideRunnerTest(TrioTestCase):
    """Tests started under a trio runner restart outside it and relay the exit status."""

    def start(self, argv, runner=True, subreaper=False, stdin=subprocess.DEVNULL):
        if runner:
            # The command is embedded in the runner's code, so that its own command
            # line is exactly a runner's: nothing follows the job id.
            code = (_SUBREAPER if subreaper else "") + _FAKE_RUNNER.format(command=argv)
            argv = fake_runner(self, code, "j999")
        env = dict(os.environ,
                   PYTHONPATH=os.pathsep.join([str(ROOT.parent), str(ROOT)]))
        proc = subprocess.Popen(
            argv, cwd=self.tmp, env=env, stdin=stdin, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._stop, proc)
        return proc

    def start_probe(self, body: str, *unittest_args: str, **start) -> subprocess.Popen:
        body = textwrap.indent(textwrap.dedent(body), " " * 8)
        (self.tmp / "test_probe.py").write_text(_PROBE.format(body=body))
        return self.start([sys.executable, "-W", "error", "-m", "unittest", "-v",
                           *unittest_args, "test_probe"], **start)

    def _stop(self, proc):
        # Signal the group only while its leader, our own child, is not yet reaped:
        # until then its pid, the group id, cannot be taken by anyone else.
        if proc.returncode is None:
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=60)

    def wait_for(self, name: str) -> str:
        path = self.tmp / name
        deadline = time.monotonic() + _TIMEOUT
        while not (path.exists() and path.read_text()) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists() and path.read_text(), name)
        return path.read_text()

    def assert_gone(self, *pids: int):
        deadline = time.monotonic() + 10
        while not all(map(_gone, pids)) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([pid for pid in pids if not _gone(pid)], [])

    def run_probe(self, body: str, *unittest_args: str, **start):
        out, err = self.start_probe(body, *unittest_args, **start).communicate(
            timeout=_TIMEOUT)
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

    def test_a_signal_blocked_before_import_still_ends_the_original_the_same_way(self):
        # The restarted tests inherit the blocked signal, unblock it and end by it.
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum.name):
                proc = self.start([sys.executable, "-W", "error", "-c", textwrap.dedent(f"""\
                    import os, signal
                    signal.pthread_sigmask(signal.SIG_BLOCK, {{{int(signum)}}})
                    import helpers
                    signal.pthread_sigmask(signal.SIG_UNBLOCK, {{{int(signum)}}})
                    os.kill(os.getpid(), {int(signum)})
                    """)])
                out, err = proc.communicate(timeout=_TIMEOUT)
                self.assertEqual(out.split(), [str(-signum)], err)

    def test_a_sigchld_handler_set_before_import_does_not_take_the_tests_status(self):
        # A handler that reaps every child, inherited by the helper's processes,
        # must not reap the tests (or the middle) before the helper does.
        proc = self.start([sys.executable, "-W", "error", "-c", textwrap.dedent("""\
            import os, signal
            def reap(*args):
                try:
                    while os.waitpid(-1, os.WNOHANG)[0]:
                        pass
                except ChildProcessError:
                    pass
            signal.signal(signal.SIGCHLD, reap)
            import helpers
            print("ran")
            raise SystemExit(3)
            """)])
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(out.split(), ["ran", "3"], err)
        self.assertNotIn("Traceback", err)

    def test_ctrl_c_to_the_group_reaches_the_tests_once(self):
        # The tests count the SIGINTs they get: they wait for the first, then give a
        # second one time to arrive.
        proc = self.start_probe("""\
            hits = []
            signal.signal(signal.SIGINT, lambda *args: hits.append(1))
            (HERE / "started").write_text("1")
            deadline = time.monotonic() + 60
            while not hits and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(1)
            (HERE / "hits").write_text(str(len(hits)))
            """)
        self.wait_for("started")
        os.killpg(proc.pid, signal.SIGINT)   # what a Ctrl-C in a terminal does
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(self.wait_for("hits"), "1", err)
        self.assertEqual(out.strip().splitlines()[-1], "0", err)
        self.assertIn("Ran 2 tests", err)
        self.assertNotIn("exit status", err)
        self.assertNotIn("Warning", err)

    def start_and_note_pids(self):
        """The probe's tests and keeper pids, checked to be what they should be before
        either is signalled."""
        proc = self.start_probe(_NOTE_PIDS_AND_WAIT)
        tests, keeper = map(int, self.wait_for("pids").split())
        original = int(self.wait_for("original.pid"))
        self.assertEqual(_parent(original), proc.pid)
        # The keeper is a forked copy of the original, not the fake runner, this test or
        # anything above it, and nothing of the helper's is left between it and the
        # process it was re-parented to.
        self.assertNotIn(keeper, (proc.pid, original, os.getpid(), os.getppid()))
        self.assertEqual(_cmdline(keeper), _cmdline(original))
        self.assertNotEqual(_cmdline(_parent(keeper)), _cmdline(original))
        return proc, [tests, keeper]

    def test_killing_the_original_process_stops_the_restarted_tests(self):
        proc, pids = self.start_and_note_pids()
        os.kill(int(self.wait_for("original.pid")), signal.SIGKILL)
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(out.strip().splitlines()[-1], str(-signal.SIGKILL), err)
        self.assert_gone(*pids)

    def test_killing_the_keeper_stops_the_restarted_tests(self):
        proc, pids = self.start_and_note_pids()
        os.kill(pids[1], signal.SIGKILL)
        self.assert_gone(*pids)
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(out.strip().splitlines()[-1], "1", err)
        self.assertIn("sent no exit status", err)

    def test_sigterm_to_the_whole_group_stops_the_restarted_tests(self):
        proc, pids = self.start_and_note_pids()
        os.killpg(proc.pid, signal.SIGTERM)   # how triolib.runner stops a tool
        proc.communicate(timeout=_TIMEOUT)
        self.assert_gone(*pids)

    def test_ctrl_c_reaches_tests_that_have_not_imported_helpers_yet(self):
        # The program reads a line before importing helpers; started again, it waits
        # for a line that never comes (stdin was read). A Ctrl-C must still reach it.
        program = textwrap.dedent("""\
            import os, sys
            open(f"reading.{os.getpid()}", "w").close()
            sys.stdin.readline()
            import helpers
            """)
        proc = self.start([sys.executable, "-W", "error", "-c", program], stdin=subprocess.PIPE)
        proc.stdin.write("a line\n")
        proc.stdin.flush()
        deadline = time.monotonic() + _TIMEOUT
        while len(list(self.tmp.glob("reading.*"))) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        # The restarted program has started (Python's SIGINT handler is in place),
        # wherever it is now.
        self.assertEqual(len(list(self.tmp.glob("reading.*"))), 2)
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=30)   # stdin stays open: no end of file to read
        out, err = proc.communicate(timeout=30)
        self.assertEqual(out.split(), [str(-signal.SIGINT)], err)
        self.assertEqual(err.count("KeyboardInterrupt"), 1, err)

    def test_still_under_a_runner_after_restarting_the_tests_run_in_place(self):
        proc = self.start_probe("""\
            (HERE / "tests.pid").write_text(str(os.getpid()))
            """, subreaper=True)
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(err.count("trio tests: running under a trio runner\n"), 1, err)
        self.assertEqual(self.wait_for("tests.pid"), self.wait_for("original.pid"))
        self.assertIn("test_outcome (test_probe.Probe.test_outcome) ... ok", err)
        self.assertIn("test_no_runner_above (test_probe.Probe.test_no_runner_above) ... FAIL",
                      err)
        self.assertNotEqual(out.strip().splitlines()[-1], "0", err)

    def test_no_runner_means_no_fork_no_process_and_no_output(self):
        proc = self.start([sys.executable, "-W", "error", "-c", textwrap.dedent("""\
            import os, subprocess
            calls = []
            def spy(name, real):
                def spied(*args, **kwargs):
                    calls.append(name)
                    return real(*args, **kwargs)
                return spied
            os.fork = spy("fork", os.fork)
            os.pipe = spy("pipe", os.pipe)
            subprocess.Popen = spy("Popen", subprocess.Popen)
            import helpers
            print(calls, os.getpid())
            """)], runner=False)
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual((proc.returncode, out, err), (0, f"[] {proc.pid}\n", ""))

    def test_helpers_import_without_triolib_on_the_path(self):
        proc = self.start([sys.executable, "-I", "-W", "error", "-c",
                           f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
                           "import helpers; print('ok')"], runner=False)
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual((proc.returncode, out, err), (0, "ok\n", ""))

    def test_a_restart_marker_that_is_not_ours_is_ignored(self):
        mark = "TRIO_TESTS_RESTARTED_OUTSIDE_RUNNER"
        for value in ["1", "", "12 3 4 0", "x"]:
            with self.subTest(value=value):
                proc = self.start([sys.executable, "-W", "error", "-c",
                                   f"import os; os.environ[{mark!r}] = {value!r}; "
                                   "import helpers; print('ok')"], runner=False)
                out, err = proc.communicate(timeout=_TIMEOUT)
                self.assertEqual((proc.returncode, out, err), (0, "ok\n", ""))

    def test_programs_the_restarted_tests_start_import_helpers(self):
        # Started again, the program starts a child before importing helpers: the
        # child inherits the environment of the restarted tests.
        proc = self.start([sys.executable, "-W", "error", "-c", textwrap.dedent("""\
            import subprocess, sys
            subprocess.run([sys.executable, "-W", "error", "-c",
                            "import helpers; print('child ok')"], check=True, timeout=60)
            import helpers
            print("parent ok")
            """)])
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(out.split("\n"), ["child ok", "child ok", "parent ok", "0", ""], err)

    def test_programs_that_cannot_be_started_again_run_in_place(self):
        program = "import helpers\nprint('ran')\nraise SystemExit(3)\n"
        for options, stdin in [(["-"], program),                       # python3 - <<EOF
                               ([], program),                          # ... | python3
                               (["-i", "-c", "import helpers; print('ran')"],
                                "raise SystemExit(3)\n"),             # python3 -i
                               (["-", "probe"],                        # argv changed
                                "import sys; sys.argv.pop(0)\n" + program),
                               (["/dev/stdin"], program)]:
            with self.subTest(options=options):
                proc = self.start([sys.executable, "-W", "error", *options],
                                  stdin=subprocess.PIPE)
                out, err = proc.communicate(stdin, timeout=_TIMEOUT)
                self.assertEqual(out.split(), ["ran", "3"], err)
                self.assertEqual(err.count("trio tests: running under a trio runner\n"),
                                 1, err)

    def test_errors_in_the_restart_processes_are_shown_and_the_tests_run_in_place(self):
        start = textwrap.dedent("""\
            import os, subprocess
            import outside_runner
            original = os.getpid()
            outside_runner._runner_ancestors = (
                lambda: ["j999"] if os.getpid() == original else [])
            """)
        finish = "outside_runner.leave_runner()\nprint('in place', os.getpid())\n"
        broken = {
            "middle cannot fork": textwrap.dedent("""\
                real_fork = os.fork
                def fork():
                    if os.getpid() != original:
                        raise OSError("middle cannot fork")
                    return real_fork()
                os.fork = fork
                """),
            "keeper cannot start the tests": textwrap.dedent("""\
                def execve(*args, **kwargs):
                    raise OSError("keeper cannot start the tests")
                os.execve = execve
                """),
        }
        for message, breakage in broken.items():
            with self.subTest(message):
                proc = self.start([sys.executable, "-W", "error", "-c",
                                   start + breakage + finish], runner=False)
                out, err = proc.communicate(timeout=_TIMEOUT)
                self.assertEqual((proc.returncode, out), (0, f"in place {proc.pid}\n"), err)
                self.assertIn("Traceback", err)
                self.assertIn(f"OSError: {message}", err)
                self.assertTrue(err.endswith("trio tests: running under a trio runner\n"),
                                err)

    def test_no_parent_death_signal_means_the_tests_run_in_place(self):
        start = textwrap.dedent("""\
            import os
            import outside_runner
            original = os.getpid()
            outside_runner._runner_ancestors = (
                lambda: ["j999"] if os.getpid() == original else [])
            """)
        finish = "outside_runner.leave_runner()\nprint('in place', os.getpid())\n"
        for name, breakage, shown in [
                ("no ctypes", "outside_runner._prctl = lambda: None\n", ""),
                ("prctl fails", "outside_runner._prctl = lambda: lambda *args: -1\n",
                 "prctl(1, 9) failed")]:
            with self.subTest(name):
                proc = self.start([sys.executable, "-W", "error", "-c",
                                   start + breakage + finish], runner=False)
                out, err = proc.communicate(timeout=_TIMEOUT)
                self.assertEqual((proc.returncode, out), (0, f"in place {proc.pid}\n"), err)
                self.assertIn(shown, err)
                self.assertTrue(err.endswith("trio tests: running under a trio runner\n"),
                                err)


class FailedStartTest(TrioTestCase):
    """A pipe or fork that fails leaves this process as it was and the tests run here."""

    def leave(self, pipe_fails_at=None, fork_fails=False):
        before = signal.getsignal(signal.SIGINT)
        reap = lambda *args: None   # a handler of the program's own, set before import
        before_chld = signal.signal(signal.SIGCHLD, reap)
        self.addCleanup(signal.signal, signal.SIGCHLD, before_chld)
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)
        self.addCleanup(signal.signal, signal.SIGINT, before)
        opened = []
        real_pipe = os.pipe

        def pipe():
            if len(opened) // 2 == pipe_fails_at:
                raise OSError(errno.EMFILE, "Too many open files")
            fds = real_pipe()
            opened.extend(fds)
            return fds

        def close_left_open():
            for fd in opened:
                with contextlib.suppress(OSError):
                    os.close(fd)
        self.addCleanup(close_left_open)
        err = io.StringIO()
        fork = mock.Mock(side_effect=OSError(errno.EAGAIN, "Resource temporarily unavailable"))
        with mock.patch.object(outside_runner, "_runner_ancestors", return_value=["j999"]), \
             mock.patch.dict(os.environ), \
             mock.patch.object(outside_runner.os, "pipe", pipe), \
             mock.patch.object(outside_runner.os, "fork", fork if fork_fails else None), \
             contextlib.redirect_stderr(err):
            os.environ.pop(outside_runner._MARK, None)
            outside_runner.leave_runner()
        self.assertEqual(err.getvalue(), "trio tests: running under a trio runner\n")
        self.assertIs(signal.getsignal(signal.SIGINT), before)
        self.assertIs(signal.getsignal(signal.SIGCHLD), reap)
        self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []), mask)
        for fd in opened:
            with self.assertRaises(OSError, msg=f"descriptor {fd} left open"):
                os.fstat(fd)
        return opened

    def test_first_pipe_fails(self):
        self.assertEqual(self.leave(pipe_fails_at=0), [])

    def test_second_pipe_fails(self):
        self.assertEqual(len(self.leave(pipe_fails_at=1)), 2)

    def test_fork_fails(self):
        self.assertEqual(len(self.leave(fork_fails=True)), 4)
