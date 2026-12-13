import contextlib
import datetime
import errno
import io
import json
import os
import re
import resource
import signal
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from unittest import mock

from fake_env import isolate_fake_env
from helpers import TrioTestCase, damage_database, plant_decoys
from lookalike import LookAlikes
from triolib import __version__, cli
from triolib.cli import main
from triolib.config import load_config
from triolib.jobs import Jobs
from triolib.runner import pid_alive
from triolib.store import Store
from triolib.usage import Usage

REPO = Path(__file__).resolve().parent.parent
TRIO = REPO / "trio"
TIMEOUT = 60
CHECK_REPLY = {"match": "Check this work", "structured": {"ok": True, "issues": []},
               "text": '{"ok": true, "issues": []}'}
DOER_REPLY = {"match": "write hello", "text": "hello written to hello.txt"}
BAD_CHECK = {"match": "Check this work", "structured": {"ok": False, "issues": ["typo"]}}
BAD_RECHECK = {"match": "check it again", "structured": {"ok": False, "issues": ["typo"]}}
RESERVED = ("run r1 has no budget left to hand out: the rest of its ceiling is reserved by jobs "
            "still running; wait for one to finish")
CANNOT_CONTINUE = ("; this run cannot be continued from the terminal: "
                   "start it again with a higher --cap · ")
WORKER_CHANGE_REFUSAL = ("this agent is a trio worker (depth 1); "
                         "workers cannot change runs or the installation")


def wait_for(check, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return check()


class CliTestCase(TrioTestCase):
    def setUp(self):
        super().setUp()
        isolate_fake_env(self)
        self.write_config()
        self.work = self.tmp / "work"
        self.work.mkdir()
        os.environ["FAKE_REPLIES"] = json.dumps([CHECK_REPLY, DOER_REPLY])
        self.addCleanup(self.kill_leftovers)   # runs last: only matters after a failure
        self.addCleanup(self.assert_nothing_left)

    def env(self, **extra):
        return {**os.environ, **extra}

    def trio(self, *args, stdin=None, **extra_env):
        return subprocess.run([str(TRIO), *args], cwd=self.work, env=self.env(**extra_env),
                              input=stdin, capture_output=True, text=True, timeout=TIMEOUT)

    def ok(self, *args, **extra_env):
        out = self.trio(*args, **extra_env)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(out.stderr, "")
        return out.stdout

    def fails(self, *args, **extra_env):
        out = self.trio(*args, **extra_env)
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertTrue(out.stderr.startswith("trio: "), out.stderr)
        self.assertNotIn("Traceback", out.stderr)
        return out.stderr

    def calls(self):
        if not self.fake_log.exists():
            return []
        return [json.loads(line) for line in self.fake_log.read_text().splitlines()]

    def store(self):
        store = Store()
        self.addCleanup(store.close)
        return store

    def leftovers(self):
        """Fakes, runners and trio commands started by this test and still alive."""
        marker = f"FAKE_LOG={self.fake_log}".encode()
        kinds = (b"fake_tool.py", b"triolib.runner", str(TRIO).encode())
        found = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit() or int(proc.name) == os.getpid():
                continue
            try:
                env = (proc / "environ").read_bytes().split(b"\0")
                cmdline = (proc / "cmdline").read_bytes()
            except OSError:
                continue
            if marker in env and any(k in cmdline for k in kinds) and pid_alive(int(proc.name)):
                found.append((int(proc.name), cmdline))
        return found

    def kill_leftovers(self):
        for pid, _ in self.leftovers():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    def assert_nothing_left(self):
        self.assertTrue(wait_for(lambda: not self.leftovers(), 15), self.leftovers())


class RunTests(CliTestCase):
    def test_blank_task(self):
        for task in ("", "   "):
            self.assertEqual(self.fails("run", task),
                             "trio: the task is empty; say what the team should do\n")
        self.assertIsNone(self.store().get_run("r1"))

    def test_status_shows_idle_for_an_active_run_without_live_jobs(self):
        self.store().create_run(cwd=str(self.tmp), task="t")
        self.assertEqual(self.ok("status", "r1").splitlines()[0].split(" · ")[3], "idle")
        self.assertEqual(self.ok("status").splitlines()[0].split(" · ")[3], "idle")
        self.assertEqual(self.store().get_run("r1")["status"], "active")
        self.ok("stop", "r1")
        self.assertEqual(self.ok("status", "r1").splitlines()[0].split(" · ")[3], "stopped")

    def test_pair_fenced_verdict(self):
        replies = [{"match": "Check this work", "text": "```json\n" + CHECK_REPLY["text"] + "\n```"},
                   DOER_REPLY]
        out = self.ok("run", "--mode", "pair", "write hello", FAKE_REPLIES=json.dumps(replies))
        self.assertIn("done · used", out)
        self.assertEqual(len(self.calls()), 2)

    def test_pair_junk_twice(self):
        replies = [{"match": "Check this work", "text": "junk"}, DOER_REPLY, {"text": "junk"}]
        out = self.trio("run", "--mode", "pair", "write hello", FAKE_REPLIES=json.dumps(replies))
        self.assertIn("checker returned no verdict", out.stdout)
        self.assertEqual([c["tool"] for c in self.calls()], ["claude", "codex", "codex"])

    def test_pair_run_then_status_log_and_stop(self):
        out = self.trio("run", "--mode", "pair", "--spend", "low", "write hello")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        lines = out.stdout.splitlines()
        self.assertEqual(lines[0], "run r1 · pair · low · ceiling 300k")
        self.assertTrue(lines[-1].startswith("done · used "), lines)
        self.assertIn("hello written to hello.txt", out.stdout)

        doer, checker = self.calls()
        self.assertEqual(doer["tool"], "claude")
        self.assertIn(["--permission-mode", "auto"], _pairs(doer["argv"]))
        self.assertIn(["--effort", "low"], _pairs(doer["argv"]))
        self.assertEqual(doer["cwd"], str(self.work))
        self.assertEqual(checker["tool"], "codex")
        self.assertIn(["-s", "read-only"], _pairs(checker["argv"]))
        self.assertIn("model_reasoning_effort=medium", checker["argv"])

        status = self.ok("status", "r1").splitlines()
        self.assertEqual(status[0], "run r1 · pair · low · done · ceiling 300k")
        self.assertRegex(status[1], r"^j1 claude worker@low done \d+$")
        self.assertRegex(status[2], r"^j2 codex checker@medium done \d+$")
        self.assertTrue(status[3].startswith("used "), status)

        log = self.ok("log", "j1")
        self.assertIn("hello written to hello.txt", log)
        self.assertIn("raw output: ", log)
        self.assertTrue(log.splitlines()[-1].endswith("logs/j1.log"), log)

        self.assertEqual(self.ok("stop", "r1"), "run r1 stopped\n")
        self.assertIn("· stopped ·", self.ok("status", "r1").splitlines()[0])

    def test_run_from_a_folder_with_decoys(self):
        plant_decoys(self.work)
        keep = str(self.tmp / "keep")
        out = self.ok("run", "--mode", "pair", "write hello", PYTHONPATH=keep)
        self.assertTrue(out.splitlines()[-1].startswith("done · "), out)
        self.assertEqual([c["pythonpath"] for c in self.calls()], [keep, keep])

    def test_run_ignores_an_empty_or_dot_pythonpath_entry(self):
        plant_decoys(self.work)
        keep = self.tmp / "keep"
        keep.mkdir()
        for value in (os.pathsep + str(keep), ".", str(keep) + os.pathsep):
            self.fake_log.unlink(missing_ok=True)
            out = self.trio("run", "--mode", "pair", "write hello", PYTHONPATH=value)
            self.assertEqual((out.returncode, out.stderr), (0, ""), value + out.stdout)
            self.assertTrue(out.stdout.splitlines()[-1].startswith("done · "), out.stdout)
            self.assertEqual([c["pythonpath"] for c in self.calls()], [value, value])

    def test_other_commands_ignore_an_empty_or_dot_pythonpath_entry(self):
        plant_decoys(self.work)
        for value in (os.pathsep + str(self.tmp), "."):
            for args in (["status"], ["--version"]):
                out = self.trio(*args, PYTHONPATH=value)
                self.assertNotIn("Traceback", out.stderr)
                self.assertNotIn("decoy", out.stderr)
                self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_mcp_ignores_an_empty_pythonpath_entry(self):
        plant_decoys(self.work)
        msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        out = self.trio("mcp", stdin=msg + "\n", PYTHONPATH=os.pathsep)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr, "")
        self.assertIn("result", json.loads(out.stdout.splitlines()[0]))

    def test_progress_lines_come_before_the_final_line(self):
        out = self.ok("run", "--mode", "pair", "write hello")
        lines = out.splitlines()
        self.assertIn("j1 claude worker@low started", lines)
        self.assertLess(lines.index("j1 claude worker@low started"), len(lines) - 1)

    def test_cap_stops_the_run_and_cap_raises_it(self):
        out = self.trio("run", "--mode", "pair", "--cap", "1", "x")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        run_id = re.match(r"run (r\d+) · pair · low · ceiling 1$", out.stdout.splitlines()[0])[1]
        stopped = [ln for ln in out.stdout.splitlines() if ln.startswith("stopped: ")]
        self.assertEqual(len(stopped), 1, out.stdout)
        self.assertRegex(stopped[0], rf"^stopped: run {run_id} is at its ceiling \(\d+ of 1 "
                                     r"tokens used\)" + re.escape(CANNOT_CONTINUE) + "used ")
        self.assertNotIn("trio cap", out.stdout)
        self.assertEqual(out.stdout.splitlines()[-1], stopped[0])

        self.assertEqual(self.ok("cap", run_id, "500k"), f"run {run_id} · ceiling 500k\n")
        self.assertIn("ceiling 500k", self.ok("status", run_id).splitlines()[0])

    def run_with(self, result):
        """`trio run` in-process with the flow's result given; returns (exit status, lines)."""
        out = io.StringIO()
        with mock.patch.object(cli, "run_mode", return_value=result), \
                contextlib.redirect_stdout(out):
            code = main(["run", "--mode", "pair", "x"])
        return code, out.getvalue().splitlines()

    def test_budget_stops_say_the_run_cannot_go_on(self):
        for reason in (RESERVED, "run r1 is at its ceiling (300000 of 300000 tokens used)"):
            code, lines = self.run_with({"status": "stopped", "summary": "", "reason": reason,
                                         "budget": True})
            self.assertEqual(code, 1)
            self.assertTrue(lines[-1].startswith(f"stopped: {reason}{CANNOT_CONTINUE}used 0 of "),
                            lines)
            self.assertNotIn("trio cap", "\n".join(lines))

    def test_other_stops_say_only_the_reason(self):
        code, lines = self.run_with({"status": "stopped", "summary": "",
                                     "reason": "job j1 on claude failed: boom"})
        self.assertEqual((code, lines[-1]),
                         (1, "stopped: job j1 on claude failed: boom · used 0 of 300k"))

    def test_unresolved_run_exits_three(self):
        os.environ["FAKE_REPLIES"] = json.dumps([BAD_CHECK, BAD_RECHECK, DOER_REPLY])
        out = self.trio("run", "--mode", "pair", "write hello")
        self.assertEqual(out.returncode, 3, out.stdout + out.stderr)
        lines = out.stdout.splitlines()
        self.assertTrue(lines[-1].startswith("done, unresolved · used "), lines)
        self.assertEqual(lines[-2], "Unresolved: typo")
        self.assertEqual(self.store().get_run("r1")["status"], "done")

    def test_missing_program_is_found_before_anything_is_paid_for(self):
        self.config_file.write_text(self.config_file.read_text().replace(
            str(cli_fakes("agy")), "/nonexistent/agy"))
        self.assertEqual(self.fails("run", "--mode", "relay", "write hello"),
                         "trio: antigravity is on this team but its program '/nonexistent/agy' "
                         "was not found; install it or choose the team with --manager / --workers\n")
        self.assertEqual((self.calls(), self.store().list_runs()), ([], []))
        self.assertTrue(self.ok("run", "--mode", "pair", "--workers", "codex", "write hello")
                        .splitlines()[-1].startswith("done · "))
        self.fake_log.unlink()
        # a pair does not start antigravity, so it runs with the default team
        self.assertTrue(self.ok("run", "--mode", "pair", "write hello")
                        .splitlines()[-1].startswith("done · "))

    def test_bad_token_counts(self):
        for cap in ("inf", "nan", "1e999", "0.4"):
            self.assertIn("bad token count", self.fails("run", "--cap", cap, "x"))
        self.store().create_run(cwd=str(self.work), task="t", ceiling=5)
        self.assertIn("bad token count", self.fails("cap", "r1", "inf"))
        self.assertEqual(self.store().get_run("r1")["ceiling"], 5)

    def test_manager_workers_and_cwd(self):
        other = self.tmp / "elsewhere"
        other.mkdir()
        out = self.ok("run", "--mode", "pair", "--manager", "codex", "--workers", "agy,claude",
                      "--cwd", str(other), "write hello")
        self.assertTrue(out.splitlines()[-1].startswith("done · "), out)
        self.assertEqual([c["tool"] for c in self.calls()], ["codex", "antigravity"])
        self.assertEqual({c["cwd"] for c in self.calls()}, {str(other)})

    def test_no_ceiling(self):
        out = self.ok("run", "--mode", "pair", "--spend", "max", "write hello")
        self.assertEqual(out.splitlines()[0], "run r1 · pair · max · ceiling none")

    def test_unknown_mode(self):
        self.assertIn("available:", self.fails("run", "--mode", "nope", "x"))
        self.assertEqual(self.calls(), [])

    def test_worker_cannot_run(self):
        self.assertIn("workers cannot start", self.fails("run", "x", TRIO_DEPTH="1"))
        self.assertEqual(self.calls(), [])

    def test_bad_arguments(self):
        self.assertIn("empty", self.fails("run", "  "))
        self.assertIn("500k", self.fails("run", "--cap", "lots", "x"))
        missing = self.tmp / "missing"
        self.assertIn(str(missing), self.fails("run", "--cwd", str(missing), "x"))
        self.assertIn("unknown tool", self.fails("run", "--workers", "gpt", "x"))
        self.assertIn("spend", self.fails("run", "--spend", "lots", "x"))
        usage = self.trio("run")
        self.assertEqual(usage.returncode, 2)
        self.assertNotIn("Traceback", usage.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.store().list_runs(), [])


