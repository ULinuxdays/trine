"""Disposable processes that pass trio's runner identity check, for tests.

Never record os.getpid() as a job's runner: cancel, stop_run and the dead-runner
sweep may signal a recorded runner, and that would hit the test process itself.
"""
import subprocess
import sys

from triolib.context import wait_for_cmdline

_SLEEP = "import time; time.sleep(60)"


class LookAlikes:
    """A `spawn` stand-in: each call starts a sleeper whose command line holds
    `triolib.runner <job_id>`, records the job id and returns the sleeper's pid.
    Every sleeper is killed and reaped when the test ends."""

    def __init__(self, testcase):
        self.calls: list[str] = []
        self.procs: list[subprocess.Popen] = []
        testcase.addCleanup(self.kill_all)

    def __call__(self, job_id: str) -> int:
        self.calls.append(job_id)
        return self.start(["triolib.runner", str(job_id)]).pid

    def start(self, args: list[str]) -> subprocess.Popen:
        """A sleeper with extra command-line arguments (any, not only runner-like).

        Returned only once its command line shows `args`, as spawn_runner does."""
        proc = subprocess.Popen([sys.executable, "-c", _SLEEP, *args],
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
