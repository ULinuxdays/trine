"""Find processes still carrying a finished job's environment marker.

A /proc environment read can block past the deadline on the target's mmap lock.
Deleting the state database can reuse a live job's id and marker in the same home.
"""
import errno
import os
import signal
import time
from pathlib import Path


def kill_leftovers(job_id, home, *, skip=(), deadline=5.0) -> int:
    """Kill matching processes, rescanning for late forks. Count each pid once."""
    end = time.monotonic() + deadline
    job = b"TRIO_JOB=" + os.fsencode(job_id)
    folder = b"TRIO_HOME=" + os.fsencode(home)
    excluded = {os.getpid(), *skip}
    signalled = set()

    def matches(path):
        entries = path.read_bytes().split(b"\0")
        return job in entries and folder in entries

    while time.monotonic() < end:
        try:
            names = os.listdir("/proc")
        except OSError:
            break
        found = False
        for name in names:
            if time.monotonic() >= end:
                return len(signalled)
            if not (name.isascii() and name.isdecimal() and len(name) <= 10):
                continue
            pid = int(name)
            if not 0 < pid <= 2**31 - 1 or pid in excluded:
                continue
            path = Path("/proc", name, "environ")
            try:
                if not matches(path):
                    continue
                # Pin the pid and verify again in case it was reused since the scan.
                try:
                    fd = os.pidfd_open(pid)
                except OSError as exc:
                    if exc.errno not in (errno.ENOSYS, errno.EPERM):
                        continue
                    fd = None
                try:
                    if matches(path):
                        found = True
                        if fd is None:   # a small pid reuse window without pidfds
                            os.kill(pid, signal.SIGKILL)
                        else:
                            signal.pidfd_send_signal(fd, signal.SIGKILL)
                        signalled.add(pid)
                finally:
                    if fd is not None:
                        os.close(fd)
            except OSError:   # private, exited, or disappeared between operations
                continue
        if not found:
            break
        time.sleep(max(0, min(0.01, end - time.monotonic())))
    return len(signalled)
