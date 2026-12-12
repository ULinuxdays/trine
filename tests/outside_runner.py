"""Run the test suite outside any trio runner, even when it is started inside a trio job.

trio treats a process with a runner (`triolib.runner <job>`) among its ancestors as a
worker and refuses `trio run`, `trio cap`, `trio stop`, `trio setup` and the MCP tools:
exactly what the tests exercise. The product check must stay as it is, so when the
tests are started under a runner they start themselves again outside it:

    original (this process) -- fork --> middle -- fork --> keeper; middle exits at once
                                                             |
    the keeper is re-parented away from the runner           | fork, exec
                                                             v
                                                           tests

The keeper runs the same command as its child, the tests, and sends their exit status
back through a pipe; the original exits with it and never runs a test itself. Process
group, session, stdin, stdout, stderr, working folder, interpreter and its options all
stay the same, so whatever started the tests can still stop everything:
- if the original dies, its end of the lifeline pipe closes and the keeper kills the
  tests, its own child, and exits;
- if the keeper dies, the kernel kills the tests (PR_SET_PDEATHSIG, Linux only), and
  the original reports that no exit status came;
- a signal to the whole group (SIGTERM from a trio runner) reaches all three.

SIGINT: the original and the keeper ignore it, and the tests start with the handling
the original started with. SIGCHLD is at its default in the original and the keeper,
so no handler set before the import can reap the helper's children; the tests start
with SIGCHLD ignored if the original started so. A Ctrl-C, which goes to the whole process group, so
interrupts the tests once, and the original exits as they did.

The restarted tests are told by an environment variable holding the keeper's pid; it is
removed on import, and a process whose parent is not that keeper ignores it.

The tests run here as before, with one line on stderr, when they cannot be restarted:
the program came from stdin or is an interactive session (there is nothing to run
again), a pipe or fork fails, prctl is missing or fails, the keeper fails to start the
tests (the traceback goes to stderr), or the keeper still has a runner above it (tried
once only).

Known limits, none of which affects a Ctrl-C or SIGTERM to `python3 -m unittest`:
- a SIGINT sent to the original process alone (not to its group) is not passed on to
  the tests; a SIGTERM or SIGKILL to it still stops everything, through the lifeline;
- a Ctrl-C that arrives before the restarted tests have started is lost;
- processes the tests leave behind, or start in a session of their own, are not
  stopped here, as when the suite runs outside a runner;
- SIGKILL to the whole group cannot be caught: it kills all three at once;
- output the program wrote before importing `helpers` is written twice, input it read
  before is not read again, a relative script path breaks if the program changed
  folder before importing it, and descriptors beyond stdin, stdout and stderr are not
  passed on to the tests;
- pytest is not supported: `helpers` is imported while pytest captures output, and
  what the restarted run writes there is probably lost.
"""
import os
import select
import signal
import sys
import time
import traceback

# Test-only marker telling a restarted suite not to try again; its value is the
# keeper's pid. It is removed from the environment on import.
_MARK = "TRIO_TESTS_RESTARTED_OUTSIDE_RUNNER"
_REPARENT_SECONDS = 5.0
_POLL_SECONDS = 0.1
_PR_SET_PDEATHSIG = 1

# What the keeper sends the original on the status pipe: "inplace" (run the tests
# where they are) or "status <exit status>".
_IN_PLACE = b"inplace"
_STATUS = b"status"


def _runner_ancestors():
    try:
        from triolib.context import runner_ancestors
    except ImportError:
        # triolib is not importable here, so nothing these tests import can reach the
        # product's runner check either: there is nothing to leave.
        return []
    return runner_ancestors()


def _say_in_place():
    print("trio tests: running under a trio runner", file=sys.stderr, flush=True)


def _script_file(path):
    full = os.path.abspath(path)
    if full.startswith(("/dev/", "/proc/")):   # /dev/stdin, /dev/fd/63: read once
        return False
    return os.path.isfile(full) or os.path.isdir(full)


