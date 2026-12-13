import json
import os
import subprocess
import sys
import time
from pathlib import Path

from helpers import TrioTestCase
from lookalike import LookAlikes, fake_runner
from triolib import context
from triolib.cli import _refuse_workers
from triolib.config import MAX_DEPTH
from triolib.context import is_runner, runner_ancestors, worker_context
from triolib.jobs import Jobs, TrioError
from triolib.store import Store

REPO = Path(__file__).resolve().parent.parent


def fake_proc(parents: dict, cmdlines: dict):
    def read_ppid(pid):
        if pid not in parents:
            raise OSError("gone")
        return parents[pid]

    def read_cmdline(pid):
        if pid not in cmdlines:
            raise OSError("gone")
        return cmdlines[pid]

    return read_ppid, read_cmdline


class RunnerAncestorsTests(TrioTestCase):
    def test_finds_runner_in_chain(self):
        rp, rc = fake_proc({10: 20, 20: 30, 30: 1},
                           {10: ["bash"], 20: ["python3", "-P", "-m", "triolib.runner", "j7"],
                            30: ["sshd"]})
        self.assertEqual(runner_ancestors(10, read_ppid=rp, read_cmdline=rc), ["j7"])

    def test_nearest_first(self):
        rp, rc = fake_proc({10: 20, 20: 30, 30: 1},
                           {20: ["python3", "-P", "-m", "triolib.runner", "j7"],
                            30: ["python3", "-P", "-m", "triolib.runner", "j2"]})
        self.assertEqual(runner_ancestors(10, read_ppid=rp, read_cmdline=rc), ["j7", "j2"])

    def test_none(self):
        rp, rc = fake_proc({10: 20, 20: 30, 30: 1},
                           {20: ["bash"], 30: ["sshd"]})
        self.assertEqual(runner_ancestors(10, read_ppid=rp, read_cmdline=rc), [])

    def test_stops_on_read_error(self):
        rp, rc = fake_proc({10: 20}, {})   # pid 20 cannot be read at all
        self.assertEqual(runner_ancestors(10, read_ppid=rp, read_cmdline=rc), [])

    def test_stops_on_cycle(self):
        rp, rc = fake_proc({10: 20, 20: 30, 30: 20},
                           {20: ["python3", "-P", "-m", "triolib.runner", "j1"], 30: ["x"]})
        self.assertEqual(runner_ancestors(10, read_ppid=rp, read_cmdline=rc), ["j1"])

    def test_default_readers_on_this_process(self):
        self.assertEqual(context.read_ppid(os.getpid()), os.getppid())
        proc = LookAlikes(self).start(["a b", "triolib.runner", "j1"])
        self.assertEqual(context.read_cmdline(proc.pid)[-3:], ["a b", "triolib.runner", "j1"])
        self.assertEqual(runner_ancestors(), [])

    def test_ppid_parsing_copes_with_odd_names(self):
        self.assertEqual(context.ppid_from_stat("123 (a) b (c)) S 77 1 1 0"), 77)
        self.assertEqual(context.ppid_from_stat("5 (my prog) R 9 0"), 9)


class IsRunnerTests(TrioTestCase):
    def test_runner_requires_the_runner_command(self):
        old = ["python3", "-P", "-m", "triolib.runner", "j7"]
        for flags in (["-m"], ["-P", "-m"], ["-I", "-c", context.BOOTSTRAP, "/pkg"]):
            cmd = ["/bin/custom", *flags, "triolib.runner", "j7"]
            with self.subTest(cmd=cmd):
                self.assertEqual(context.runner_job(cmd), "j7")
                rp, rc = fake_proc({10: 20, 20: 1}, {20: cmd})
                self.assertEqual(runner_ancestors(10, read_ppid=rp, read_cmdline=rc), ["j7"])
        for cmd in [old + ["extra"], old[:-1] + ["other"], old[2:],
                    ["python3", "-m", "other", "j7"],
                    ["python3", "-I", "-c", context.BOOTSTRAP, "pkg", "triolib.runner", "j7"],
                    ["python3", "-I", "-c", "pass", "/pkg", "triolib.runner", "j7"]]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(context.runner_job(cmd))

    def test_identity(self):
        look = LookAlikes(self)
        pid = look("j4", depth=0)
        self.assertTrue(is_runner(pid, "j4"))
        self.assertFalse(is_runner(pid, "j5"))
        other = look.start(["something", "j4"]).pid
        self.assertFalse(is_runner(other, "j4"))
        self.assertFalse(is_runner(os.getpid(), "j4"))
        self.assertFalse(is_runner(999999999, "j4"))
        self.assertFalse(is_runner(None, "j4"))

    def test_dead_lookalike_is_not_a_runner(self):
        look = LookAlikes(self)
        pid = look("j4", depth=0)
        look.kill_all()
        self.assertFalse(is_runner(pid, "j4"))


    def test_lookalikes_are_identifiable_at_once(self):
        # Regression: a just-started process's command line may be empty or partial
        # for a while after Popen returns; a look-alike must already pass is_runner.
        look = LookAlikes(self)
        misses = []
        for i in range(150):
            pid = look(f"j{i}", depth=0)
            if not is_runner(pid, f"j{i}"):
                misses.append(i)
        look.kill_all()
        self.assertEqual(misses, [], f"{len(misses)} of 150 not identifiable at once")