def answer(match, text=None, structured=None):
    entry = {"match": match}
    if text is not None:
        entry["text"] = text
    if structured is not None:
        entry["structured"] = structured
    return entry


class FlowTests(CliTestCase):
    """Each flow end to end through the command, with the real Jobs, runner and fakes."""

    def run_flow(self, mode, replies):
        os.environ["FAKE_REPLIES"] = json.dumps(replies)
        out = self.trio("run", "--mode", mode, "build the thing")
        jobs = [(j["id"], j["tool"], j["role"], j["status"]) for j in self.store().list_jobs("r1")]
        return out, jobs

    def assert_done(self, out, summary):
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(out.stderr, "")
        lines = out.stdout.splitlines()
        self.assertEqual(lines[-2], summary)
        self.assertRegex(lines[-1], r"^done · used \d+k? of 300k \(")
        self.assertNotIn("estimated", lines[-1])   # replies to Codex are metered, not guessed

    def test_lead(self):
        plan = {"done": False, "summary": "", "followups": [],
                "new_tasks": [{"tool": "codex", "task": "part A"},
                              {"tool": "antigravity", "task": "part B"}]}
        out, jobs = self.run_flow("lead", [
            answer("fixed A", structured={"done": True, "summary": "all built",
                                          "followups": [], "new_tasks": []}),
            answer("fix A", text="fixed A"),
            answer("Your workers have finished", structured={
                "done": False, "summary": "nearly", "followups": [{"job": "j2", "message": "fix A"}],
                "new_tasks": []}),
            answer("Plan this task", structured=plan)])
        self.assertEqual(jobs, [("j1", "claude", "manager", "done"),
                                ("j2", "codex", "worker", "done"),
                                ("j3", "antigravity", "worker", "done"),
                                ("j4", "claude", "manager", "done"),
                                ("j5", "codex", "worker", "done"),
                                ("j6", "claude", "manager", "done")])
        self.assert_done(out, "all built")
        self.assertIn("j4 review: 1 follow-ups, 0 new tasks", out.stdout.splitlines())
        schemas = []
        for call in self.calls():
            if call["tool"] == "claude" and "--json-schema" in call["argv"]:
                schemas.append(call["argv"][call["argv"].index("--json-schema") + 1])
        self.assertEqual(len(schemas), 3)   # the plan and two reviews
        self.assertEqual(len(set(schemas)), 1, schemas)

    def test_lead_keeps_tasks_on_the_team(self):
        plan = {"done": False, "summary": "", "followups": [],
                "new_tasks": [{"tool": "antigravity", "task": "part A"},
                              {"tool": "claude", "task": "part B"}]}
        os.environ["FAKE_REPLIES"] = json.dumps([
            answer("Your workers have finished", structured={
                "done": True, "summary": "all built", "followups": [], "new_tasks": []}),
            answer("Plan this task", structured=plan)])
        out = self.trio("run", "--mode", "lead", "--workers", "codex", "build the thing")
        jobs = [(j["id"], j["tool"], j["role"]) for j in self.store().list_jobs("r1")]
        self.assertEqual(jobs, [("j1", "claude", "manager"), ("j2", "codex", "worker"),
                                ("j3", "codex", "worker"), ("j4", "claude", "manager")])
        self.assert_done(out, "all built")

    def test_council(self):
        out, jobs = self.run_flow("council", [
            answer("Three agents answered", text="the merged answer"),
            answer("Here are the other two answers", text="revised answer")])
        self.assertEqual(jobs, [("j1", "claude", "worker", "done"),
                                ("j2", "codex", "worker", "done"),
                                ("j3", "antigravity", "worker", "done"),
                                ("j4", "claude", "worker", "done"),
                                ("j5", "codex", "worker", "done"),
                                ("j6", "antigravity", "worker", "done"),
                                ("j7", "claude", "manager", "done")])
        self.assert_done(out, "the merged answer")
        self.assertEqual(self.store().get_run("r1")["status"], "done")

    def test_relay(self):
        bad = {"ok": False, "issues": ["missing test"]}
        out, jobs = self.run_flow("relay", [
            answer("check it again", structured={"ok": True, "issues": []}),
            answer("Check this work", structured=bad),
            answer("A checker found these issues", text="built it, with the test"),
            answer("Write a plan", text="the plan"),
            answer("Carry out this plan", text="built it")])
        self.assertEqual(jobs, [("j1", "claude", "manager", "done"),
                                ("j2", "antigravity", "worker", "done"),
                                ("j3", "codex", "checker", "done"),
                                ("j4", "antigravity", "worker", "done"),
                                ("j5", "codex", "checker", "done")])
        self.assert_done(out, "built it, with the test")
        lines = out.stdout.splitlines()
        self.assertIn("j3 verdict: 1 issue(s): missing test", lines)
        self.assertIn("j5 verdict: ok", lines)


