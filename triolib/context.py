"""Am I running inside a trio worker, and how deep? Plus the runner identity check."""
import os
from pathlib import Path

from .config import ConfigError, canonical_tool
from .runner import pid_alive
from .store import Store

RUNNER_MODULE = "triolib.runner"
_MAX_HOPS = 4096   # a process tree is never this deep; guards against odd /proc data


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
    ancestors = None

    def nearest():
        nonlocal ancestors
        if ancestors is None:
            ancestors = runner_ancestors()
        return ancestors

    try:
        depth = int(environ["TRIO_DEPTH"])
    except (KeyError, ValueError):
        depth = len(nearest())

    job = environ.get("TRIO_JOB") or (nearest()[0] if nearest() else None)
    run = environ.get("TRIO_RUN") or (_run_of(job) if job else None)

    caller = None
    if environ.get("TRIO_CALLER"):
        try:
            caller = canonical_tool(environ["TRIO_CALLER"])
        except ConfigError:
            caller = None
    return {"depth": depth, "run": run, "job": job, "caller": caller}