class WaitForCmdlineTests(TrioTestCase):
    def test_returns_true_once_the_tail_appears(self):
        seen = iter([[], [], ["python", "-c"], ["python", "-m", "triolib.runner", "j7"]])
        calls = []

        def reader(pid):
            calls.append(pid)
            return next(seen)

        self.assertTrue(context.wait_for_cmdline(os.getpid(), ["triolib.runner", "j7"],
                                         read_cmdline=reader))
        self.assertEqual(len(calls), 4)

    def test_times_out(self):
        start = time.monotonic()
        self.assertFalse(context.wait_for_cmdline(os.getpid(), ["triolib.runner", "j7"], timeout=0.05,
                                          read_cmdline=lambda pid: []))
        self.assertTrue(0.05 <= time.monotonic() - start < 1, time.monotonic() - start)

    def test_dead_process_returns_false_at_once(self):
        calls = []

        def reader(pid):
            calls.append(pid)
            return []

        start = time.monotonic()
        self.assertFalse(context.wait_for_cmdline(999999999, ["triolib.runner", "j7"],
                                          read_cmdline=reader))
        self.assertLess(time.monotonic() - start, 1)
        self.assertLessEqual(len(calls), 1)

    def test_vanished_process_is_not_an_error(self):
        def reader(pid):
            raise OSError("gone")

        self.assertFalse(context.wait_for_cmdline(os.getpid(), ["triolib.runner", "j7"], timeout=0.5,
                                          read_cmdline=reader))

    def test_tail_must_be_at_the_end(self):
        self.assertFalse(context.wait_for_cmdline(
            os.getpid(), ["triolib.runner", "j7"], timeout=0.05,
            read_cmdline=lambda pid: ["x", "triolib.runner", "j7", "extra"]))