class InterruptTests(CliTestCase):
    def test_sigquit_stops_the_run(self):
        self.interrupt(signal.SIGQUIT)

    def interrupt(self, *signals):
        def reset_signals():
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            for sig in (signal.SIGHUP, signal.SIGQUIT):
                signal.signal(sig, signal.SIG_DFL)

        proc = subprocess.Popen([str(TRIO), "run", "--mode", "pair", "write hello"],
                                cwd=self.work, env=self.env(FAKE_DELAY="20"),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                preexec_fn=reset_signals)
        self.addCleanup(_kill, proc)
        lines = []

        def read():
            for line in iter(proc.stdout.readline, ""):
                lines.append(line)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        store = self.store()
        self.assertTrue(wait_for(lambda: (store.get_job("j1") or {}).get("status") == "running",
                                 TIMEOUT))
        # Progress reaches a pipe while the run is still going.
        self.assertTrue(wait_for(lambda: "j1 claude worker@low started\n" in lines, TIMEOUT))
        for sig in signals:
            proc.send_signal(sig)
        self.assertEqual(proc.wait(timeout=TIMEOUT), 130)
        reader.join(TIMEOUT)
        self.assertEqual(proc.stderr.read(), "")
        proc.stderr.close()
        proc.stdout.close()
        self.assertTrue(lines[-1].startswith("stopped: interrupted · used "), lines)
        self.assertEqual(store.get_run("r1")["status"], "stopped")
        self.assertEqual(store.get_job("j1")["status"], "cancelled")
        self.assertEqual(self.leftovers(), [])

    def test_sigint_stops_the_run(self):
        self.interrupt(signal.SIGINT)

    def test_sigterm_stops_the_run(self):
        self.interrupt(signal.SIGTERM)

    def test_sighup_stops_the_run(self):
        self.interrupt(signal.SIGHUP)

    def test_sighup_is_left_alone_when_inherited_as_ignored(self):
        proc = subprocess.Popen([str(TRIO), "run", "--mode", "pair", "write hello"],
                                cwd=self.work, env=self.env(FAKE_DELAY="3"),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
        self.addCleanup(_kill, proc)
        store = self.store()
        self.assertTrue(wait_for(lambda: (store.get_job("j1") or {}).get("status") == "running",
                                 TIMEOUT))
        proc.send_signal(signal.SIGHUP)
        out, err = proc.communicate(timeout=TIMEOUT)
        self.assertEqual((proc.returncode, err), (0, ""), out)
        self.assertTrue(out.splitlines()[-1].startswith("done · "), out)
        self.assertEqual(store.get_run("r1")["status"], "done")

    def test_quiet_line_survives_a_dead_terminal(self):
        with mock.patch.object(cli, "say", side_effect=OSError(errno.EIO, "Input/output error")), \
                mock.patch.object(cli, "_silence_stdout") as silence:
            cli._say_quietly("stopped: interrupted")
        silence.assert_called_once_with()

    def test_signal_while_the_run_is_created_still_stops_it(self):
        real = Jobs.start_run

        def start_run(jobs, *args, **kw):
            run = real(jobs, *args, **kw)
            os.kill(os.getpid(), signal.SIGINT)
            return run
        out = io.StringIO()
        with mock.patch.object(Jobs, "start_run", autospec=True, side_effect=start_run), \
                contextlib.redirect_stdout(out):
            self.assertEqual(main(["run", "--mode", "pair", "write hello"]), 130)
        self.assertEqual(self.store().get_run("r1")["status"], "stopped")
        self.assertEqual(self.store().list_jobs("r1"), [])
        self.assertTrue(out.getvalue().splitlines()[-1].startswith("stopped: interrupted · "))

    def test_second_signal_cannot_cut_the_clean_up_short(self):
        self.interrupt(signal.SIGINT, signal.SIGINT)

    def test_handler_ignores_further_signals_before_raising(self):
        saved = {sig: signal.getsignal(sig) for sig in cli.STOP_SIGNALS}
        try:
            with self.assertRaises(KeyboardInterrupt):
                cli._interrupt(signal.SIGINT, None)
            for sig in saved:
                self.assertEqual(signal.getsignal(sig), signal.SIG_IGN)
        finally:
            for sig, handler in saved.items():
                signal.signal(sig, handler)

    def test_clean_up_survives_a_transaction_left_open(self):
        store = self.store()
        jobs = Jobs(store=store, config=load_config(), spawn=LookAlikes(self))
        jobs.start_run("pair", cwd=str(self.work))
        jobs.start("r1", "claude", "do x")   # queued, its look-alike runner alive
        store.conn.execute("BEGIN IMMEDIATE")   # as if the signal landed mid-transaction
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._stop_interrupted(jobs, "r1")
        self.assertTrue(out.getvalue().startswith("stopped: interrupted · "), out.getvalue())
        self.assertEqual(store.get_run("r1")["status"], "stopped")
        self.assertEqual(store.get_job("j1")["status"], "cancelled")
        self.assertFalse(store.conn.in_transaction)

    def test_handlers_are_restored_after_an_in_process_run(self):
        before = {sig: signal.getsignal(sig) for sig in cli.STOP_SIGNALS}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["run", "--mode", "pair", "write hello"]), 0)
        self.assertEqual({sig: signal.getsignal(sig) for sig in before}, before)


