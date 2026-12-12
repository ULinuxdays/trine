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

# Starts its arguments as a child under a process whose command line holds
# `triolib.runner j999`, as a trio job's tool is; writes the child's pid to
# `original.pid` in its folder, prints the child's return code (negative: killed by
# that signal) and exits with it.
_FAKE_RUNNER = ("import signal,subprocess,sys; "
                "signal.signal(signal.SIGINT, lambda *a: None); "
                "child = subprocess.Popen(sys.argv[3:]); "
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

# Starts a sleeper with the repository's LookAlikes and an orphaned one in its own
# session (its parent has exited), both with the test folder on their command line;
# notes their pids, this process's (the tests) and its parent's.
_START_SLEEPERS = """\
import subprocess, sys
from lookalike import LookAlikes
sleeper = LookAlikes(self).start([str(HERE)]).pid
orphan = int(subprocess.check_output(
    [sys.executable, "-c", "import subprocess, sys; print(subprocess.Popen("
     "[sys.executable, '-c', 'import time; time.sleep(60)', sys.argv[1]], "
     "start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)",
     str(HERE)],
    timeout=60))
(HERE / "pids.tmp").write_text(f"{os.getpid()} {os.getppid()} {sleeper} {orphan}")
(HERE / "pids.tmp").rename(HERE / "pids")
"""
# The same, then waits to be stopped.
_NOTE_PIDS_AND_WAIT = _START_SLEEPERS + "time.sleep(600)\n"

_TIMEOUT = 120
_SLEEP = "import time; time.sleep(60)"   # as in lookalike.py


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
            argv = [sys.executable, "-c", (_SUBREAPER if subreaper else "") + _FAKE_RUNNER,
                    "triolib.runner", "j999", *argv]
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
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.kill_sleepers()
        try:
            proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=60)

    def kill_sleepers(self):
        """Kill the sleepers the probes start, some outside the process group (in a
        session of their own): known by their exact command line, which holds this
        test's own folder."""
        sleeper = b"\0".join(arg.encode() for arg in [
            sys.executable, "-c", _SLEEP, str(self.tmp.resolve())]) + b"\0"
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                if Path(f"/proc/{name}/cmdline").read_bytes() == sleeper:
                    os.kill(int(name), signal.SIGKILL)
            except OSError:
                pass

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

    def test_sigint_to_the_original_process_alone_interrupts_the_tests(self):
        proc = self.start_probe("""\
            (HERE / "started").write_text("1")
            time.sleep(600)
            """)
        self.wait_for("started")
        os.kill(int(self.wait_for("original.pid")), signal.SIGINT)
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(out.strip().splitlines()[-1], str(-signal.SIGINT), err)
        self.assertIn("KeyboardInterrupt", err)

    def start_sleepers(self):
        """The probe's pids: tests, keeper, sleeper, orphan, then the guardian; checked
        to be what they should before any of them is signalled."""
        proc = self.start_probe(_NOTE_PIDS_AND_WAIT)
        pids = list(map(int, self.wait_for("pids").split()))
        tests, keeper = pids[:2]
        guardian = _parent(keeper)
        original = int(self.wait_for("original.pid"))
        # The keeper and the guardian are forked copies of the original, not the fake
        # runner, this test or anything above it (as when the tests run in place).
        self.assertEqual(_parent(original), proc.pid)
        for pid in (keeper, guardian):
            self.assertNotIn(pid, (proc.pid, original, os.getpid(), os.getppid()))
            self.assertEqual(_cmdline(pid), _cmdline(original))
        self.assertNotEqual(_parent(guardian), original)
        return proc, pids + [guardian]

    def test_killing_the_original_process_stops_the_restarted_tests(self):
        proc, pids = self.start_sleepers()
        os.kill(int(self.wait_for("original.pid")), signal.SIGKILL)
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(out.strip().splitlines()[-1], str(-signal.SIGKILL), err)
        self.assert_gone(*pids)

    def test_killing_either_supervisor_stops_everything_below(self):
        for which, name in [(1, "keeper"), (4, "guardian")]:
            with self.subTest(name):
                proc, pids = self.start_sleepers()
                os.kill(pids[which], signal.SIGKILL)
                self.assert_gone(*pids)
                out, err = proc.communicate(timeout=_TIMEOUT)
                self.assertEqual(out.strip().splitlines()[-1], "1", err)
                self.assertIn("sent no exit status", err)
                (self.tmp / "pids").unlink()
                (self.tmp / "original.pid").unlink()

    def test_sigterm_to_the_whole_group_stops_everything_below(self):
        proc, pids = self.start_sleepers()
        os.killpg(proc.pid, signal.SIGTERM)   # how triolib.runner stops a tool
        proc.communicate(timeout=_TIMEOUT)
        self.assert_gone(*pids)

    def test_an_odd_process_name_elsewhere_does_not_matter(self):
        # Linux cuts a name at 15 bytes, here in the middle of a UTF-8 character.
        odd = subprocess.Popen(
            [sys.executable, "-c", "import ctypes, time; "
             "ctypes.CDLL(None).prctl(15, 'abcdefghijklmné'.encode()); time.sleep(60)",
             str(self.tmp)], stdin=subprocess.DEVNULL)
        self.addCleanup(odd.wait, 60)
        self.addCleanup(odd.kill)
        deadline = time.monotonic() + 60
        while (Path(f"/proc/{odd.pid}/comm").read_bytes() != b"abcdefghijklmn\xc3\n"
               and time.monotonic() < deadline):
            time.sleep(0.01)
        rc, err = self.run_probe(_START_SLEEPERS)
        self.assertEqual(rc, "0", err)
        self.assertNotIn("Traceback", err)

    def test_processes_the_tests_leave_behind_are_stopped(self):
        proc = self.start_probe(_START_SLEEPERS + "del self._cleanups[:]\n")
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(out.strip().splitlines()[-1], "0", err)
        self.assert_gone(*map(int, self.wait_for("pids").split()[2:]))

    def test_group_ctrl_c_while_the_original_process_is_stopped_reaches_the_tests_once(self):
        proc = self.start_probe("""\
            hits = []
            signal.signal(signal.SIGINT, lambda *args: hits.append(1))
            (HERE / "started").write_text("1")
            deadline = time.monotonic() + 60
            while not hits and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(4)
            (HERE / "hits").write_text(str(len(hits)))
            """)
        self.wait_for("started")
        original = int(self.wait_for("original.pid"))
        os.kill(original, signal.SIGSTOP)
        try:
            os.killpg(proc.pid, signal.SIGINT)
            time.sleep(2.5)
        finally:
            os.kill(original, signal.SIGCONT)
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(self.wait_for("hits"), "1", err)
        self.assertEqual(out.strip().splitlines()[-1], "0", err)

    def test_lone_sigint_after_group_ones_while_the_original_was_stopped_still_counts(self):
        proc = self.start_probe("""\
            hits = []
            signal.signal(signal.SIGINT, lambda *args: hits.append(1))
            (HERE / "started").write_text("1")
            deadline = time.monotonic() + 60
            while len(hits) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(1)
            (HERE / "hits").write_text(str(len(hits)))
            """)
        self.wait_for("started")
        original = int(self.wait_for("original.pid"))
        os.kill(original, signal.SIGSTOP)
        try:
            for _ in range(2):
                os.killpg(proc.pid, signal.SIGINT)
                time.sleep(0.3)
        finally:
            os.kill(original, signal.SIGCONT)
        time.sleep(0.5)
        os.kill(original, signal.SIGINT)
        out, err = proc.communicate(timeout=_TIMEOUT)
        self.assertEqual(self.wait_for("hits"), "3", err)
        self.assertEqual(out.strip().splitlines()[-1], "0", err)

    def start_with_fork_hook(self, when: str):
        """A program that, in the keeper, sends the whole group one SIGINT `when` it
        forks the restarted tests (held 1 s after the fork), counts the SIGINTs it
        gets, and prints the count."""
        return self.start([sys.executable, "-W", "error", "-c", textwrap.dedent(f"""\
            import os, signal, sys, time, traceback
            hits = []
            signal.signal(signal.SIGINT, lambda *args: hits.append(1))
            def hook():
                if any(frame.name == "_start_tests" for frame in traceback.extract_stack()):
                    time.sleep(1)
                    os.killpg(0, signal.SIGINT)
            os.register_at_fork({when}=hook)
            import helpers
            deadline = time.monotonic() + 30
            while not hits and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(1)
            print(len(hits))
            """)])

    def test_group_ctrl_c_while_the_tests_start_interrupts_them_once(self):
        # The keeper is held just after the fork: the restarted tests are not let run
        # until it knows the group got a SIGINT, so it stops them before they start.
        out, err = self.start_with_fork_hook("after_in_parent").communicate(timeout=_TIMEOUT)
        self.assertEqual(out.split(), [str(-signal.SIGINT)], err)

    def test_group_ctrl_c_before_the_tests_are_started_again_interrupts_them(self):
        # Just before the fork: the restarted tests do not get it themselves.
        out, err = self.start_with_fork_hook("before").communicate(timeout=_TIMEOUT)
        self.assertEqual(out.split(), [str(-signal.SIGINT)], err)

    def test_sigint_reaches_tests_that_have_not_imported_helpers_yet(self):
        # The program reads a line before importing helpers; started again, it waits
        # for a line that never comes (stdin was read). A SIGINT must still reach it.
        program = textwrap.dedent("""\
            import os, sys
            open(f"reading.{os.getpid()}", "w").close()
            sys.stdin.readline()
            import helpers
            """)
        for name, send in [("to the original", lambda proc, original: os.kill(original, signal.SIGINT)),
                           ("to the group", lambda proc, original: os.killpg(proc.pid, signal.SIGINT))]:
            with self.subTest(name):
                for old in [*self.tmp.glob("reading.*"), *self.tmp.glob("original.pid")]:
                    old.unlink()
                proc = self.start([sys.executable, "-W", "error", "-c", program],
                                  stdin=subprocess.PIPE)
                proc.stdin.write("a line\n")
                proc.stdin.flush()
                deadline = time.monotonic() + _TIMEOUT
                while (len(list(self.tmp.glob("reading.*"))) < 2
                       and time.monotonic() < deadline):
                    time.sleep(0.01)
                time.sleep(0.5)   # the restarted program is now in readline
                send(proc, int(self.wait_for("original.pid")))
                proc.wait(timeout=30)   # stdin stays open: no end of file to read
                out, err = proc.communicate(timeout=30)
                self.assertEqual(out.split(), [str(-signal.SIGINT)], err)
                self.assertIn("KeyboardInterrupt", err)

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
                 "prctl(36, 1) failed")]:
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