class WorkerContextTests(TrioTestCase):
    def test_from_environment(self):
        env = {"TRIO_DEPTH": "1", "TRIO_RUN": "r1", "TRIO_JOB": "j2", "TRIO_CALLER": "agy"}
        self.assertEqual(worker_context(env),
                         {"depth": 1, "run": "r1", "job": "j2", "caller": "antigravity"})

    def test_top_level(self):
        self.assertEqual(worker_context({}),
                         {"depth": 0, "run": None, "job": None, "caller": None})

    def test_bad_depth_and_unknown_caller(self):
        self.assertEqual(worker_context({"TRIO_DEPTH": "lots", "TRIO_CALLER": "gpt"}),
                         {"depth": 0, "run": None, "job": None, "caller": None})

    def test_falls_back_to_runner_ancestor(self):
        store = Store()
        store.create_run(cwd="/x", task="t")
        store.create_run(cwd="/x", task="t")
        store.create_job(run_id="r2", tool="codex", role="worker")
        store.close()
        inner = ("import json; from triolib.context import worker_context; "
                 "print(json.dumps(worker_context()))")
        outer = ("import subprocess, sys; "
                 f"sys.exit(subprocess.run([sys.executable, '-c', {inner!r}]).returncode)")
        env = {k: v for k, v in os.environ.items() if not k.startswith("TRIO_")}
        env.update(TRIO_HOME=os.environ["TRIO_HOME"], PYTHONPATH=str(REPO))
        out = subprocess.run(fake_runner(self, outer),
                             env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout),
                         {"depth": 1, "run": "r2", "job": "j1", "caller": None})

    def depth_under_runner(self, trio_depth, runner_depth=None):
        """Set the runner's initial depth independently of the child's claim."""
        inner = ("from triolib.context import worker_context; "
                 "print(worker_context()['depth'])")
        child = {} if trio_depth is None else {"TRIO_DEPTH": trio_depth}
        outer = ("import os, subprocess, sys; "
                 "os.environ.pop('TRIO_DEPTH', None); "
                 f"os.environ.update({child!r}); "
                 f"sys.exit(subprocess.run([sys.executable, '-c', {inner!r}]).returncode)")
        env = {k: v for k, v in os.environ.items() if not k.startswith("TRIO_")}
        env.update(TRIO_HOME=os.environ["TRIO_HOME"], PYTHONPATH=str(REPO),
                   TRIO_JOB="j1", TRIO_RUN="r1")
        if runner_depth is not None:
            env["TRIO_DEPTH"] = runner_depth
        out = subprocess.run(fake_runner(self, outer),
                             env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return int(out.stdout)

    def test_stripped_environment_still_reaches_depth_limit(self):
        self.write_config(top_toml="max_depth = 2")
        depth = self.depth_under_runner(None, runner_depth="1")
        self.assertEqual(depth, 2)
        jobs = Jobs(depth=depth, spawn=LookAlikes(self))
        self.addCleanup(jobs.store.close)
        with self.assertRaisesRegex(TrioError, "depth 2"):
            jobs.start("r1", "claude", "task")

    def test_nearest_runner_sets_a_floor(self):
        rp, rc = fake_proc({10: 20, 20: 30, 30: 1},
                           {20: ["python3", "-m", "triolib.runner", "j7"],
                            30: ["python3", "-m", "triolib.runner", "j2"]})

        def environ(pid):
            self.assertEqual(pid, 20)
            return b"XTRIO_DEPTH=8\0TRIO_DEPTH=3\0OTHER=\xff\0"

        for claim, expected in [("0", 4), ("-9", 4), ("12", MAX_DEPTH + 1)]:
            with self.subTest(expected=expected):
                env = {"TRIO_DEPTH": claim}
                self.assertEqual(context.worker_depth_and_job(env, 10, rp, rc, environ),
                                 (expected, "j7"))

        huge = {"TRIO_DEPTH": "9" * 5000}
        depth, _ = context.worker_depth_and_job(huge, 10, rp, rc, environ)
        self.assertEqual(depth, 4)

    def test_enormous_depth_gives_short_worker_refusals(self):
        self.write_config(top_toml=f"max_depth = {MAX_DEPTH}")
        huge = "9" * 4300
        for source in ("runner", "process"):
            with self.subTest(source=source):
                rp, rc = fake_proc({10: 20 if source == "runner" else 1, 20: 1},
                                   {20: ["python3", "-m", "triolib.runner", "j7"]})
                env = {"TRIO_DEPTH": huge} if source == "process" else {}
                depth, _ = context.worker_depth_and_job(
                    env, 10, rp, rc, lambda pid: f"TRIO_DEPTH={huge}\0".encode())
                self.assertEqual(depth, MAX_DEPTH + 1)
                jobs = Jobs(depth=depth, spawn=LookAlikes(self))
                self.addCleanup(jobs.store.close)
                with self.assertRaisesRegex(TrioError, f"depth {depth}") as cli_error:
                    _refuse_workers(depth, MAX_DEPTH)
                with self.assertRaisesRegex(TrioError, f"depth {depth}") as job_error:
                    jobs.start("r1", "claude", "task")
                for error in (cli_error, job_error):
                    self.assertLess(len(str(error.exception)), 120)

    def test_runner_depth_increments_up_to_ceiling(self):
        rp, rc = fake_proc({10: 20, 20: 1}, {20: ["python3", "-m", "triolib.runner", "j7"]})
        for value in (0, 1, 2, MAX_DEPTH, MAX_DEPTH + 5):
            with self.subTest(value=value):
                depth, _ = context.worker_depth_and_job(
                    {}, 10, rp, rc, lambda pid: f"TRIO_DEPTH={value}\0".encode())
                self.assertEqual(depth, value + 1 if value <= MAX_DEPTH else MAX_DEPTH + 1)

    def test_runner_count_is_capped(self):
        parents = {pid: pid - 1 for pid in range(2, MAX_DEPTH + 5)}
        rp, rc = fake_proc(parents, {pid: ["python3", "-m", "triolib.runner", f"j{pid}"]
                                     for pid in parents})
        depth, _ = context.worker_depth_and_job({}, max(parents), rp, rc, lambda pid: b"")
        self.assertEqual(depth, MAX_DEPTH + 1)

    def test_missing_or_invalid_runner_depth_preserves_count_and_claim(self):
        rp, rc = fake_proc({10: 20, 20: 30, 30: 1},
                           {20: ["python3", "-m", "triolib.runner", "j7"],
                            30: ["python3", "-m", "triolib.runner", "j2"]})

        def unreadable(pid):
            raise PermissionError()

        for reader in (unreadable, lambda pid: b"", lambda pid: b"TRIO_DEPTH=oops\0"):
            for claim, expected in [("0", 2), ("5", 5)]:
                env = {"TRIO_DEPTH": claim}
                self.assertEqual(context.worker_depth_and_job(env, 10, rp, rc, reader),
                                 (expected, "j7"))

    def test_environment_cannot_lower_depth_below_runner_ancestors(self):
        self.assertEqual(self.depth_under_runner("0"), 1)
        self.assertEqual(self.depth_under_runner("-3"), 1)
        self.assertEqual(self.depth_under_runner("junk"), 1)

    def test_environment_may_raise_depth(self):
        self.assertEqual(self.depth_under_runner("2"), 2)

    def test_negative_depth_at_top_level_is_zero(self):
        self.assertEqual(worker_context({"TRIO_DEPTH": "-1"})["depth"], 0)
