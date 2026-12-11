"""Am I running inside a trio worker, and how deep? Plus the runner identity check."""
import os
import time
from pathlib import Path

from .config import ConfigError, canonical_tool
from .runner import pid_alive
from .store import Store

RUNNER_MODULE = "triolib.runner"
_MAX_HOPS = 4096   # a process tree is never this deep; guards against odd /proc data
_CMDLINE_POLL_SECONDS = 0.005


def ppid_from_stat(stat: str) -> int:
    # The name field sits in parentheses and may itself hold spaces or ")",
    # so split after the last ")": state, then ppid.
    return int(stat.rsplit(")", 1)[1].split()[1])


def read_ppid(pid: int) -> int:
    return ppid_from_stat(Path(f"/proc/{pid}/stat").read_text())


def read_cmdline(pid: int) -> list[str]:
    raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    return raw.decode("utf-8", errors="replace").split("\0")[:-1] if raw else []


def runner_job(cmdline: list[str]) -> "str | None":
    """The job id a runner command line was started for, or None if it is not a runner's."""
    if RUNNER_MODULE in cmdline:
        i = cmdline.index(RUNNER_MODULE)
        if i + 1 < len(cmdline):
            return cmdline[i + 1]
    return None


def is_runner(pid, job_id: str, read_cmdline=read_cmdline) -> bool:
    """True only if `pid` is alive and is the runner started for `job_id`."""
    if not pid or not pid_alive(pid):
        return False
    try:
        return runner_job(read_cmdline(pid)) == str(job_id)
    except (OSError, ValueError):
        return False


def wait_for_cmdline(pid: int, tail: list[str], timeout: float = 10.0,
                     read_cmdline=read_cmdline) -> bool:
    """Wait until `pid`'s command line ends with `tail`.

    Popen returns before a new child's command line is visible in /proc, so a pid
    just started may briefly show an empty or partial one. False if the process is
    gone or `timeout` runs out first.
    """
    tail = list(tail)
    deadline = time.monotonic() + timeout
    while pid_alive(pid):
        try:
            cmdline = read_cmdline(pid)
        except OSError:
            return False
        if len(cmdline) >= len(tail) and cmdline[len(cmdline) - len(tail):] == tail:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_CMDLINE_POLL_SECONDS)
    return False


def runner_ancestors(pid=None, read_ppid=read_ppid, read_cmdline=read_cmdline) -> list[str]:
    """Job ids of ancestor processes that are trio runners, nearest first."""
    found, seen = [], set()
    current = os.getpid() if pid is None else pid
    for _ in range(_MAX_HOPS):
        try:
            parent = read_ppid(current)
            if parent <= 1 or parent in seen:
                break
            seen.add(parent)
            job = runner_job(read_cmdline(parent))
        except (OSError, ValueError, IndexError):
            break
        if job is not None:
            found.append(job)
        current = parent
    return found


def _run_of(job_id: str) -> "str | None":
    store = Store()
    try:
        job = store.get_job(job_id)
    finally:
        store.close()
    return job["run_id"] if job else None


def worker_context(environ=os.environ) -> dict:
    ancestors = runner_ancestors()
    try:
        claimed = int(environ["TRIO_DEPTH"])
    except (KeyError, ValueError):
        claimed = 0
    # The environment can only raise the depth: a worker's shell cannot reset it.
    depth = max(claimed, len(ancestors))

    job = environ.get("TRIO_JOB") or (ancestors[0] if ancestors else None)
    run = environ.get("TRIO_RUN") or (_run_of(job) if job else None)

    caller = None
    if environ.get("TRIO_CALLER"):
        try:
            caller = canonical_tool(environ["TRIO_CALLER"])
        except ConfigError:
            caller = None
    return {"depth": depth, "run": run, "job": job, "caller": caller}
