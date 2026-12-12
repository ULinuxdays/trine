"""Run the test suite outside any trio runner, even when it is started inside a trio job.

trio treats a process with a runner (`triolib.runner <job>`) among its ancestors as a
worker and refuses `trio run`, `trio cap`, `trio stop`, `trio setup` and the MCP tools:
exactly what the tests exercise. The product check must stay as it is, so when the
tests are started under a runner they start themselves again outside it:

    tests (this process) -- fork --> middle -- fork --> detached; middle exits at once
                                                   |
    detached is re-parented away from the runner and runs the same command as its child

The detached process sends the child's exit status back through a pipe, and this
process exits with it; it never runs a test itself. Process group, session, stdin,
stdout, stderr, working folder, interpreter and its options all stay the same, so
whatever started the tests can still stop everything. If this process dies, the
detached one stops the child. Tried once only: if the detached process still has a
runner above it, one line goes to stderr and the tests run here as before.
"""
import os
import select
import signal
import subprocess
import sys
import time

# Test-only marker telling a restarted suite not to try again. It is removed from the
# environment on import, so no test and no process the tests start ever sees it.
_MARK = "TRIO_TESTS_RESTARTED_OUTSIDE_RUNNER"
_LOOP = b"loop"
_REPARENT_SECONDS = 5.0
_POLL_SECONDS = 0.1


def _runner_ancestors():
    from triolib.context import runner_ancestors
    return runner_ancestors()


def _read_all(fd):
    chunks = []
    while True:
        try:
            chunk = os.read(fd, 4096)
        except InterruptedError:
            continue
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _detached(middle, status_w, lifeline_r, sigint):
    """In the re-parented process: run the tests as a child, report its exit status."""
    deadline = time.monotonic() + _REPARENT_SECONDS
    while os.getppid() == middle and time.monotonic() < deadline:
        time.sleep(0.001)
    if os.getppid() == middle or _runner_ancestors():
        os.write(status_w, _LOOP)
        return
    # SIGINT is ignored here (inherited from the original process), so a Ctrl-C to the
    # process group cannot cut this supervisor off from the tests; the tests themselves
    # get back what the original process started with.
    started_with = signal.SIG_IGN if sigint == signal.SIG_IGN else signal.SIG_DFL
    child = subprocess.Popen(sys.orig_argv, executable=sys.executable,
                             env=dict(os.environ, **{_MARK: "1"}),
                             preexec_fn=lambda: signal.signal(signal.SIGINT, started_with))
    while child.poll() is None:
        readable, _, _ = select.select([lifeline_r], [], [], _POLL_SECONDS)
        if readable and not os.read(lifeline_r, 1):
            # The original process is gone: nobody is waiting for these tests.
            child.terminate()
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            return
    os.write(status_w, str(child.returncode).encode())


def _exit_like(code):
    sys.stdout.flush()
    sys.stderr.flush()
    if code < 0:
        if -code != signal.SIGKILL:   # SIGKILL cannot be caught, nor its handler reset
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
        code = 128 - code
    os._exit(code)


def leave_runner():
    """Restart this test command outside any trio runner and exit with its status."""
    if os.environ.pop(_MARK, None) is not None:
        if _runner_ancestors():
            print("trio tests: running under a trio runner", file=sys.stderr)
        return
    if not _runner_ancestors():
        return
    sys.stdout.flush()
    sys.stderr.flush()
    # A Ctrl-C reaches the restarted tests too (same process group): they report it,
    # and this process and the supervisor wait for them instead of dying first.
    sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
    status_r, status_w = os.pipe()
    lifeline_r, lifeline_w = os.pipe()
    middle = os.fork()
    if middle == 0:
        code = 0
        try:
            os.close(status_r)
            os.close(lifeline_w)
            middle = os.getpid()
            if os.fork() == 0:
                try:
                    _detached(middle, status_w, lifeline_r, sigint)
                except BaseException:
                    code = 1
                os._exit(code)
        except BaseException:
            code = 1
        os._exit(code)
    os.close(status_w)
    os.close(lifeline_r)
    os.waitpid(middle, 0)
    status = _read_all(status_r)
    os.close(status_r)
    if status == _LOOP:
        os.close(lifeline_w)
        signal.signal(signal.SIGINT, sigint)
        print("trio tests: running under a trio runner", file=sys.stderr)
        return
    try:
        code = int(status)
    except ValueError:
        print("trio tests: the restarted test run sent no exit status", file=sys.stderr)
        code = 1
    _exit_like(code)