class OutputAndFolderTests(CliTestCase):
    def test_folder_errors_are_cleaned_for_stderr(self):
        folder = self.tmp / "bad\x1b\u202e\u2028\nname"
        for terminal, chars in ((True, "??"), (False, "\u202e\u2028")):
            stream = io.StringIO()
            with mock.patch.object(stream, "isatty", return_value=terminal), \
                    contextlib.redirect_stderr(stream):
                self.assertEqual(main(["run", "--cwd", str(folder), "x"]), cli.EXIT_ERROR)
            self.assertEqual(stream.getvalue(),
                             f"trio: no such folder {self.tmp}/bad?{chars} name\n")

    def test_file_error(self):
        # Python escapes the filename in str(error), but leaves strerror verbatim.
        error = PermissionError(errno.EACCES, "Permission\n\x1bdenied", "/tmp/a\n\x1bfile")
        with mock.patch.object(cli, "_dispatch", side_effect=error), \
                mock.patch.object(cli, "_silence_stdout"), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main([]), cli.EXIT_STOPPED)
        self.assertEqual(err.getvalue(),
                         f"trio: [Errno {errno.EACCES}] Permission ?denied: {error.filename!r}\n")

    def test_control_key(self):
        self.config_file.write_text(r'"bad\u001b[31m\t\u007f\u009bkey" = 1')
        self.assertIn("bad?[31m???key: unknown key", self.fails("status"))

    def test_full_device(self):
        with open("/dev/full", "wb") as full:
            for args in (["status"], ["--version"], ["--help"], ["run", "write hello"]):
                with self.subTest(args=args):
                    out = subprocess.run([TRIO, *args], cwd=self.work, stdout=full,
                                         stderr=subprocess.PIPE, text=True, timeout=TIMEOUT)
                    self.assertEqual(out.returncode, 1, out.stderr)
                    self.assertEqual(out.stderr, "trio: No space left on device\n")
            out = subprocess.run([TRIO, "status"], stdout=full, stderr=full, timeout=TIMEOUT)
            self.assertEqual(out.returncode, 1)
        store = self.store()
        self.assertEqual(store.get_run("r1")["status"], "stopped")
        self.assertEqual(store.list_jobs("r1"), [])

    def test_full_mid_run(self):
        class Full(io.StringIO):
            def write(self, text):
                if "started" in text:
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                return super().write(text)

        err = io.StringIO()
        with contextlib.redirect_stdout(Full()), contextlib.redirect_stderr(err):
            self.assertEqual(main(["run", "--mode", "pair", "write hello"]), 1)
        self.assertEqual(err.getvalue(), "trio: No space left on device\n")
        store = self.store()
        self.assertEqual(store.get_run("r1")["status"], "stopped")
        self.assertEqual([j["status"] for j in store.list_jobs("r1")], ["cancelled"])

    def test_deleted_folder(self):
        for args in ([], ["--cwd", "rel"]):
            with self.subTest(args=args):
                gone = self.tmp / "gone"
                gone.mkdir()
                out = subprocess.run(["sh", "-c", 'rmdir "$0" && exec "$@"', gone,
                                      TRIO, "run", *args, "write hello"], cwd=gone,
                                     capture_output=True, text=True, timeout=TIMEOUT)
                self.assertEqual(out.returncode, 2, out.stderr)
                self.assertEqual(out.stderr, "trio: the current folder no longer exists; "
                                 "change folders or specify an absolute working folder\n")
        self.assertEqual(self.store().list_runs(), [])

    def test_non_utf8_folder(self):
        bad = os.fsencode(self.tmp) + b"/caf\xe9"
        os.mkdir(bad)
        out = subprocess.run([TRIO, "run", "write hello"], cwd=bad, capture_output=True,
                             text=True, timeout=TIMEOUT)
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertRegex(out.stderr, r"^trio: cannot work in .*caf�: the folder's name is not valid UTF-8\n$")
        self.assertEqual(self.store().list_runs(), [])


