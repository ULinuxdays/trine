"""Disposable processes that pass trio's runner identity check, for tests.

Never record os.getpid() as a job's runner: cancel, stop_run and the dead-runner
sweep may signal a recorded runner, and that would hit the test process itself.
"""
import subprocess
import sys
import tempfile
from pathlib import Path

from triolib.runner import runner_command
from triolib.context import wait_for_cmdline

_SLEEP = "import time; time.sleep(60)"


def fake_runner(testcase, code, job_id="j1"):
    root = Path(testcase.enterContext(tempfile.TemporaryDirectory()))
    package = root / "triolib"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "runner.py").write_text(code)
    return runner_command(job_id, root)


class LookAlikes:
    """A `spawn` stand-in: each call starts a sleeper whose command line holds
    `triolib.runner <job_id>`, records the job id and returns the sleeper's pid.
    Every sleeper is killed and reaped when the test ends."""

    def __init__(self, testcase):
        self.calls: list[str] = []
        self.procs: list[subprocess.Popen] = []
        self.command = fake_runner(testcase, _SLEEP)
        testcase.addCleanup(self.kill_all)

    def __call__(self, job_id: str, program: str = "", *, depth: int) -> int:
        self.calls.append(job_id)
        return self._start(self.command[:-1] + [str(job_id)]).pid

    def start(self, args: list[str]) -> subprocess.Popen:
        """A sleeper with extra command-line arguments (any, not only runner-like).

        Returned only once its command line shows `args`, as spawn_runner does."""
        return self._start([sys.executable, "-c", _SLEEP, *args])

    def _start(self, args):
        proc = subprocess.Popen(args,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        wait_for_cmdline(proc.pid, list(args))
        return proc

    def kill_all(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
