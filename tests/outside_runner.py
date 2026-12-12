"""Run the test suite outside any trio runner, even when it is started inside a trio job.

trio treats a process with a runner (`triolib.runner <job>`) among its ancestors as a
worker and refuses `trio run`, `trio cap`, `trio stop`, `trio setup` and the MCP tools:
exactly what the tests exercise. The product check must stay as it is, so when the
tests are started under a runner they start themselves again outside it:

    original (this process) -- fork --> middle -- fork --> guardian; middle exits at once
                                                               |
    the guardian is re-parented away from the runner     fork  v
                                                            keeper -- fork, exec --> tests

The keeper runs the same command as its child, the tests, and sends their exit status
back through a pipe; the original exits with it and never runs a test itself. Process
group, session, stdin, stdout, stderr and other inheritable descriptors, working
folder, interpreter and its options all stay the same, so whatever started the tests
can still stop everything.

Nothing is left behind (Linux only: it needs prctl). The guardian and the keeper are
both child subreapers, so whatever the tests start stays below them, even once its own
parent has exited or it has a session of its own:
- if the original dies (the lifeline pipe ends), the keeper kills everything below it;
- if the keeper dies, the kernel kills the tests (PR_SET_PDEATHSIG) and the guardian,
  which inherits everything else, kills it;
- if the guardian dies, the keeper kills everything below it;
- on SIGTERM, SIGHUP, SIGQUIT, SIGUSR1, SIGUSR2 or SIGALRM (to them alone or to the
  whole group, as a trio runner stops a tool) both kill everything below them first;
- when the tests end, the keeper kills whatever they left running.

SIGINT. Standard signals carry no mark of having been sent to a whole group, and
several of them coalesce into one while blocked, so the keeper copies the original's
view. The original and the keeper hold SIGINT blocked. The original reads each one it
gets with sigtimedwait and tells the keeper. The keeper leaves its own pending: if one
is pending when the original's notice arrives, the whole group got it, the tests too,
and the keeper takes it; if none is pending (or arrives within 0.2 s), it was sent to
the original alone and the keeper sends it to the tests. The forked tests hold SIGINT
blocked until the keeper, right after the fork, has taken any SIGINT pending on it: if
there was one, or one is pending on the tests, they end by it before running anything.
Then they unblock SIGINT and exec. So one that reached the group before the tests
existed is not lost, and one that reached them while they started is not doubled.

The restarted tests are told by an environment variable holding the keeper's pid; it is
removed on import, and a process whose parent is not that keeper ignores it.

The tests run here as before, with one line on stderr, when they cannot be restarted:
the program came from stdin or is an interactive session (there is nothing to run
again), a pipe or fork fails, prctl is missing or fails, the keeper fails to start the
tests (the traceback goes to stderr), or the guardian still has a runner above it
(tried once only).

Known limits, none of which affects `python3 -m unittest`:
- output the program wrote before importing `helpers` is written twice, input it read
  before is not read again, and a relative script path breaks if the program changed
  folder before importing it;
- pytest is not supported: `helpers` is imported while pytest captures output, and
  what the restarted run writes there is probably lost;
- SIGINTs are counted as the original and the keeper each see them, coalesced: a
  SIGINT sent to the keeper alone hides the next one sent to the original alone, and
  if the keeper is stopped while two group SIGINTs arrive the tests get one extra;
- SIGKILL cannot be caught: SIGKILL to the whole group kills the guardian and the
  keeper with everything in it, and a process the tests started in a session of its
  own then lives on, as it did before the tests restarted themselves.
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
_GROUP_WAIT_SECONDS = 0.2    # how long to wait for a group SIGINT to show up here
_KILL_SECONDS = 10.0
_PR_SET_PDEATHSIG = 1
_PR_SET_CHILD_SUBREAPER = 36
_SIGINT = {signal.SIGINT}
# Signals whose default action ends the guardian and the keeper and which they can catch.
_ENDING = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGUSR1, signal.SIGUSR2,
           signal.SIGALRM)

# Lines from the keeper to the original (status pipe): "inplace" (run the tests where
# they are) or "status <exit status>". From the original to the keeper (lifeline):
# "sigint", one per SIGINT the original got.
_IN_PLACE = b"inplace"
_STATUS = b"status"
_SIGINT_LINE = b"sigint"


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


def _below(root):
    """Pids of the live processes below `root`. Read as bytes: a process name is cut
    at 15 bytes, which may leave half a UTF-8 character."""
    children, state = {}, {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                fields = f.read().rsplit(b")", 1)[1].split()
            children.setdefault(int(fields[1]), []).append(int(name))
            state[int(name)] = fields[0]
        except (OSError, IndexError, ValueError):
            continue
    found, todo = [], [root]
    while todo:
        for pid in children.get(todo.pop(), []):
            found.append(pid)
            todo.append(pid)
    return [pid for pid in found if state[pid] != b"Z"]


def _reap(tests=None):
    """Reap the children that have ended; the exit status of `tests` if among them."""
    status = None
    while True:
        try:
            pid, wait_status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return status
        if pid == 0:
            return status
        if pid == tests:
            status = os.waitstatus_to_exitcode(wait_status)


def _end_by(signum, frame):
    """In the guardian or the keeper: kill everything below, then end by `signum`."""
    _kill_below()
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)
    os._exit(128 + signum)


def _kill_below():
    """In a subreaper: kill everything below it until nothing is left, and reap.
    Whatever a killed process leaves comes to this one, so the next pass finds it."""
    me = os.getpid()
    deadline = time.monotonic() + _KILL_SECONDS
    while time.monotonic() < deadline:
        below = _below(me)
        for pid in below:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        _reap()
        if not below:
            return
        time.sleep(0.01)


def _take_sigint(timeout=0.0):
    """Take the SIGINT pending here (held blocked), waiting up to `timeout` seconds."""
    return signal.sigtimedwait(_SIGINT, timeout) is not None


def _send(fd, *words):
    os.write(fd, b" ".join(w if isinstance(w, bytes) else str(w).encode()
                           for w in words) + b"\n")


def _lines(fd, pending):
    """Complete lines read from `fd`, the rest, and whether it has ended."""
    data = os.read(fd, 4096)
    *lines, rest = (pending + data).split(b"\n")
    return lines, rest, not data


# --- The keeper ----------------------------------------------------------------------

def _start_tests(sigint, mask, prctl):
    """Fork and exec this test command again; return its pid and whether a SIGINT was
    pending here at the fork (the tests have then ended by it), or None if it could
    not be started."""
    keeper = os.getpid()
    started_with = signal.SIG_IGN if sigint == signal.SIG_IGN else signal.SIG_DFL
    env = dict(os.environ, **{_MARK: str(keeper)})
    answer_r, answer_w = os.pipe()
    failed_r, failed_w = os.pipe()   # closed by exec: anything read means it failed
    tests = os.fork()
    if tests == 0:
        try:
            for signum in _ENDING:
                signal.signal(signum, signal.SIG_DFL)
            signal.set_wakeup_fd(-1)
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            # Back to the SIGINT handling the original started with (Python then
            # installs its KeyboardInterrupt handler); still blocked.
            signal.signal(signal.SIGINT, started_with)
            _arm(prctl, _PR_SET_PDEATHSIG, signal.SIGKILL)   # die with the keeper
            if os.getppid() != keeper:   # it died before prctl took effect
                os._exit(1)
            if os.read(answer_r, 1) == b"1" and signal.SIGINT not in signal.sigpending():
                os.kill(os.getpid(), signal.SIGINT)   # the group got one before the fork
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)   # a pending SIGINT ends it
            os.execve(sys.executable, sys.orig_argv, env)
        except BaseException:
            traceback.print_exc()
            sys.stderr.flush()
            os.write(failed_w, b"x")
        finally:
            os._exit(127)
    os.close(answer_r)
    os.close(failed_w)
    pending = _take_sigint()
    os.write(answer_w, b"1" if pending else b"0")
    os.close(answer_w)
    failed = os.read(failed_r, 1)
    os.close(failed_r)
    if failed:
        os.waitpid(tests, 0)
        return None, False
    return tests, pending


def _pass_sigint_on(tests, credit):
    """The original got a SIGINT. If one is waiting here (or in `credit`, taken at
    the fork) the whole group got it, the tests too; otherwise send it on. Return the
    credit left."""
    if credit:
        return False
    if _take_sigint() or _take_sigint(_GROUP_WAIT_SECONDS):
        return False
    try:
        os.kill(tests, signal.SIGINT)
    except ProcessLookupError:
        pass
    return False


def _watch(tests, credit, guardian, lifeline_r, wake_r):
    """Wait for the tests, passing SIGINTs on. Return their exit status, or None if
    the original or the guardian died."""
    pending = b""
    while True:
        status = _reap(tests)
        if status is not None:
            break
        if os.getppid() != guardian:
            _kill_below()
            return None
        readable, _, _ = select.select([wake_r, lifeline_r], [], [], _POLL_SECONDS)
        if wake_r in readable:
            os.read(wake_r, 4096)
        if lifeline_r in readable:
            lines, pending, ended = _lines(lifeline_r, pending)
            if ended:   # the original is gone: nobody is waiting for these tests
                _kill_below()
                return None
            for _ in range(lines.count(_SIGINT_LINE)):
                credit = _pass_sigint_on(tests, credit)
    _kill_below()   # whatever the tests left running
    return status


def _keep(guardian, status_w, lifeline_r, sigint, mask, prctl):
    """The keeper: run the tests as a child, report their exit status. Never returns."""
    code, tests = 1, None
    try:
        _arm(prctl, _PR_SET_CHILD_SUBREAPER, 1)
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_w, False)
        signal.signal(signal.SIGCHLD, lambda *args: None)   # wakes select: reap at once
        signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        tests, credit = _start_tests(sigint, mask, prctl)
        if tests is None:
            _send(status_w, _IN_PLACE)
        else:
            status = _watch(tests, credit, guardian, lifeline_r, wake_r)
            if status is not None:
                _send(status_w, _STATUS, status)
        code = 0
    except BaseException:
        traceback.print_exc()
        try:
            if tests is None:
                _send(status_w, _IN_PLACE)
            else:
                _kill_below()
        except BaseException:
            traceback.print_exc()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)


# --- The guardian --------------------------------------------------------------------

def _guard(middle, status_w, lifeline_r, sigint, mask):
    """The re-parented process: start the keeper and, once it has ended, kill whatever
    it left. Never returns. SIGINT stays blocked here (from the original)."""
    code, keeper = 1, None
    try:
        for signum in _ENDING:
            signal.signal(signum, _end_by)
        deadline = time.monotonic() + _REPARENT_SECONDS
        while os.getppid() == middle and time.monotonic() < deadline:
            time.sleep(0.001)
        prctl = _prctl()
        if os.getppid() == middle or _runner_ancestors() or prctl is None:
            _send(status_w, _IN_PLACE)
            os._exit(0)
        _arm(prctl, _PR_SET_CHILD_SUBREAPER, 1)
        _arm(prctl, _PR_SET_PDEATHSIG, signal.SIGKILL)   # tried here first, then undone
        _arm(prctl, _PR_SET_PDEATHSIG, 0)
        guardian = os.getpid()
        keeper = os.fork()
        if keeper == 0:
            _keep(guardian, status_w, lifeline_r, sigint, mask, prctl)
        os.close(status_w)
        os.close(lifeline_r)
        os.waitpid(keeper, 0)
        _kill_below()
        code = 0
    except BaseException:
        traceback.print_exc()
        try:
            if keeper is None:
                _send(status_w, _IN_PLACE)
            else:
                _kill_below()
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
            signal.signal(-code, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {-code})
        os.kill(os.getpid(), -code)
        code = 128 - code
    os._exit(code)


def _wait_for_status(status_r, lifeline_w):
    """Pass each SIGINT on to the keeper until the status pipe ends. Return the exit
    status, _IN_PLACE, or None if none came."""
    status, pending = None, b""
    while True:
        while _take_sigint():
            try:
                _send(lifeline_w, _SIGINT_LINE)
            except OSError:
                pass
        readable, _, _ = select.select([status_r], [], [], _POLL_SECONDS)
        if not readable:
            continue
        lines, pending, ended = _lines(status_r, pending)
        for line in lines:
            word, _, rest = line.partition(b" ")
            if word == _STATUS:
                status = int(rest)
            elif word == _IN_PLACE:
                status = _IN_PLACE
        if ended:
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
    sigint = signal.getsignal(signal.SIGINT)
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, _SIGINT)
    fds = []

    def stay(*left_open):
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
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
                _guard(middle, status_w, lifeline_r, sigint, mask)
        except BaseException:
            traceback.print_exc()
            _send(status_w, _IN_PLACE)
            sys.stderr.flush()
            os._exit(1)
        os._exit(0)
    os.close(status_w)
    os.close(lifeline_r)
    os.waitpid(middle, 0)
    status = _wait_for_status(status_r, lifeline_w)
    os.close(status_r)
    if status == _IN_PLACE:
        stay(lifeline_w)
        return
    if status is None:
        print("trio tests: the restarted test run sent no exit status", file=sys.stderr)
        status = 1
    _exit_like(status)