class ClosedPipeTests(CliTestCase):
    def test_missing_stdout_finishes_run(self):
        with contextlib.redirect_stdout(None):
            self.assertEqual(main(["run", "--mode", "pair", "write hello"]), cli.EXIT_DONE)
        store = self.store()
        self.assertEqual(store.get_run("r1")["status"], "done")
        self.assertEqual([j["status"] for j in store.list_jobs("r1")], ["done", "done"])

    def test_missing_stderr_keeps_error_status(self):
        with contextlib.redirect_stderr(None), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["log", "j99"]), cli.EXIT_ERROR)
        self.assertEqual(out.getvalue(), "")

    def test_isatty_errors_treat_output_as_a_pipe(self):
        for error in (ValueError, OSError):
            stream = io.StringIO()
            with mock.patch.object(stream, "isatty", side_effect=error), \
                    contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                cli.say("a\u2028b")
                cli._complain("c\u2028d")
            self.assertEqual(stream.getvalue(), "a\u2028b\nc\u2028d\n")

    def test_run_into_a_closed_pipe_stops_quietly(self):
        proc = subprocess.Popen([str(TRIO), "run", "--mode", "pair", "write hello"],
                                cwd=self.work, env=self.env(FAKE_DELAY="1"),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(_kill, proc)
        self.assertTrue(proc.stdout.readline().startswith("run r1 · "))
        store = self.store()
        self.assertTrue(wait_for(lambda: (store.get_job("j1") or {}).get("status") == "running",
                                 TIMEOUT))
        proc.stdout.close()   # like `| head -1`: the next progress line hits a closed pipe
        self.assertEqual(proc.wait(timeout=TIMEOUT), 1)
        self.assertEqual(proc.stderr.read(), "")
        proc.stderr.close()
        self.assertEqual(store.get_run("r1")["status"], "stopped")
        # The first write that fails is "j1 done": the run stops before the checker starts.
        self.assertEqual([j["status"] for j in store.list_jobs("r1")], ["done"])
        self.assertEqual([c["tool"] for c in self.calls()], ["claude"])
        self.assertTrue(wait_for(lambda: not self.leftovers(), 15), self.leftovers())

    def test_closed_pipe_without_a_file_descriptor_still_stops_the_run(self):
        class Closing(io.StringIO):   # an in-process caller's stdout: no fileno
            def write(self, text):
                if "started" in text:
                    raise BrokenPipeError(errno.EPIPE, "Broken pipe")
                return super().write(text)
        with contextlib.redirect_stdout(Closing()):
            self.assertEqual(main(["run", "--mode", "pair", "write hello"]), 1)
        store = self.store()
        self.assertEqual(store.get_run("r1")["status"], "stopped")
        self.assertEqual([j["status"] for j in store.list_jobs("r1")], ["cancelled"])

    def closed_pipe(self, *args):
        read_end, write_end = os.pipe()
        os.close(read_end)   # every write gets EPIPE
        try:
            return subprocess.run([str(TRIO), *args], cwd=self.work, env=self.env(),
                                  stdout=write_end, stderr=subprocess.PIPE, text=True,
                                  timeout=TIMEOUT)
        finally:
            os.close(write_end)

    def test_status_and_log_into_a_closed_pipe_exit_quietly(self):
        store = self.store()
        store.create_run(cwd=str(self.work), task="t", mode="pair", spend="low")
        store.create_job(run_id="r1", tool="codex", role="worker", tier="low",
                         status="done", result="answer")
        for args in (("status",), ("status", "r1"), ("log", "j1")):
            out = self.closed_pipe(*args)
            self.assertEqual((out.returncode, out.stderr), (0, ""), args)


class InspectTests(CliTestCase):
    def test_unknown_names_on_status(self):
        self.write_config(top_toml="day_cieling = 5")
        self.assertEqual(self.fails("status"), f"trio: {self.config_file}: day_cieling: "
                         "unknown key; did you mean day_ceiling?\n")

    def test_numeric_limits_on_status(self):
        self.write_config(top_toml="job_share = nan")
        self.assertEqual(self.fails("status"), f"trio: {self.config_file}: job_share: "
                         "must be a number above 0 and at most 1\n")

    def test_version(self):
        self.assertEqual(self.ok("--version"), f"trio {__version__}\n")

    def test_status_without_runs(self):
        self.assertEqual(self.ok("status"), "no runs yet\n")

    def test_status_shows_newest_five(self):
        store = self.store()
        for _ in range(6):
            store.create_run(cwd=str(self.work), task="t", mode="lead", spend="low",
                             ceiling=0)
        headers = [ln for ln in self.ok("status").splitlines() if ln.startswith("run ")]
        self.assertEqual(headers, [f"run r{n} · lead · low · idle · ceiling none"
                                   for n in (6, 5, 4, 3, 2)])

    def test_unknown_ids(self):
        self.assertEqual(self.fails("log", "j9"), "trio: no such job j9\n")
        self.assertEqual(self.fails("status", "r9"), "trio: no such run r9\n")
        self.assertEqual(self.fails("stop", "r9"), "trio: no such run r9\n")
        self.assertEqual(self.fails("stop", "j9"), "trio: no such job j9\n")
        message = self.fails("stop", "x1")
        self.assertIn("run id such as r1", message)
        self.assertIn("job id such as j1", message)
        self.assertIn("500k", self.fails("cap", "r1", "lots"))

    def test_ids_take_only_ascii_digits(self):
        self.assertEqual(self.fails("status", "r²"), "trio: no such run r²\n")
        self.assertEqual(self.fails("log", "j²"), "trio: no such job j²\n")
        self.assertEqual(self.fails("stop", "j\u0661"), "trio: no such job j\u0661\n")

    def test_unusable_state_folder(self):
        state = self.tmp / "state-file"
        state.write_text("not a folder")
        damaged = self.tmp / "damaged"
        damaged.mkdir()
        (damaged / "trio.db").write_bytes(b"not a database" * 100)
        for home in (state, damaged):
            for args in (("status",), ("log", "j1"), ("run", "--mode", "pair", "write hello")):
                out = self.trio(*args, TRIO_HOME=str(home))
                self.assertEqual((out.returncode, out.stdout), (1, ""), args)
                self.assertRegex(out.stderr, "^trio: cannot use the state folder "
                                 + re.escape(str(home)) + ": [^\n]+\n$")
        self.assertEqual(self.calls(), [])

    def test_ids_with_too_many_digits_name_nothing(self):
        store = self.store()
        store.create_run(cwd=str(self.work), task="t")
        for digits in ("9" * 19, "9" * 20, "1" * 40):
            run, job = f"r{digits}", f"j{digits}"
            self.assertEqual(self.fails("status", run), f"trio: no such run {run}\n")
            self.assertEqual(self.fails("log", job), f"trio: no such job {job}\n")
            self.assertEqual(self.fails("stop", run), f"trio: no such run {run}\n")
            self.assertEqual(self.fails("stop", job), f"trio: no such job {job}\n")
            self.assertEqual(self.fails("cap", run, "5k"), f"trio: no such run {run}\n")
            for key, value in (("TRIO_JOB", job), ("TRIO_RUN", run)):
                self.assertIn("run r1 ", self.ok("status", **{key: value}), key)

    def test_padded_ids_name_nothing(self):
        store = self.store()
        store.create_run(cwd=str(self.work), task="t")
        store.create_job(run_id="r1", tool="codex", status="queued")
        for run, job in (("r01", "j01"), ("r001", "j001")):
            self.assertEqual(self.fails("status", run), f"trio: no such run {run}\n")
            self.assertEqual(self.fails("log", job), f"trio: no such job {job}\n")
            self.assertEqual(self.fails("stop", run), f"trio: no such run {run}\n")
            self.assertEqual(self.fails("stop", job), f"trio: no such job {job}\n")
            self.assertEqual(self.fails("cap", run, "5k"), f"trio: no such run {run}\n")
        self.assertEqual((store.get_run("r1")["status"], store.get_run("r1")["ceiling"]),
                         ("active", 0))
        self.assertEqual(store.get_job("j1")["status"], "queued")

    def test_a_damaged_database_is_one_line(self):
        store = Store()
        store.create_run(cwd=str(self.work), task="t")
        store.close()
        damage_database(self.home / "trio.db")
        for args in (("status",), ("log", "j1")):
            out = self.trio(*args)
            self.assertEqual((out.returncode, out.stdout), (1, ""), args)
            self.assertRegex(out.stderr, r"^trio: the state database could not be used "
                                         r"\([^\n]+\)\n$")
            self.assertNotIn("Traceback", out.stderr)

    def test_control_characters_from_a_model_are_not_printed(self):
        answer_text = "\x1b[31mred\x1b[0m\r\nnext\x07\tand\x9b\x7f\x01 more"
        shown = "?[31mred?[0m\nnext?\tand??? more"
        bad = {"ok": False, "issues": ["bad\x1b[2J"]}
        os.environ["FAKE_REPLIES"] = json.dumps([
            {"match": "Check this work", "structured": bad},
            {"match": "check it again", "structured": bad},
            {"match": "write hello", "text": answer_text},
            {"match": "A checker found", "text": answer_text}])
        run = subprocess.run([str(TRIO), "run", "--mode", "pair", "write hello"], cwd=self.work,
                             env=self.env(), capture_output=True, timeout=TIMEOUT)
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        log = subprocess.run([str(TRIO), "log", "j1"], cwd=self.work, env=self.env(),
                             capture_output=True, timeout=TIMEOUT)
        self.assertEqual(log.returncode, 0, log.stderr)
        for out in (run.stdout, log.stdout):
            text = out.decode("utf-8")
            self.assertIn(shown, text)
            for byte in (b"\x1b", b"\x07", b"\r", b"\x01", b"\x7f", "\x9b".encode()):
                self.assertNotIn(byte, out)
        self.assertIn("j2 verdict: 1 issue(s): bad?[2J", run.stdout.decode())
        self.assertIn("Unresolved: bad?[2J", run.stdout.decode())

    def test_status_and_log_show_no_control_characters(self):
        store = self.store()
        store.create_run(cwd=str(self.work), task="t", mode="pair\x1b", spend="low", ceiling=0)
        store.create_job(run_id="r1", tool="codex", role="worker", tier="low",
                         status="failed", error="tool said \x1b[31mno\x07")
        status = self.trio("status", "r1")
        self.assertNotIn("\x1b", status.stdout)
        self.assertIn("run r1 · pair? · low", status.stdout)
        log = self.ok("log", "j1")
        self.assertEqual(log.splitlines()[0], "job j1 failed: tool said ?[31mno?")

    def test_bidi_and_separators_only_replaced_on_terminal(self):
        chars = "\u2028\u2029\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
        clean = "?" * len(chars)
        for terminal, expected in ((False, chars), (True, clean)):
            stream = io.StringIO()
            with mock.patch.object(stream, "isatty", return_value=terminal), \
                    contextlib.redirect_stdout(stream):
                cli.say("é" + chars + "\x07")
            self.assertEqual(stream.getvalue(), "é" + expected + "?\n")
        self.assertEqual(cli.shown(chars), clean)

    def test_shown(self):
        self.assertEqual(cli.shown("a\tb\nc\r\nd\x1b\x7f\x80\x9f\xa0é✓"),
                         "a\tb\nc\nd????\xa0é✓")

    def test_stop_a_running_job_says_it_is_cancelling(self):
        store = self.store()
        jobs = Jobs(store=store, config=load_config(), spawn=LookAlikes(self))
        jobs.start_run("pair", cwd=str(self.work))
        jobs.start("r1", "claude", "do x")
        store.update_job("j1", status="running")
        self.assertEqual(self.ok("stop", "j1"),
                         "job j1: cancel requested; it stops within a few seconds\n")

    def test_log_partial(self):
        store = self.store()
        store.create_run(cwd=str(self.work), task="t")
        store.create_job(run_id="r1", tool="codex", role="worker", tier="low",
                         status="cancelled", error="user\x1b stop\nrequested", result="partial")
        self.assertEqual(self.ok("log", "j1").splitlines()[:2],
                         ["job j1 cancelled: user? stop requested", "partial"])

    def test_log_dead_runner(self):
        store = self.store()
        store.create_run(cwd=str(self.work), task="t")
        store.create_job(run_id="r1", tool="codex", role="worker", tier="low",
                         status="running", pid=os.getpid(),
                         started=time.time() - 60)   # past the startup grace of a new job
        self.assertEqual(self.ok("log", "j1").splitlines()[0],
                         "job j1 failed: runner exited unexpectedly")
        self.assertEqual(store.get_job("j1")["status"], "failed")

    def test_log_of_a_failed_job_and_stop_job(self):
        store = self.store()
        store.create_run(cwd=str(self.work), task="t")
        store.create_job(run_id="r1", tool="codex", role="worker", tier="low",
                         status="failed", error="tool exited 1")
        out = self.ok("log", "j1").splitlines()
        self.assertEqual(out[0], "job j1 failed: tool exited 1")
        self.assertTrue(out[1].startswith("raw output: "))
        self.assertEqual(self.ok("stop", "j1"), "job j1 failed\n")

    def test_worker_cannot_cap_or_stop_but_can_look(self):
        store = self.store()
        store.create_run(cwd=str(self.work), task="t", mode="pair", spend="low",
                         ceiling=1000)
        self.assertEqual(self.fails("cap", "r1", "2k", TRIO_DEPTH="1"),
                         f"trio: {WORKER_CHANGE_REFUSAL}\n")
        self.assertEqual(self.fails("stop", "r1", TRIO_DEPTH="1"),
                         f"trio: {WORKER_CHANGE_REFUSAL}\n")
        self.assertEqual(store.get_run("r1")["ceiling"], 1000)
        self.assertEqual(store.get_run("r1")["status"], "active")
        self.assertIn("run r1", self.ok("status", "r1", TRIO_DEPTH="1"))

    def test_mcp_over_stdin(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "status", "arguments": {}}},
        ]
        out = self.trio("mcp", stdin="".join(json.dumps(m) + "\n" for m in messages))
        self.assertEqual(out.returncode, 0, out.stderr)
        replies = [json.loads(line) for line in out.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertTrue(all("result" in r for r in replies), replies)

    def test_launcher_refuses_an_old_python(self):
        script = ("import runpy, sys\n"
                  "sys.version_info = (3, 10, 4, 'final', 0)\n"
                  "sys.argv = sys.argv[1:]\n"
                  "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        out = subprocess.run([sys.executable, "-c", script, str(TRIO), "--version"],
                             cwd=self.tmp, env=self.env(), capture_output=True, text=True,
                             timeout=TIMEOUT)
        self.assertEqual((out.returncode, out.stdout, out.stderr),
                         (1, "", "trio needs Python 3.11 or newer; this is 3.10.4\n"))

    def test_works_through_a_symlink_from_elsewhere(self):
        plant_decoys(self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "trio").symlink_to(TRIO)
        out = subprocess.run([str(bin_dir / "trio"), "--version"], cwd=self.tmp,
                             env=self.env(PYTHONPATH=""), capture_output=True, text=True,
                             timeout=TIMEOUT)
        self.assertEqual((out.returncode, out.stdout, out.stderr),
                         (0, f"trio {__version__}\n", ""))


class IsolatedStartTests(CliTestCase):
    """trio's command and MCP server ignore PYTHONPATH and the working folder entirely."""

    def setUp(self):
        super().setUp()
        self.imported = self.tmp / "imported.log"
        plant_decoys(self.work)
        for name in ("string", "triolib/__init__"):
            path = self.work / f"{name}.py"
            path.write_text(self.record(name) + path.read_text())
        for name in ("sitecustomize", "usercustomize"):
            (self.work / f"{name}.py").write_text(self.record(name))
        (self.work / "encodings").mkdir()
        (self.work / "encodings" / "__init__.py").write_text(self.record("encodings"))
        self.keep = self.tmp / "keep"
        self.keep.mkdir()

    def record(self, name):
        return f"open({str(self.imported)!r}, 'a').write({name!r} + '\\n')\n"

    def seen(self):
        return self.imported.read_text().split() if self.imported.exists() else []

    def values(self):
        return (os.pathsep + str(self.keep), ".")

    def direct(self, *args, value, stdin=None):
        return subprocess.run([str(TRIO), *args], cwd=self.work, env=self.env(PYTHONPATH=value),
                              input=stdin, capture_output=True, text=True, timeout=TIMEOUT)

    def test_launcher_asks_for_isolated_mode(self):
        self.assertEqual(TRIO.read_text().splitlines()[0], "#!/usr/bin/python3 -I")
        self.assertTrue(os.access(TRIO, os.X_OK))

    def test_version_through_the_shebang_imports_nothing_from_the_folder(self):
        for value in self.values():
            out = self.direct("--version", value=value)
            self.assertEqual((out.returncode, out.stdout, out.stderr),
                             (0, f"trio {__version__}\n", ""), value)
            self.assertEqual(self.seen(), [], value)

    def test_version_started_without_the_flag_is_protected_after_start_up(self):
        shutil_rmtree = __import__("shutil").rmtree
        shutil_rmtree(self.work / "encodings")   # cannot be prevented without the flag
        for value in self.values():
            out = subprocess.run([sys.executable, str(TRIO), "--version"], cwd=self.work,
                                 env=self.env(PYTHONPATH=value), capture_output=True,
                                 text=True, timeout=TIMEOUT)
            self.assertEqual((out.returncode, out.stdout), (0, f"trio {__version__}\n"), value)
            self.assertLessEqual(set(self.seen()), {"sitecustomize", "usercustomize"}, value)

    def test_run_through_the_shebang(self):
        # The tools get the person's PYTHONPATH on purpose, so a fake (a Python program) may
        # start up from the decoys itself; only trio's own imports are checked.
        __import__("shutil").rmtree(self.work / "encodings")
        for value in self.values():
            self.fake_log.unlink(missing_ok=True)
            out = self.direct("run", "--mode", "pair", "write hello", value=value)
            self.assertEqual((out.returncode, out.stderr), (0, ""), out.stdout)
            self.assertTrue(out.stdout.splitlines()[-1].startswith("done · "), out.stdout)
            self.assertEqual([c["pythonpath"] for c in self.calls()], [value, value])
            self.assertLessEqual(set(self.seen()), {"sitecustomize", "usercustomize"}, value)

    def test_mcp_through_the_shebang(self):
        msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        for value in self.values():
            out = self.direct("mcp", value=value, stdin=msg + "\n")
            self.assertEqual((out.returncode, out.stderr), (0, ""))
            self.assertIn("result", json.loads(out.stdout.splitlines()[0]))
            self.assertEqual(self.seen(), [], value)

    def test_pythonpath_naming_the_standard_library(self):
        out = self.direct("--version", value=os.path.dirname(os.__file__))
        self.assertEqual((out.returncode, out.stdout, out.stderr),
                         (0, f"trio {__version__}\n", ""))


class InProcessTests(CliTestCase):
    """setup and doctor arrive with the next task: only their wiring is checked here."""

    def fake_setup_module(self):
        module = types.SimpleNamespace(setup=mock.Mock(return_value=0),
                                       doctor=mock.Mock(return_value=3))
        patcher = mock.patch.dict(sys.modules, {"triolib.setup": module})
        patcher.start()
        self.addCleanup(patcher.stop)
        return module

    def test_setup_and_doctor_wiring(self):
        module = self.fake_setup_module()
        self.assertEqual(main(["setup"]), 0)
        self.assertEqual(main(["setup", "--remove"]), 0)
        self.assertEqual(main(["doctor"]), 3)
        first, second = module.setup.call_args_list
        self.assertEqual(first.args, (REPO, Path.home()))
        self.assertEqual((first.kwargs["remove"], second.kwargs["remove"]), (False, True))
        self.assertIs(first.kwargs["out"], print)
        self.assertEqual(module.doctor.call_args.args, (Path.home(),))
        self.assertIs(module.doctor.call_args.kwargs["out"], print)

    def test_worker_cannot_run_setup(self):
        module = self.fake_setup_module()
        os.environ["TRIO_DEPTH"] = "1"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(main(["setup"]), 2)
        self.assertEqual(err.getvalue(), f"trio: {WORKER_CHANGE_REFUSAL}\n")
        module.setup.assert_not_called()

    def test_usage_errors_return_two(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(main([]), 2)
            self.assertEqual(main(["frobnicate"]), 2)
        self.assertIn("usage:", err.getvalue())

    @staticmethod
    def ascii_stream():
        raw = io.BytesIO()
        return raw, io.TextIOWrapper(raw, encoding="ascii")

    def test_what_the_encoding_cannot_show_is_replaced(self):
        raw, stream = self.ascii_stream()
        cli._replace_unencodable(stream)
        stream.write("✓ done · 3k …")
        stream.flush()
        self.assertEqual(raw.getvalue(), b"? done ? 3k ?")

    def test_a_stream_without_reconfigure_is_left_alone(self):
        stream = io.StringIO()
        cli._replace_unencodable(stream)
        stream.write("✓ done")
        self.assertEqual(stream.getvalue(), "✓ done")

    def test_every_command_replaces_what_its_streams_cannot_show(self):
        (out_raw, out), (err_raw, err) = self.ascii_stream(), self.ascii_stream()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            self.assertEqual(main(["--help"]), 0)
            self.assertEqual(main(["log", "j…"]), 2)
            out.flush()
            err.flush()
        self.assertIn(b"stop a run (r?) or cancel a job (j?)", out_raw.getvalue())
        self.assertEqual(err_raw.getvalue(), b"trio: no such job j?\n")


class DayCeilingRunTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.write_config(top_toml="day_ceiling = 100")
        # Every job counts as today's, whatever the wall clock does meanwhile.
        patcher = mock.patch("triolib.jobs.usage_period", return_value=(datetime.date.max, 0.0))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def refusal(used):
        return (f"today's ceiling is reached ({used} of 100 tokens used today); it resets at "
                "midnight, or raise day_ceiling in the config")

    def run_here(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["run", "--mode", "pair", "write hello"])
        return code, out.getvalue(), err.getvalue()

    def test_a_used_up_day_refuses_the_run(self):
        store = self.store()
        earlier = store.create_run(cwd=str(self.work), task="t", status="done")["id"]
        store.create_job(run_id=earlier, tool="codex", role="worker", tier="low",
                         status="done", usage=Usage(100, 0, 0))
        code, out, err = self.run_here()
        self.assertEqual((code, out, err), (2, "", f"trio: {self.refusal(100)}\n"))
        self.assertEqual([r["id"] for r in store.list_runs()], [earlier])
        self.assertEqual(self.calls(), [])

    def test_a_run_that_uses_up_the_day_stops(self):
        code, out, err = self.run_here()   # the doer counts 110: the checker is refused
        lines = out.splitlines()
        self.assertEqual((code, err), (1, ""), out)
        self.assertTrue(lines[-1].startswith(f"stopped: {self.refusal(110)} · used 110 of 300k"),
                        lines[-1])
        self.assertNotIn("cannot be continued", out)
        self.assertEqual([(j["tool"], j["status"]) for j in self.store().list_jobs("r1")],
                         [("claude", "done")])
        self.assertEqual(self.store().get_run("r1")["status"], "stopped")


class UsageCommandTests(CliTestCase):
    ZONE = "XXX-5"   # POSIX for UTC+5: local days differ from UTC days for part of every day

    def setUp(self):
        super().setUp()
        saved = os.environ.get("TZ")
        self.addCleanup(self.restore_zone, saved)
        os.environ["TZ"] = self.ZONE
        time.tzset()
        self.now = time.time()   # the one clock reading both the test and the command use
        self.today = datetime.date.fromtimestamp(self.now)
        self.store_ = self.store()
        self.run_id = self.store_.create_run(cwd=str(self.work), task="t")["id"]

    @staticmethod
    def restore_zone(saved):
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()

    def at(self, days_ago, hour=12, minute=0, second=0):
        day = self.today - datetime.timedelta(days=days_ago)
        return datetime.datetime.combine(day, datetime.time(hour, minute, second)).timestamp()

    def day(self, days_ago):
        return str(self.today - datetime.timedelta(days=days_ago))

    def job(self, days_ago, tool, fresh, output=0, estimated=False, **when):
        job = self.store_.create_job(run_id=self.run_id, tool=tool, role="worker", tier="low",
                                     usage=Usage(fresh, 7, output, estimated))
        self.store_.conn.execute("UPDATE jobs SET created = ? WHERE n = ?",
                                 (self.at(days_ago, **when), int(job["id"][1:])))

    def usage(self, *args):
        """`trio usage` in-process on the test's clock: midnight cannot pass in between."""
        by_day = Jobs.usage_by_day
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(Jobs, "usage_by_day",
                               lambda jobs, days: by_day(jobs, days, now=self.now)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["usage", *args])
        self.assertEqual((code, err.getvalue()), (0, ""), out.getvalue())
        return out.getvalue()

    def test_lines_per_day_newest_first_and_total(self):
        self.job(0, "claude", 200000, 51000)
        self.job(0, "codex", 90000, 6000)
        self.job(0, "antigravity", 65000)
        self.job(2, "codex", 13000)
        self.job(2, "claude", 9000, 1000, hour=1)
        self.job(3, "claude", 5000, estimated=True)
        self.job(6, "claude", 1000)
        self.job(7, "claude", 99999)   # one day too old
        t, d2, d3, d6 = (self.day(n) for n in (0, 2, 3, 6))
        self.assertEqual(self.usage(), "\n".join([
            f"{t}  412k  claude 251k · codex 96k · antigravity 65k  3 jobs",
            f"{d2}  23k  claude 10k · codex 13k  2 jobs",
            f"{d3}  5k  claude 5k  1 job ~estimated",
            f"{d6}  1k  claude 1k  1 job",
            "total       441k  claude 267k · codex 109k · antigravity 65k  7 jobs ~estimated",
        ]) + "\n")

    def test_days_option_widens_and_narrows_the_period(self):
        self.job(0, "claude", 3000)
        self.job(1, "codex", 4000)
        self.job(7, "claude", 5000)
        self.assertEqual(self.usage("--days", "1"), "\n".join([
            f"{self.day(0)}  3k  claude 3k  1 job",
            "total       3k  claude 3k  1 job"]) + "\n")
        self.assertEqual(self.usage("--days", "8").splitlines()[-1],
                         "total       12k  claude 8k · codex 4k  3 jobs")

    def test_weights_are_applied_like_status(self):
        self.write_config("[weights]\nclaude = 2.0\n")
        self.job(0, "claude", 1000)
        self.assertEqual(self.usage().splitlines()[0],
                         f"{self.day(0)}  2k  claude 2k  1 job")

    def test_local_midnight_decides_the_day(self):
        self.job(1, "claude", 1000, hour=23, minute=59, second=59)
        self.job(0, "codex", 2000, hour=0, minute=0, second=0)
        self.assertEqual(self.usage("--days", "2").splitlines()[:2], [
            f"{self.day(0)}  2k  codex 2k  1 job",
            f"{self.day(1)}  1k  claude 1k  1 job"])
        self.assertEqual(self.usage("--days", "1").splitlines()[:1],
                         [f"{self.day(0)}  2k  codex 2k  1 job"])

    def test_no_jobs(self):
        self.job(9, "claude", 1000)
        self.assertEqual(self.usage(), "no jobs in the last 7 days\n")
        self.assertEqual(self.usage("--days", "1"), "no jobs in the last 1 day\n")
        self.assertEqual(self.usage("--days", "2"), "no jobs in the last 2 days\n")

    def test_the_day_ceiling_line_follows_the_total(self):
        self.write_config(top_toml="day_ceiling = 2500000")
        self.job(0, "claude", 800000, 74000)
        self.job(1, "codex", 5000)
        self.assertEqual(self.usage().splitlines()[-2:], [
            "total       879k  claude 874k · codex 5k  2 jobs",
            "day ceiling 2.5M · 874k used today"])
        self.assertEqual(self.usage("--days", "1").splitlines()[-1],
                         "day ceiling 2.5M · 874k used today")

    def test_the_day_ceiling_line_follows_no_jobs(self):
        self.write_config(top_toml="day_ceiling = 500000")
        self.job(9, "claude", 1000)
        self.assertEqual(self.usage(), "no jobs in the last 7 days\n"
                                       "day ceiling 500k · 0 used today\n")

    def test_no_day_ceiling_line_at_zero(self):
        self.job(0, "claude", 1000)
        self.assertNotIn("day ceiling", self.usage())
        self.write_config(top_toml="day_ceiling = 0")
        self.assertEqual(self.usage().splitlines()[-1], "total       1k  claude 1k  1 job")

    def test_bad_days_are_refused_in_one_line(self):
        for bad in ("0", "-3", "1.5", "x", "", "²", "99999999999999999999", "1000000"):
            self.assertEqual(self.fails("usage", "--days", bad),
                             "trio: --days must be a whole number of days, 1 or more\n", bad)

    def test_days_in_the_wrong_shape_are_refused_in_one_line(self):
        for bad in ("9" * 5000, "1234567", "\u0663", "+3", " 3", "3 ", "-1", "1_0", "0000"):
            self.assertEqual(self.fails("usage", "--days", bad),
                             "trio: --days must be a whole number of days, 1 or more\n",
                             bad[:20])

    def test_jobs_without_usage_yet_count_as_jobs_of_zero(self):
        for status in ("queued", "running"):
            job = self.store_.create_job(run_id=self.run_id, tool="codex", role="worker",
                                         tier="low", status=status)
            self.store_.conn.execute("UPDATE jobs SET created = ? WHERE n = ?",
                                     (self.at(0), int(job["id"][1:])))
        self.assertEqual(self.usage(), f"{self.day(0)}  0  codex 0  2 jobs\n"
                         "total       0  codex 0  2 jobs\n")

    def test_unusable_state_folder(self):
        state = self.tmp / "state-file"
        state.write_text("not a folder")
        out = self.trio("usage", TRIO_HOME=str(state))
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertRegex(out.stderr, "^trio: cannot use the state folder [^\n]+\n$")

    def test_top_level_help_lists_it(self):
        self.assertIn("  usage     show tokens used per day\n", self.ok("--help"))


class UsageDaysCheckTests(CliTestCase):
    """--days is checked before the store is opened."""
    REFUSAL = "trio: --days must be a whole number of days, 1 or more\n"

    def test_a_bad_days_value_creates_no_state_folder(self):
        self.assertFalse(self.home.exists())
        for bad in ("0", "x", "1000000", "999999"):
            self.assertEqual(self.fails("usage", "--days", bad), self.REFUSAL, bad)
            self.assertFalse(self.home.exists(), bad)

    def test_a_bad_days_value_with_an_unusable_state_folder(self):
        state = self.tmp / "state-file"
        state.write_text("not a folder")
        for bad in ("0", "999999"):
            self.assertEqual(self.fails("usage", "--days", bad, TRIO_HOME=str(state)),
                             self.REFUSAL, bad)

    def test_only_the_date_arithmetic_is_taken_for_a_bad_days_value(self):
        broken = ValueError("not about days")
        with mock.patch.object(Store, "jobs_created_since", side_effect=broken), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(ValueError) as cm:
                main(["usage", "--days", "3"])
        self.assertIs(cm.exception, broken)
        self.assertEqual(err.getvalue(), "")


class HelpNamesTheChoicesTests(CliTestCase):
    def run_help(self):
        return " ".join(self.ok("run", "--help").split())

    def test_built_in_names(self):
        text = self.run_help()
        for line in ("--mode MODE team mode: lead, council, relay, pair (default lead)",
                     "--spend SPEND spend level: low, medium, high, max (default low)",
                     "--manager MANAGER tool that manages the team: claude, codex or "
                     "antigravity",
                     "--workers WORKERS comma-separated worker tools, e.g. codex,antigravity "
                     "(agy also works)"):
            self.assertIn(line, text)

    def test_a_custom_mode_and_level_appear_in_the_config_order(self):
        self.write_config('[modes.duo]\nflow = "pair"\n'
                          "[spend.xhigh]\nmanager = \"max\"\nworker = \"max\"\n"
                          "subagents = 0\nskills = true\nreview_rounds = 1\nparallel = 1\n"
                          "ceiling = 0\n")
        text = self.run_help()
        self.assertIn("team mode: lead, council, relay, pair, duo (default lead)", text)
        self.assertIn("spend level: low, medium, high, max, xhigh (default low)", text)

    def test_a_mode_name_with_a_percent_sign(self):
        self.write_config('[modes."50%"]\nflow = "pair"\n')
        out = self.trio("run", "--help")
        self.assertEqual((out.returncode, out.stderr), (0, ""))
        self.assertIn("team mode: lead, council, relay, pair, 50% (default lead)",
                      " ".join(out.stdout.split()))

    def test_a_config_nested_too_deeply(self):
        self.config_file.write_text("a = " + "[" * 2000 + "]" * 2000 + "\n")
        self.assertEqual(self.fails("status"),
                         f"trio: {self.config_file}: not valid TOML (nested too deeply)\n")
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": "2025-03-26"}})
        out = self.trio("mcp", stdin=request + "\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr, f"trio mcp: {self.config_file}: not valid TOML "
                                     "(nested too deeply)\n")
        self.assertEqual(json.loads(out.stdout.splitlines()[0])["id"], 1)

    def test_a_broken_config_still_prints_the_help(self):
        self.config_file.write_text("this is [not toml")
        out = self.trio("run", "--help")
        self.assertEqual((out.returncode, out.stderr), (0, ""))
        self.assertIn("team mode: lead, council, relay, pair (default lead)", out.stdout)
        self.assertIn("spend level: low, medium, high, max (default low)", out.stdout)

    def not_utf8_config(self):
        self.config_file.write_bytes(b"\xff\xfe not utf-8")

    def unreadable_config(self):
        if os.geteuid() == 0:
            self.skipTest("root can read anything")
        folder = self.tmp / "locked"
        folder.mkdir()
        (folder / "config.toml").write_text("")
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        os.environ["TRIO_CONFIG"] = str(folder / "config.toml")

    def check_help_survives(self):
        for args in (("--help",), ("run", "--help")):
            out = self.trio(*args)
            self.assertEqual((out.returncode, out.stderr), (0, ""), args)
        self.assertIn("team mode: lead, council, relay, pair (default lead)",
                      self.trio("run", "--help").stdout)

    def test_a_config_that_is_not_utf8_still_prints_the_help(self):
        self.not_utf8_config()
        self.check_help_survives()

    def test_an_unreadable_config_still_prints_the_help(self):
        self.unreadable_config()
        self.check_help_survives()

    def test_an_unreadable_config_is_one_line_for_commands(self):
        self.unreadable_config()
        err = self.fails("status")
        self.assertRegex(err, "^trio: .*config.toml.*\n$")
        self.assertEqual(err.count("\n"), 1)

    def test_mcp_starts_with_an_unreadable_config(self):
        self.unreadable_config()
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": "2025-03-26"}})
        out = self.trio("mcp", stdin=request + "\n")
        # the server reports an unusable config once, as it always has, and keeps serving
        self.assertRegex(out.stderr, "^trio mcp: [^\n]*config.toml: cannot read[^\n]*\n$")
        self.assertEqual(json.loads(out.stdout.splitlines()[0])["id"], 1)

    def test_the_parser_reads_no_config_unless_help_is_asked(self):
        with mock.patch.object(cli, "load_config", side_effect=AssertionError("read")):
            cli._parser()
            with self.assertRaises(AssertionError):
                cli._parser(help_names=True)

    def test_a_config_error_comes_from_the_command_once(self):
        self.config_file.write_text("this is [not toml")
        err = self.fails("usage")
        self.assertEqual(err.count("not valid TOML"), 1, err)

    def test_a_broken_config_is_still_reported_by_commands(self):
        self.config_file.write_text("this is [not toml")
        self.assertRegex(self.fails("status"), "^trio: .*not valid TOML")
        self.assertFalse((self.home / "trio.db").exists())


def cli_fakes(name):
    return Path(__file__).resolve().parent / "fakes" / name


def _pairs(argv):
    return [argv[i:i + 2] for i in range(len(argv) - 1)]


def _kill(proc):
    if proc.poll() is None:
        proc.kill()
        proc.wait()
    for stream in (proc.stdout, proc.stderr):
        if stream and not stream.closed:
            stream.close()