def _can_start_again():
    """The interpreter was given its program as a file, -c or -m (read from the
    original command line, which the program cannot change), and no interactive
    session follows it."""
    if sys.flags.interactive or sys.flags.inspect:
        return False
    args = sys.orig_argv[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            return i < len(args) and _script_file(args[i])
        if arg == "--check-hash-based-pycs":
            i += 1
            continue
        if arg.startswith("--"):
            continue
        if arg == "-" or not arg.startswith("-"):
            return arg != "-" and _script_file(arg)
        for at, option in enumerate(arg[1:], 1):
            if option in "cm":
                return True
            if option in "WX":
                if at == len(arg) - 1:
                    i += 1   # its value is the next argument
                break
    return False   # no program: it is read from stdin


def _prctl():
    """prctl from the C library, or None where there is none (not Linux)."""
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl
    except (ImportError, OSError, AttributeError):
        return None


def _arm(prctl, option, value):
    if prctl(option, value) != 0:
        import ctypes
        error = ctypes.get_errno()
        raise OSError(error, f"prctl({option}, {value}) failed: "
                             f"{os.strerror(error) if error else 'unknown error'}")


def _send(fd, *words):
    os.write(fd, b" ".join(w if isinstance(w, bytes) else str(w).encode()
                           for w in words) + b"\n")


# --- The keeper ----------------------------------------------------------------------

def _start_tests(sigint, sigchld, prctl):
    """Fork and exec this test command again; its pid, or None if it failed to start."""
    keeper = os.getpid()
    env = dict(os.environ, **{_MARK: str(keeper)})
    failed_r, failed_w = os.pipe()   # closed by exec: anything read means it failed
    tests = os.fork()
    if tests == 0:
        try:
            # The SIGINT handling the original started with (Python then installs its
            # KeyboardInterrupt handler).
            for signum, handling in [(signal.SIGINT, sigint), (signal.SIGCHLD, sigchld)]:
                signal.signal(signum, signal.SIG_IGN if handling == signal.SIG_IGN
                              else signal.SIG_DFL)
            _arm(prctl, _PR_SET_PDEATHSIG, signal.SIGKILL)   # die with the keeper
            if os.getppid() != keeper:   # it died before prctl took effect
                os._exit(1)
            os.execve(sys.executable, sys.orig_argv, env)
        except BaseException:
            traceback.print_exc()
            sys.stderr.flush()
            os.write(failed_w, b"x")
        finally:
            os._exit(127)
    os.close(failed_w)
    failed = os.read(failed_r, 1)
    os.close(failed_r)
    if failed:
        os.waitpid(tests, 0)
        return None
    return tests


def _watch(tests, lifeline_r):
    """Wait for the tests; their exit status, or None if the original or the process
    this one was re-parented to has gone (the tests are then killed and reaped)."""
    parent = os.getppid()
    while True:
        try:
            pid, wait_status = os.waitpid(tests, os.WNOHANG)
        except ChildProcessError:   # reaped elsewhere: its pid is no longer ours
            traceback.print_exc()
            return None
        if pid == tests:
            return os.waitstatus_to_exitcode(wait_status)
        readable, _, _ = select.select([lifeline_r], [], [], _POLL_SECONDS)
        # The original never writes: readable means its end has closed.
        if readable or os.getppid() != parent:
            # Not reaped yet, so its pid cannot have been taken by another process.
            os.kill(tests, signal.SIGKILL)
            os.waitpid(tests, 0)
            return None


def _keep(middle, status_w, lifeline_r, sigint, sigchld):
    """The keeper: run the tests as a child, report their exit status. Never returns."""
    code, tests = 1, None
    try:
        deadline = time.monotonic() + _REPARENT_SECONDS
        while os.getppid() == middle and time.monotonic() < deadline:
            time.sleep(0.001)
        prctl = _prctl()
        if os.getppid() == middle or _runner_ancestors() or prctl is None:
            _send(status_w, _IN_PLACE)
            os._exit(0)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)   # only _watch reaps the tests
        tests = _start_tests(sigint, sigchld, prctl)
        if tests is None:
            _send(status_w, _IN_PLACE)
        else:
            status = _watch(tests, lifeline_r)
            tests = None
            if status is not None:
                _send(status_w, _STATUS, status)
        code = 0
    except BaseException:
        traceback.print_exc()
        try:
            if tests is None:
                _send(status_w, _IN_PLACE)
            else:
                os.kill(tests, signal.SIGKILL)
                os.waitpid(tests, 0)
        except BaseException:
            traceback.print_exc()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)


# --- The original --------------------------------------------------------------------

def _exit_like(code):
    sys.stdout.flush()
    sys.stderr.flush()
    if code < 0:
        if -code != signal.SIGKILL:   # SIGKILL cannot be caught, nor its handler reset
            signal.signal(-code, signal.SIG_DFL)   # SIGINT is ignored here
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {-code})   # blocked before import
        os.kill(os.getpid(), -code)
        code = 128 - code
    os._exit(code)


def _wait_for_status(status_r):
    """Read the status pipe to its end: the exit status, _IN_PLACE, or None."""
    data = b""
    while chunk := os.read(status_r, 4096):
        data += chunk
    status = None
    for line in data.splitlines():
        word, _, rest = line.partition(b" ")
        if word == _STATUS:
            status = int(rest)
        elif word == _IN_PLACE:
            status = _IN_PLACE
    return status


def leave_runner():
    """Restart this test command outside any trio runner and exit with its status."""
    keeper = os.environ.pop(_MARK, None)
    if keeper is not None and keeper == str(os.getppid()):
        # Started again by a keeper: never twice.
        if _runner_ancestors():
            _say_in_place()
        return
    if not _runner_ancestors():
        return
    if not _can_start_again():
        _say_in_place()
        return
    sys.stdout.flush()
    sys.stderr.flush()
    sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
    sigchld = signal.signal(signal.SIGCHLD, signal.SIG_DFL)   # only we reap the middle
    fds = []

    def stay(*left_open):
        for signum, handling in [(signal.SIGINT, sigint), (signal.SIGCHLD, sigchld)]:
            if handling is not None:   # None: set outside Python, cannot be put back
                signal.signal(signum, handling)
        for fd in left_open:
            os.close(fd)
        _say_in_place()

    try:
        fds.extend(os.pipe())
        fds.extend(os.pipe())
        middle = os.fork()
    except Exception:
        stay(*fds)
        return
    status_r, status_w, lifeline_r, lifeline_w = fds
    if middle == 0:
        try:
            os.close(status_r)
            os.close(lifeline_w)
            middle = os.getpid()
            if os.fork() == 0:
                _keep(middle, status_w, lifeline_r, sigint, sigchld)
        except BaseException:
            traceback.print_exc()
            _send(status_w, _IN_PLACE)
            sys.stderr.flush()
            os._exit(1)
        os._exit(0)
    os.close(status_w)
    os.close(lifeline_r)
    os.waitpid(middle, 0)
    status = _wait_for_status(status_r)
    os.close(status_r)
    if status == _IN_PLACE:
        stay(lifeline_w)
        return
    if status is None:
        print("trio tests: the restarted test run sent no exit status", file=sys.stderr)
        status = 1
    _exit_like(status)
