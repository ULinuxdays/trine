import errno
import os
import signal
import subprocess
import sys
import time
from unittest import mock

from helpers import TrioTestCase
from triolib import leftovers


class LeftoverTests(TrioTestCase):
    def setUp(self):
        super().setUp()
        self.job = "j" + str(os.getpid())
        self.marker = dict(TRIO_JOB=self.job, TRIO_HOME=str(self.home))

    def start(self, **changes):
        env = dict(self.marker, **changes)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env)
        self.addCleanup(child.wait, timeout=5)
        self.addCleanup(child.kill)
        return child

    def test_both_entries_must_match_exactly(self):
        target = self.start(ODD=os.fsdecode(b"\xff"))
        spared = [self.start(), self.start(TRIO_JOB=self.job + "0"),
                  self.start(TRIO_HOME=str(self.home) + "2"), self.start(TRIO_JOB="")]
        self.assertEqual(leftovers.kill_leftovers(self.job, self.home, skip=[spared[0].pid]), 1)
        self.assertEqual(target.wait(timeout=5), -signal.SIGKILL)
        self.assertTrue(all(p.poll() is None for p in spared))

    def test_own_pid_and_unreadable_or_vanished_processes(self):
        entries = [str(os.getpid()), "self", "0", "-1", "¹", "123", "456"]
        with mock.patch.object(os, "listdir", return_value=entries), \
                mock.patch("pathlib.Path.read_bytes",
                           side_effect=[PermissionError(), FileNotFoundError()]) as read:
            self.assertEqual(leftovers.kill_leftovers(self.job, self.home), 0)
            self.assertEqual(read.call_count, 2)

    def test_pidfd_unavailable(self):
        for code in (errno.ENOSYS, errno.EPERM, errno.EMFILE):
            with self.subTest(code=code):
                child = self.start()
                with mock.patch.object(os, "pidfd_open", side_effect=OSError(code, "test")):
                    count = leftovers.kill_leftovers(self.job, self.home)
                if code == errno.EMFILE:
                    self.assertEqual(count, 0)
                    self.assertIsNone(child.poll())
                else:
                    self.assertEqual(count, 1)
                    self.assertEqual(child.wait(timeout=5), -signal.SIGKILL)

    def test_marker_gone_on_second_read(self):
        child = self.start()
        env = b"\0".join(os.fsencode(f"{k}={v}") for k, v in self.marker.items())
        for error in (None, PermissionError(errno.EPERM, "test")):
            with (
                self.subTest(error=error),
                mock.patch.object(os, "listdir", return_value=[str(child.pid)]),
                mock.patch("pathlib.Path.read_bytes", side_effect=[env, b""]) as read,
                mock.patch.object(os, "pidfd_open", wraps=os.pidfd_open, side_effect=error),
                mock.patch.object(os, "kill") as kill,
                mock.patch.object(signal, "pidfd_send_signal") as send,
            ):
                self.assertEqual(leftovers.kill_leftovers(self.job, self.home), 0)
                self.assertEqual(read.call_count, 2)
                kill.assert_not_called()
                send.assert_not_called()

    def test_proc_unavailable(self):
        with mock.patch.object(os, "listdir", side_effect=PermissionError()):
            self.assertEqual(leftovers.kill_leftovers(self.job, self.home), 0)

    def test_deadline_bounds_repeated_scans(self):
        child = self.start()
        start = time.monotonic()
        with mock.patch.object(signal, "pidfd_send_signal") as send:
            self.assertEqual(leftovers.kill_leftovers(self.job, self.home, deadline=0.1), 1)
            self.assertGreater(send.call_count, 1)
        self.assertLess(time.monotonic() - start, 2)
        self.assertIsNone(child.poll())
