"""Am I running inside a trio worker, and how deep? Plus the runner identity check."""
import os
import re
import time
from pathlib import Path

from .config import MAX_DEPTH, ConfigError, canonical_tool
from .runner import BOOTSTRAP, RUNNER_MODULE, claimed_depth, pid_alive
from .store import Store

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
    if len(cmdline) not in (4, 5, 7) or cmdline[-2] != RUNNER_MODULE:
        return None
    if not re.fullmatch(r"j[0-9]+", cmdline[-1]):
        return None
    args = cmdline[1:-2]
    if args in (["-m"], ["-P", "-m"]):
        return cmdline[-1]
    if len(args) == 4 and args[:3] == ["-I", "-c", BOOTSTRAP] and os.path.isabs(args[3]):
        return cmdline[-1]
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
    return [job for _, job in _runner_processes(pid, read_ppid, read_cmdline)]


def _runner_processes(pid, read_ppid, read_cmdline):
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
            found.append((parent, job))
        current = parent
    return found


def read_environ(pid: int) -> bytes:
    return Path(f"/proc/{pid}/environ").read_bytes()


def worker_depth_and_job(environ=os.environ, pid=None, read_ppid=read_ppid,
                         read_cmdline=read_cmdline, read_environ=read_environ):
    """Return the depth and nearest runner's job without consulting the store."""
    runners = _runner_processes(pid, read_ppid, read_cmdline)
    depth = max(claimed_depth(environ), len(runners))
    job = None
    if runners:
        # Detached runners lose earlier ancestors. Their initial environment records
        # the caller's depth even when a tool strips the variable from its children.
        nearest, job = runners[0]
        try:
            for entry in read_environ(nearest).split(b"\0"):
                if entry.startswith(b"TRIO_DEPTH="):
                    depth = max(depth, int(entry.removeprefix(b"TRIO_DEPTH=")) + 1)
                    break
        except (OSError, ValueError):
            pass   # the ancestor count still includes this runner
    # Larger depths deny the same actions and may be too large to print.
    return min(depth, MAX_DEPTH + 1), job


def _run_of(job_id: str) -> "str | None":
    store = Store()
    try:
        job = store.get_job(job_id)
    finally:
        store.close()
    return job["run_id"] if job else None


def worker_context(environ=os.environ) -> dict:
    depth, nearest_job = worker_depth_and_job(environ)
    job = environ.get("TRIO_JOB") or nearest_job
    run = environ.get("TRIO_RUN") or (_run_of(job) if job else None)

    caller = None
    if environ.get("TRIO_CALLER"):
        try:
            caller = canonical_tool(environ["TRIO_CALLER"])
        except ConfigError:
            caller = None
    return {"depth": depth, "run": run, "job": job, "caller": caller}
