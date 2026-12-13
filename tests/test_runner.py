import contextlib
import json
import os
import signal
import subprocess
import sqlite3
import sys
import threading
import time
from pathlib import Path
from unittest import mock

from fake_env import isolate_fake_env
from helpers import FAKES, FIXTURES, TrioTestCase, plant_decoys
from triolib import paths, runner
from triolib.config import load_config
from triolib.config import MAX_TOKENS
from triolib.jobs import Jobs, usage_line
from triolib.runner import answer_without_notes, notes_from, pid_alive, run_job, spawn_runner
from triolib.store import Store
from triolib.usage import Usage

PR_SET_CHILD_SUBREAPER = 36
REPO = Path(__file__).resolve().parent.parent
CODEX_SESSION = "01a265b3-7bf7-7f21-9393-29023ebe3359"   # the session in codex-resume-schema.jsonl


def wait_for(check, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return check()


def kill_quietly(pid):
    """Cleanup for a test that failed before its runner finished."""
    if not pid_alive(pid):
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def spawn_missing_runner(job_id, program="", *, depth):
    return 999999999


def restore_env(key, value):
    if value is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = value


class RunnerTestCase(TrioTestCase):
    def setUp(self):
        super().setUp()
        isolate_fake_env(self)
        self.write_config()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.store = Store()
        self.addCleanup(self.store.close)
        self.run_row = self.store.create_run(cwd=str(self.work), task="t")
        self.addCleanup(self.assert_no_fakes_left)

    def job(self, tool="claude", **fields):
        fields = {"prompt": "do the thing", "role": "worker", "tier": "low", "cap": 0,
                  **fields}
        return self.store.create_job(run_id=self.run_row["id"], tool=tool, **fields)["id"]

    def get(self, job_id):
        return self.store.get_job(job_id)

    def replies(self, *entries):
        os.environ["FAKE_REPLIES"] = json.dumps(list(entries))

    def config(self, top="", extra=""):
        self.write_config(extra)
        self.config_file.write_text(top + self.config_file.read_text())

    @staticmethod
    def fake_bin(tool):
        return str(FAKES / {"antigravity": "agy"}.get(tool, tool))

    def set_bin(self, tool, path):
        self.config_file.write_text(
            self.config_file.read_text().replace(self.fake_bin(tool), str(path)))

    def start_runner(self, job_id):
        pid = spawn_runner(job_id, depth=0)
        self.addCleanup(self.stop_runner, pid)
        return pid

    def stop_runner(self, pid):
        # spawn_runner's waiter reaps the process. Give it time even on a failed test.
        proc = Path(f"/proc/{pid}")
        if not wait_for(lambda: not proc.exists(), 1):
            kill_quietly(pid)
            self.assertTrue(wait_for(lambda: not proc.exists(), 5))

    def fakes_alive(self, kind=b"fake_tool.py"):
        """Pids of fake tools (or, with kind, their grandchildren) started by this test."""
        marker = f"FAKE_LOG={self.fake_log}".encode()
        found = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                env = (proc / "environ").read_bytes().split(b"\0")
                cmdline = (proc / "cmdline").read_bytes()
            except OSError:
                continue
            if marker in env and kind in cmdline and pid_alive(int(proc.name)):
                found.append(int(proc.name))
        return found

    def settle(self, job_id, status="failed", error="runner exited unexpectedly"):
        """Settle a job as the sweep or `trio stop` in another process would."""
        other = Store()
        try:
            other.update_job(job_id, status=status, error=error, finished=time.time())
        finally:
            other.close()

    def adopt_orphans(self) -> bool:
        """For this test the test process is a child subreaper: what a tool leaves behind
        becomes its child when the tool ends, so the test can reap it rather than leave it to
        init. Cleanups added after this run before it is undone. False without prctl."""
        # Only tests adopt orphans so we can see and reap zombies after the runner exits.
        prctl = runner._load_prctl()
        if prctl is None or prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            return False
        self.addCleanup(prctl, PR_SET_CHILD_SUBREAPER, 0, 0, 0, 0)
        return True

    def collect_fake_children(self):
        if not self.adopt_orphans():
            self.skipTest("cannot reap orphaned fakes")
        self.addCleanup(self.reap_fakes)

    def child_pids(self):
        log = Path(str(self.fake_log) + ".children")
        return [int(pid) for pid in log.read_text().splitlines()] if log.exists() else []

    def reap_fakes(self):
        self.assertEqual(self.kill_and_reap(self.child_pids()), [])

    @staticmethod
    def kill_and_reap(pids, seconds=5.0) -> "list[int]":
        """SIGKILL these processes (this test's own fakes) and reap those that are this
        process's children, within `seconds`. The pids still not reaped then."""
        pending, deadline = set(pids), time.monotonic() + seconds
        while pending and time.monotonic() < deadline:
            for pid in list(pending):
                try:
                    if os.waitpid(pid, os.WNOHANG)[0]:
                        pending.discard(pid)
                    else:   # still our live child, so its pid cannot have been reused
                        os.kill(pid, signal.SIGKILL)
                except (ChildProcessError, ProcessLookupError):
                    if not Path(f"/proc/{pid}").exists():
                        pending.discard(pid)
            if pending:
                time.sleep(0.02)
        return sorted(pending)

    def assert_no_fakes_left(self):
        self.assertTrue(wait_for(lambda: not self.fakes_alive(), 3), self.fakes_alive())


class RunJobTests(RunnerTestCase):
    def test_replay_claude_write(self):
        os.environ["FAKE_FIXTURE"] = str(FIXTURES / "claude-write.jsonl")
        j = self.job()
        self.assertEqual(run_job(j), "done")
        job = self.get(j)
        self.assertEqual(job["status"], "done")
        self.assertTrue(job["result"].startswith("I created"))
        self.assertEqual(job["usage"], Usage(12616, 36222, 133))
        self.assertEqual(job["session_id"], "b82ba37d-05b7-45c2-99db-643a1a83a4ff")
        self.assertEqual(len(paths.log_path(j).read_text().splitlines()), 5)
        self.assertEqual(job["pid"], os.getpid())
        self.assertIsNotNone(job["started"])
        self.assertGreaterEqual(job["finished"], job["started"])
        self.assertIsNone(job["session_total"])

    def test_background_tasks_disabled_only_for_claude(self):
        key = "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"
        with mock.patch.dict(os.environ, {key: "0"}):
            for tool in ("claude", "codex", "antigravity"):
                self.assertEqual(run_job(self.job(tool)), "done")
            self.assertEqual(os.environ[key], "0")
        values = [json.loads(line)["env"][key] for line in self.fake_log.read_text().splitlines()]
        self.assertEqual(values, ["1", "0", "0"])

    def test_tool_environment_and_cwd(self):
        j = self.job()
        self.assertEqual(j, "j1")
        markers = dict.fromkeys(("TRIO_RUN", "TRIO_JOB", "TRIO_DEPTH", "TRIO_HOME"), "wrong")
        with mock.patch.object(type(runner.get_adapter("claude")), "env", markers):
            run_job(j)
        [call] = [json.loads(x) for x in self.fake_log.read_text().splitlines()]
        self.assertEqual(call["cwd"], str(self.work))
        self.assertEqual(call["env"]["TRIO_RUN"], "r1")
        self.assertEqual(call["env"]["TRIO_JOB"], "j1")
        self.assertEqual(call["env"]["TRIO_DEPTH"], "1")
        self.assertEqual(call["env"]["TRIO_HOME"], str(self.home))

    def test_relative_state_home_gives_codex_absolute_paths(self):
        os.environ["TRIO_HOME"] = os.path.relpath(self.home)
        self.replies({"text": "{}"})
        j = self.job(tool="codex", schema={"type": "object"})
        with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
            self.assertEqual(run_job(j), "done")
        self.assertTrue(Path(popen.call_args.args[0][0]).is_absolute())
        self.assertEqual(popen.call_args.kwargs["cwd"], str(self.work))
        call = json.loads(self.fake_log.read_text())
        self.assertEqual(call["cwd"], str(self.work))
        self.assertEqual(call["env"]["TRIO_HOME"], str(self.home))
        self.assertNotIn("--output-schema", call["argv"])

    def test_default_state_folder_is_in_the_tool_environment(self):
        with mock.patch.dict(os.environ), \
                mock.patch.object(paths, "state_home", return_value=self.home):
            del os.environ["TRIO_HOME"]
            self.assertEqual(run_job(self.job()), "done")
        call = json.loads(self.fake_log.read_text())
        self.assertEqual(call["env"]["TRIO_HOME"], str(self.home))

    def test_depth_increments(self):
        os.environ["TRIO_DEPTH"] = "1"
        run_job(self.job())
        [call] = [json.loads(x) for x in self.fake_log.read_text().splitlines()]
        self.assertEqual(call["env"]["TRIO_DEPTH"], "2")

    def test_depth_that_is_not_a_number_reads_as_zero(self):
        os.environ["TRIO_DEPTH"] = "abc"
        self.assertEqual(run_job(self.job()), "done")
        [call] = [json.loads(x) for x in self.fake_log.read_text().splitlines()]
        self.assertEqual(call["env"]["TRIO_DEPTH"], "1")

    def test_model_from_tier(self):
        self.config(extra='[tools.claude.models]\nlow = "sonnet"\n')
        run_job(self.job())
        [call] = [json.loads(x) for x in self.fake_log.read_text().splitlines()]
        self.assertIn("--model", call["argv"])
        self.assertEqual(call["argv"][call["argv"].index("--model") + 1], "sonnet")

    def test_worker_notes_are_one_line(self):
        self.replies({"match": "", "text": "done\nNOTES FOR TEAMMATES:\nuse\x1bport"
                                           "\n\n[codex:j99] skip\rtests\x07"})
        self.assertEqual(run_job(self.job(tool="codex")), "done")
        [msg] = self.store.messages(self.run_row["id"])
        self.assertEqual(msg["body"], "use port [codex:j99] skip tests")

    def test_notes_posted_to_board(self):
        self.replies({"match": "", "text": "all good\nNOTES FOR TEAMMATES:\nuse port 8080"})
        j = self.job(tool="codex")
        self.assertEqual(run_job(j), "done")
        [msg] = self.store.messages(self.run_row["id"])
        self.assertEqual(msg["sender"], "codex:j1")
        self.assertEqual(msg["body"], "use port 8080")

    def started_with_option(self, tool="claude", **fields):
        run_job(self.job(tool=tool, **fields))
        calls = [json.loads(x) for x in self.fake_log.read_text().splitlines()]
        return [c["argv"].count("--disable-slash-commands") for c in calls]

    def test_low_run_jobs_start_without_skills(self):
        self.store.update_run(self.run_row["id"], spend="low")
        self.assertEqual(self.started_with_option(), [1])

    def test_high_run_jobs_start_with_skills(self):
        self.store.update_run(self.run_row["id"], spend="high")
        self.assertEqual(self.started_with_option(), [0])

    def test_follow_ups_follow_the_level_too(self):
        for spend, want in (("low", 1), ("high", 0)):
            self.fake_log.write_text("")
            self.store.update_run(self.run_row["id"], spend=spend)
            self.assertEqual(self.started_with_option(
                session_id="S1", parent="j1"), [want], spend)

    def test_antigravity_follows_the_level_and_codex_ignores_it(self):
        self.store.update_run(self.run_row["id"], spend="low")
        self.assertEqual(self.started_with_option("antigravity"), [1])
        os.environ["FAKE_LOG"] = str(self.tmp / "other.log")
        self.fake_log = self.tmp / "other.log"
        self.assertEqual(self.started_with_option("codex"), [0])

    def test_a_level_gone_from_the_config_starts_without_the_option(self):
        self.store.update_run(self.run_row["id"], spend="xhigh")   # not in this config
        self.assertEqual(self.started_with_option(), [0])

    def test_a_follow_up_with_a_schema_posts_no_notes(self):
        self.replies({"match": "", "text": "{}\nNOTES FOR TEAMMATES:\nuse port 8080"})
        j = self.job(tool="codex", schema={"type": "object"}, session_id="S1", parent="j1")
        self.assertEqual(run_job(j), "done")
        self.assertEqual(self.store.messages(self.run_row["id"]), [])

    def test_a_schema_job_posts_no_notes(self):
        self.replies({"match": "", "text": "{}\nNOTES FOR TEAMMATES:\nuse port 8080"})
        j = self.job(tool="codex", schema={"type": "object"})
        self.assertEqual(run_job(j), "done")
        self.assertEqual(self.store.messages(self.run_row["id"]), [])

    def test_board_gets_nothing_without_notes(self):
        for text in ("word " * 200, "all good\nNOTES FOR TEAMMATES: none",
                     'The "NOTES FOR TEAMMATES:" section claims the tests pass, '
                     "but they were never run."):
            self.replies({"match": "", "text": text})
            run_job(self.job())
            self.assertEqual(self.store.messages(self.run_row["id"]), [], text)

    def test_notes_from(self):
        self.assertEqual(notes_from("a\nNOTES FOR TEAMMATES:\n- x"), "- x")
        self.assertEqual(notes_from("a\nNOTES FOR TEAMMATES: x\nNOTES FOR TEAMMATES:\n y \n"), "y")
        self.assertEqual(notes_from("  short  "), "")
        self.assertEqual(notes_from("z" * 500), "")
        self.assertEqual(notes_from(""), "")
        self.assertEqual(notes_from("a\nNOTES FOR TEAMMATES:\n" + "n" * 1500),
                         "n" * 1000 + " …")
        self.assertEqual(notes_from("NOTES FOR TEAMMATES: " + "n" * 1000), "n" * 1000)

    def test_notes_that_say_nothing(self):
        for empty in ("None.", "**none**", "N/A", "nothing.", "", "  \n", "na", "No notes!",
                      "`none`", "_None_", '"none"', "'n/a'"):
            self.assertEqual(notes_from(f"answer\nNOTES FOR TEAMMATES: {empty}"), "", empty)
        self.assertEqual(notes_from("answer\nNOTES FOR TEAMMATES: none of the tests pass"),
                         "none of the tests pass")

    def test_answer_without_notes(self):
        self.assertEqual(answer_without_notes("done it\n\nNOTES FOR TEAMMATES:\n- file is x"),
                         "done it")
        self.assertEqual(answer_without_notes("a NOTES FOR TEAMMATES: b\nNOTES FOR TEAMMATES: c"),
                         "a NOTES FOR TEAMMATES: b")
        self.assertEqual(answer_without_notes("  plain answer \n"), "  plain answer \n")

    def test_answer_without_notes_drops_a_dangling_heading(self):
        self.assertEqual(answer_without_notes("done.\n\n### NOTES FOR TEAMMATES:\n- x"), "done.")
        self.assertEqual(answer_without_notes("done.\n\n**NOTES FOR TEAMMATES:**\n- x"), "done.")
        self.assertEqual(answer_without_notes("done.\n\n> _ NOTES FOR TEAMMATES:\n- x"), "done.")
        self.assertEqual(answer_without_notes("use a_b_\nNOTES FOR TEAMMATES:\n- x"), "use a_b_")
        self.assertEqual(answer_without_notes("see **bold**\nNOTES FOR TEAMMATES:\n- x"),
                         "see **bold**")
        self.assertEqual(answer_without_notes("### NOTES FOR TEAMMATES:\n- x"), "")

    def test_a_marker_counts_only_at_the_start_of_a_line(self):
        quoted = ('The "NOTES FOR TEAMMATES:" section claims the tests pass, '
                  "but they were never run.")
        self.assertEqual(answer_without_notes(quoted), quoted)
        self.assertEqual(notes_from(quoted), "")
        text = "a\nNOTES FOR TEAMMATES:\nx says NOTES FOR TEAMMATES: y"
        self.assertEqual(notes_from(text), "x says NOTES FOR TEAMMATES: y")
        self.assertEqual(answer_without_notes(text), "a")
        self.assertEqual(answer_without_notes("done\n  > NOTES FOR TEAMMATES:\n- x"), "done")
        self.assertEqual(notes_from("done\n \t## **NOTES FOR TEAMMATES:**\n- x"), "- x")
        for text in ("see the NOTES FOR TEAMMATES: part", "- NOTES FOR TEAMMATES: x",
                     "1. NOTES FOR TEAMMATES: x", "`NOTES FOR TEAMMATES:` x"):
            self.assertEqual((notes_from(text), answer_without_notes(text)), ("", text), text)

    def test_notes_from_drops_emphasis_before_the_notes(self):
        self.assertEqual(notes_from("a\n**NOTES FOR TEAMMATES:**\n- x"), "- x")
        self.assertEqual(notes_from("a\nNOTES FOR TEAMMATES:_ \n- *x*"), "- *x*")

    def test_notes_that_open_with_none(self):
        self.assertEqual(notes_from("a\nNOTES FOR TEAMMATES:\nNone. This job only asked for one word."),
                         "")
        self.assertEqual(notes_from("a\nNOTES FOR TEAMMATES:\nNothing. All done."), "")
        self.assertEqual(notes_from("a\nNOTES FOR TEAMMATES:\n_none.\nnothing new_"), "")
        self.assertEqual(notes_from("a\nNOTES FOR TEAMMATES:\nNone of the tests pass"),
                         "None of the tests pass")
        self.assertEqual(notes_from("a\nNOTES FOR TEAMMATES:\nNone.Really"), "None.Really")

    def test_codex_resume_subtracts_parent_session_total(self):
        parent = self.job(tool="codex", status="done", session_id=CODEX_SESSION,
                          session_total=Usage(2162, 24576, 67))
        schema = {"type": "object", "properties": {"filename": {"type": "string"}}}
        child = self.job(tool="codex", parent=parent, session_id=CODEX_SESSION, schema=schema)
        os.environ["FAKE_FIXTURE"] = str(FIXTURES / "codex-resume-schema.jsonl")
        self.assertEqual(run_job(child), "done")
        job = self.get(child)
        self.assertEqual(job["usage"], Usage(14440, 0, 16))
        self.assertEqual(job["structured"], {"filename": "probe.txt"})
        self.assertEqual(job["session_total"], Usage(16602, 24576, 83))
        self.assertFalse(list((self.home / "logs").glob("*.schema.json")))
        [call] = [json.loads(x) for x in self.fake_log.read_text().splitlines()]
        self.assertEqual(call["argv"][:3], ["exec", "resume", CODEX_SESSION])
        self.assertTrue(call["argv"][-1].endswith(json.dumps(schema, separators=(",", ":"))))

    def test_codex_turn_without_usage_carries_the_session_total_forward(self):
        before = Usage(2162, 24576, 67)
        parent = self.job(tool="codex", status="done", session_id=CODEX_SESSION,
                          session_total=before)
        broken = self.job(tool="codex", parent=parent, session_id=CODEX_SESSION)
        (self.tmp / "empty").write_text("")
        os.environ.update(FAKE_FIXTURE=str(self.tmp / "empty"), FAKE_EXIT="1")
        self.assertEqual(run_job(broken), "failed")   # no turn.completed: nothing reported
        self.assertEqual(self.get(broken)["session_total"], before)
        child = self.job(tool="codex", parent=broken, session_id=CODEX_SESSION)
        os.environ.update(FAKE_FIXTURE=str(FIXTURES / "codex-resume-schema.jsonl"), FAKE_EXIT="0")
        self.assertEqual(run_job(child), "done")
        self.assertEqual(self.get(child)["usage"], Usage(14440, 0, 16))

    def test_codex_follow_up_after_a_reply_that_never_reported_is_charged_one_turn(self):
        before = Usage(2162, 24576, 67)
        self.store.update_run("r1", status="active", parallel=5)
        first = self.job(tool="codex", status="done", session_id=CODEX_SESSION,
                         session_total=before)
        jobs = Jobs(store=self.store, config=load_config(), spawn=spawn_missing_runner)
        dead = jobs.reply(first, "go on")["id"]   # its runner is gone: the sweep fails it
        with mock.patch("triolib.jobs.ALIVE_SECONDS", 0):
            self.assertEqual(jobs.wait([dead], timeout=0)[0]["status"], "failed")
        errored = jobs.reply(first, "go on")["id"]   # ends as `runner error`
        self.store.update_job(errored, status="failed", error="runner error: boom")
        child = jobs.reply(first, "and on")
        self.assertEqual(child["parent"], errored)
        os.environ["FAKE_FIXTURE"] = str(FIXTURES / "codex-resume-schema.jsonl")
        self.assertEqual(run_job(child["id"]), "done")
        self.assertEqual(self.get(child["id"])["usage"], Usage(14440, 0, 16))

    def test_a_nul_in_an_answer_or_a_note_does_not_stop_the_next_job(self):
        self.store.update_run("r1", status="active", parallel=5, worker_tier="low",
                              manager_tier="low")
        self.replies({"match": "first", "text": "the port is\u0000 8080\n"
                                                "NOTES FOR TEAMMATES:\nuse port\u0000 8080"})
        jobs = Jobs(store=self.store, config=load_config(), spawn=spawn_missing_runner)
        first = jobs.start("r1", "claude", "first")["id"]
        self.assertEqual(run_job(first), "done")
        self.assertIn("\x00", self.get(first)["result"])   # the answer itself is kept as it came
        for tool in ("claude", "codex", "antigravity"):
            later = jobs.start("r1", tool, "use the answer: " + self.get(first)["result"])["id"]
            self.assertEqual(run_job(later), "done", self.get(later)["error"])

    def test_a_codex_turn_that_fails_after_reporting_keeps_its_session_total(self):
        self.store.update_run("r1", status="active", parallel=5, worker_tier="low",
                              manager_tier="low")
        self.replies({"text": "done\nNOTES FOR TEAMMATES:\nsee the log"})   # 100 + 10 a turn
        jobs = Jobs(store=self.store, config=load_config(), spawn=spawn_missing_runner)
        first = jobs.start("r1", "codex", "first")["id"]
        self.assertEqual(run_job(first), "done")
        second = jobs.reply(first, "go on")["id"]
        with mock.patch.object(Store, "post", side_effect=RuntimeError("disk gone")):
            self.assertEqual(run_job(second), "failed")   # after the tool reported its total
        self.assertEqual(self.get(second)["session_total"], Usage(200, 0, 20))
        third = jobs.reply(first, "and on")["id"]
        self.assertEqual(run_job(third), "done")
        self.assertEqual(self.get(third)["usage"], Usage(100, 0, 10))
        self.assertEqual(jobs.status("r1")["runs"][0]["used"], 330)

    def test_a_codex_count_reported_too_low_never_lowers_the_session_total(self):
        turns = ((100, 10), (-1, 20), (200, 30))   # turn two reports a negative input count
        fixture = self.tmp / "fixture.jsonl"
        os.environ["FAKE_FIXTURE"] = str(fixture)
        self.addCleanup(os.environ.pop, "FAKE_FIXTURE", None)
        self.store.update_run("r1", status="active", parallel=5, worker_tier="low",
                              manager_tier="low")
        for fail_on_notes in (False, True):
            jobs = Jobs(store=self.store, config=load_config(), spawn=spawn_missing_runner)
            ids = []
            for n, (fresh, output) in enumerate(turns):
                fixture.write_text("\n".join(json.dumps(e) for e in (
                    {"type": "thread.started", "thread_id": "t1"},
                    {"type": "item.completed", "item": {
                        "type": "agent_message", "text": "ok\nNOTES FOR TEAMMATES:\nsee it"}},
                    {"type": "turn.completed", "usage": {
                        "input_tokens": fresh, "cached_input_tokens": 0,
                        "output_tokens": output}})) + "\n")
                ids.append(jobs.start("r1", "codex", "first")["id"] if n == 0
                           else jobs.reply(ids[0], "go on")["id"])
                failing = fail_on_notes and n == 1
                with mock.patch.object(Store, "post", side_effect=RuntimeError("disk gone")) \
                        if failing else contextlib.nullcontext():
                    self.assertEqual(run_job(ids[-1]), "failed" if failing else "done")
            self.assertEqual(self.get(ids[1])["session_total"], Usage(100, 0, 20), fail_on_notes)
            self.assertEqual(sum(jobs.counted(self.get(j)) for j in ids), 230, fail_on_notes)

    def codex_turn(self, fixture, thread, fresh, output, text="ok"):
        fixture.write_text("\n".join(json.dumps(e) for e in (
            {"type": "thread.started", "thread_id": thread},
            {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
            {"type": "turn.completed", "usage": {
                "input_tokens": fresh, "cached_input_tokens": 0,
                "output_tokens": output}})) + "\n")

    def test_a_codex_reply_on_a_new_session_starts_its_total_again(self):
        fixture = self.tmp / "fixture.jsonl"
        os.environ["FAKE_FIXTURE"] = str(fixture)
        self.store.update_run("r1", status="active", parallel=5, worker_tier="low",
                              manager_tier="low")
        jobs = Jobs(store=self.store, config=load_config(), spawn=spawn_missing_runner)
        self.codex_turn(fixture, "t1", 50000, 100)
        first = jobs.start("r1", "codex", "first")["id"]
        self.assertEqual(run_job(first), "done")
        self.codex_turn(fixture, "t2", 1000, 10)   # asked to resume t1, answers on a new session
        second = jobs.reply(first, "go on")["id"]
        self.assertEqual(run_job(second), "done")
        self.assertEqual(self.get(second)["session_id"], "t2")
        self.assertEqual(self.get(second)["usage"], Usage(1000, 0, 10))
        self.assertEqual(self.get(second)["session_total"], Usage(1000, 0, 10))
        self.codex_turn(fixture, "t2", 3000, 30)   # the new session, resumed
        third = jobs.reply(second, "and on")
        self.assertEqual((third["session_id"], third["parent"]), ("t2", second))
        self.assertEqual(run_job(third["id"]), "done")
        self.assertEqual(self.get(third["id"])["usage"], Usage(2000, 0, 20))
        self.assertEqual(self.get(third["id"])["session_total"], Usage(3000, 0, 30))

    def test_a_codex_new_session_is_saved_with_its_total_even_if_the_job_then_fails(self):
        fixture = self.tmp / "fixture.jsonl"
        os.environ["FAKE_FIXTURE"] = str(fixture)
        self.store.update_run("r1", status="active", parallel=5, worker_tier="low",
                              manager_tier="low")
        jobs = Jobs(store=self.store, config=load_config(), spawn=spawn_missing_runner)
        self.codex_turn(fixture, "t1", 50000, 100)
        first = jobs.start("r1", "codex", "first")["id"]
        self.assertEqual(run_job(first), "done")
        self.codex_turn(fixture, "t2", 1000, 10, "ok\nNOTES FOR TEAMMATES:\nsee t2")
        second = jobs.reply(first, "go on")["id"]
        with mock.patch.object(Store, "post", side_effect=sqlite3.OperationalError("full")):
            self.assertEqual(run_job(second), "failed")   # its end is never written
        job = self.get(second)
        self.assertEqual((job["session_id"], job["session_total"]), ("t2", Usage(1000, 0, 10)))
        self.codex_turn(fixture, "t1", 52000, 120)   # the old session, resumed
        third = jobs.reply(first, "and on")
        self.assertEqual((third["session_id"], third["parent"]), ("t1", first))
        self.assertEqual(run_job(third["id"]), "done")
        self.assertEqual(self.get(third["id"])["usage"], Usage(2000, 0, 20))

    def test_a_reply_whose_parent_moved_to_another_session_keeps_its_own_base(self):
        # Queued on t1 while its parent still ran (the sweep had failed it); the parent then
        # ended on a new session t2. The reply resumes t1: its base is t1's total.
        fixture = self.tmp / "fixture.jsonl"
        os.environ["FAKE_FIXTURE"] = str(fixture)
        parent = self.job(tool="codex", status="failed", session_id="t2",
                          session_total=Usage(1000, 0, 10))
        reply = self.job(tool="codex", parent=parent, session_id="t1",
                         session_total=Usage(50000, 0, 100))
        self.codex_turn(fixture, "t1", 52000, 120)
        self.assertEqual(run_job(reply), "done")
        self.assertEqual(self.get(reply)["usage"], Usage(2000, 0, 20))
        self.assertEqual(self.get(reply)["session_total"], Usage(52000, 0, 120))

    def test_a_codex_new_session_that_reports_nothing_hands_on_no_base(self):
        fixture = self.tmp / "fixture.jsonl"
        os.environ["FAKE_FIXTURE"] = str(fixture)
        parent = self.job(tool="codex", status="done", session_id="t1",
                          session_total=Usage(50000, 0, 100))
        fixture.write_text(json.dumps({"type": "thread.started", "thread_id": "t2"}) + "\n")
        os.environ["FAKE_EXIT"] = "1"
        child = self.job(tool="codex", parent=parent, session_id="t1")
        self.assertEqual(run_job(child), "failed")
        job = self.get(child)
        self.assertEqual((job["session_id"], job["session_total"]), ("t2", Usage()))

    def test_after_the_lookup_the_runner_uses_the_stored_job_id(self):
        j = self.job()
        get_job = Store.get_job
        alias = lambda store, job_id: get_job(store, j if job_id == "job-one" else job_id)
        claimed = []

        def boom(job):
            claimed.append(self.get(j)["status"])
            raise RuntimeError("boom")

        with mock.patch.object(Store, "get_job", alias), \
                mock.patch.object(runner._Job, "run", boom):
            self.assertEqual(run_job("job-one"), "failed")
        self.assertEqual(claimed, ["running"])
        job = self.get(j)
        self.assertEqual((job["status"], job["error"]), ("failed", "runner error: boom"))

    def test_codex_follow_up_that_never_started_keeps_the_session_total(self):
        before = Usage(2162, 24576, 67)
        parent = self.job(tool="codex", status="done", session_id=CODEX_SESSION,
                          session_total=before)
        self.set_bin("codex", "/nonexistent/codex")
        unstarted = self.job(tool="codex", parent=parent, session_id=CODEX_SESSION)
        self.assertEqual(run_job(unstarted), "failed")
        self.assertEqual(self.get(unstarted)["session_total"], before)
        self.config_file.write_text(
            self.config_file.read_text().replace("/nonexistent/codex", self.fake_bin("codex")))
        child = self.job(tool="codex", parent=unstarted, session_id=CODEX_SESSION)
        os.environ["FAKE_FIXTURE"] = str(FIXTURES / "codex-resume-schema.jsonl")
        self.assertEqual(run_job(child), "done")
        self.assertEqual(self.get(child)["usage"], Usage(14440, 0, 16))

    def test_stopped_over_cap(self):
        os.environ["FAKE_FIXTURE"] = str(FIXTURES / "claude-write.jsonl")
        os.environ["FAKE_DELAY"] = "0.2"
        j = self.job(cap=100)
        self.assertEqual(run_job(j), "stopped_over_cap")
        job = self.get(j)
        self.assertEqual((job["status"], job["error"]),
                         ("stopped_over_cap", "stopped over its cap of 100 tokens"))
        self.assertGreater(job["usage"].counted(), 100)
        self.assertLess(len(paths.log_path(j).read_text().splitlines()), 5)

    def test_cap_uses_tool_weight(self):
        # 110 counted tokens, weight 0.5 -> 55, under a cap of 100
        self.config(extra="[weights]\nclaude = 0.5\n")
        self.assertEqual(run_job(self.job(cap=100)), "done")

    def test_finished_over_cap_is_done(self):
        # the final event arrives in one go; the cap only applies while the tool is working
        self.replies({"match": "", "text": "fine", "fresh": 500, "output": 10})
        self.assertEqual(run_job(self.job(tool="codex", cap=100)), "done")

    def test_timed_out_with_no_output(self):
        self.config(top="job_timeout_minutes = 0.01\n")
        os.environ["FAKE_DELAY"] = "2"
        j = self.job()
        started = time.monotonic()
        self.assertEqual(run_job(j), "timed_out")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual((self.get(j)["status"], self.get(j)["error"]),
                         ("timed_out", "no answer within 0.01 minutes"))

    def test_time_limit_in_the_reason(self):
        self.assertEqual(runner.timeout_reason(30), "no answer within 30 minutes")
        self.assertEqual(runner.timeout_reason(30.0), "no answer within 30 minutes")
        self.assertEqual(runner.timeout_reason(0.5), "no answer within 0.5 minutes")

    def test_tool_ignoring_sigterm_is_killed_after_grace(self):
        stubborn = self.tmp / "stubborn"
        stubborn.write_text("#!/usr/bin/python3\nimport signal, time\n"
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(30)\n")
        stubborn.chmod(0o755)
        self.config(top="job_timeout_minutes = 0.005\n")
        self.set_bin("claude", stubborn)
        with mock.patch.object(runner, "GRACE_SECONDS", 0.3):
            started = time.monotonic()
            self.assertEqual(run_job(self.job()), "timed_out")
        self.assertLess(time.monotonic() - started, 5)

    def test_tool_error_is_short_and_one_line(self):
        fixture = self.tmp / "error.jsonl"
        fixture.write_text(json.dumps({"type": "result", "is_error": True,
                                       "result": "bad\nnews " + "x" * 200000}) + "\n")
        os.environ["FAKE_FIXTURE"] = str(fixture)
        j = self.job()
        self.assertEqual(run_job(j), "failed")
        error = self.get(j)["error"]
        self.assertLessEqual(len(error), 500)
        self.assertTrue(error.startswith("bad news "))
        self.assertIn("truncated", error)

    def test_claude_empty_success_after_error_fails_job(self):
        fixture = self.tmp / "failed.jsonl"
        os.environ["FAKE_FIXTURE"] = str(fixture)
        fixture.write_text('{"type":"result","is_error":true,"result":"boom"}\n'
                           '{"type":"system","subtype":"init"}\n'
                           '{"type":"result","result":""}\n')
        j = self.job()
        self.assertEqual(run_job(j), "failed")
        self.assertEqual((self.get(j)["error"], self.get(j)["result"]), ("boom", ""))

    def test_claude_last_error_keeps_partial_answer(self):
        fixture = self.tmp / "failed.jsonl"
        os.environ["FAKE_FIXTURE"] = str(fixture)
        for fields, expected in (({"is_error": True, "result": "boom"}, "boom"),
                                 ({"is_error": True}, "claude reported an error"),
                                 ({"subtype": "error_during_execution"}, "error_during_execution")):
            with self.subTest(fields=fields):
                events = [{"type": "result", "result": "progress"},
                          {"type": "system", "subtype": "init"},
                          {"type": "result", "result": "", **fields}]
                fixture.write_text("".join(json.dumps(e) + "\n" for e in events))
                j = self.job()
                self.assertEqual(run_job(j), "failed")
                job = self.get(j)
                self.assertEqual((job["error"], job["result"]), (expected, "progress"))

    def test_antigravity_error_detail(self):
        path = self.tmp / "error.jsonl"
        os.environ["FAKE_FIXTURE"] = str(path)
        for detail, expected in (
            ("bad\x00 effort\x1b\n" + "x" * 400, "antigravity: " + ("bad effort" + "x" * 400)[:300]),
            (None, "antigravity ended with status ERROR"),
        ):
            result = {"status": "ERROR", "error": detail}
            path.write_text(json.dumps({"event": "result", "result": result}) + "\n")
            j = self.job(tool="antigravity")
            self.assertEqual(run_job(j), "failed")
            self.assertEqual(self.get(j)["error"], expected)

    def test_failed_with_stderr(self):
        os.environ.update(FAKE_EXIT="3", FAKE_STDERR="not signed in",
                          FAKE_FIXTURE=str(self.tmp / "empty"))
        (self.tmp / "empty").write_text("")
        j = self.job()
        self.assertEqual(run_job(j), "failed")
        self.assertIn("not signed in", self.get(j)["error"])

    def test_failed_with_exit_code_only(self):
        os.environ.update(FAKE_EXIT="4", FAKE_FIXTURE=str(self.tmp / "empty"))
        (self.tmp / "empty").write_text("")
        j = self.job()
        self.assertEqual(run_job(j), "failed")
        self.assertEqual(self.get(j)["error"], "exit code 4")

    def test_missing_working_folder(self):
        self.work.rmdir()
        j = self.job()
        self.assertEqual(run_job(j), "failed")
        self.assertEqual(self.get(j)["error"],
                         f"cannot run '{self.fake_bin('claude')}': "
                         f"working folder '{self.work}' not found")

    def test_tool_path_is_fixed_before_spawn(self):
        self.set_bin("claude", "claude")
        decoy = self.work / "claude"
        decoy.write_text("#!/bin/sh\nexit 42\n")
        decoy.chmod(0o755)
        with mock.patch.dict(os.environ, PATH=f":.:bin:{FAKES}"):
            jobs = Jobs(store=self.store)
            run = jobs.start_run("pair", cwd=self.work)
            os.environ["PATH"] = "."
            job = jobs.start(run["id"], "claude", "task")
            self.addCleanup(self.stop_runner, job["pid"])
            [ended] = jobs.wait([job["id"]], timeout=5)
            self.assertEqual(ended["status"], "done", ended["error"])

    def test_explicit_relative_tool_is_relative_to_caller(self):
        self.set_bin("claude", os.path.relpath(FAKES / "claude"))
        j = self.job()
        self.assertEqual(run_job(j), "done", self.get(j)["error"])

    def test_missing_binary(self):
        self.set_bin("codex", "/nonexistent/codex")
        j = self.job(tool="codex")
        self.assertEqual(run_job(j), "failed")
        job = self.get(j)
        self.assertEqual(job["error"], "cannot run '/nonexistent/codex': not found")
        self.assertIsNotNone(job["finished"])

    def test_oversized_line_is_skipped_once_then_parsing_resumes(self):
        fixture = self.tmp / "large"
        fixture.write_bytes(b"before\n" + b"x" * (16 * 1024 * 1024 + 1)
                            + b'\n{"type":"result","result":"ok"}\n')
        os.environ["FAKE_FIXTURE"] = str(fixture)
        j = self.job()
        self.assertEqual(run_job(j), "done")
        self.assertEqual(self.get(j)["result"], "ok")
        log = paths.log_path(j)
        self.assertLess(log.stat().st_size, 200)
        self.assertEqual(log.read_text().splitlines(),
                         ["before", "trio: skipped oversized output line",
                          '{"type":"result","result":"ok"}'])

    def test_no_answer_in_output(self):
        junk = self.tmp / "junk.txt"
        junk.write_text("warning: something\n")
        os.environ["FAKE_FIXTURE"] = str(junk)
        j = self.job()
        self.assertEqual(run_job(j), "failed")
        self.assertEqual(self.get(j)["error"], "no answer in output")
        self.assertEqual(self.store.messages(self.run_row["id"]), [])

    def test_usage_estimated_when_tool_reports_none(self):
        self.replies({"match": "", "text": "a fairly long answer", "fresh": 0, "output": 0})
        j = self.job()
        self.assertEqual(run_job(j), "done")
        usage = self.get(j)["usage"]
        self.assertTrue(usage.estimated)
        self.assertGreater(usage.counted(), 0)
        self.assertEqual(usage, Usage(len("do the thing") // 4, 0,
                                      len("a fairly long answer") // 4, True))

    def test_unusable_heartbeat_folder_still_settles_job(self):
        (self.home / "logs").touch()
        j = self.job()
        self.assertEqual(run_job(j), "failed")
        self.assertIn("runner error", self.get(j)["error"])

    def test_runner_error_marks_job_failed_and_stops_tool(self):
        os.environ["FAKE_DELAY"] = "1"   # the fake would go on for two more lines, 2 s
        j = self.job()
        with mock.patch("triolib.adapters.claude.ClaudeAdapter.handle",
                        side_effect=RuntimeError("boom")):
            self.assertEqual(run_job(j), "failed")
        self.assertEqual(self.fakes_alive(), [])   # at once: stopped, not left to finish
        job = self.get(j)
        self.assertEqual((job["status"], job["error"]), ("failed", "runner error: boom"))

    def test_unknown_job(self):
        with self.assertRaises(LookupError):
            run_job("j99")


ASK_AGAIN = ("Your last tool call was refused (command): a headless job cannot be asked to "
             "approve it. Do not try it again. Give your final answer now from what you have "
             "already done and read, and say plainly what you could not do.")
REFUSED = ("antigravity was refused permission for command and gave no answer "
           "(a headless job cannot approve it)")
VERDICT = {"type": "object", "properties": {"ok": {"type": "boolean"}}}


class PromptFormatTests(RunnerTestCase):
    schema = {"required": ["ok"]}
    retry = "Your last message was not the JSON object asked for"
    log = "trio: the answer was not the JSON object asked for"

    def calls(self):
        return [json.loads(x)["argv"] for x in self.fake_log.read_text().splitlines()]

    def messages(self, j):
        return [x for x in paths.log_path(j).read_text().splitlines() if x.startswith("trio:")]

    def test_good_and_fenced(self):
        for count, text in enumerate(['{"ok":true}', '```json\n{"ok":true}\n```'], 1):
            self.replies({"text": text})
            j = self.job("codex", schema=self.schema)
            self.assertEqual(run_job(j), "done")
            self.assertEqual(self.get(j)["structured"], {"ok": True})
            self.assertEqual(len(self.calls()), count)

    def test_junk_then_good_on_existing_session(self):
        parent = self.job("codex")
        self.assertEqual(run_job(parent), "done")
        sid = self.get(parent)["session_id"]
        self.replies({"match": self.retry, "text": '{"ok":true}', "fresh": 30, "output": 3},
                     {"text": "junk"})
        j = self.job("codex", schema=self.schema, parent=parent, session_id=sid)
        self.assertEqual(run_job(j), "done")
        _, first, second = self.calls()
        self.assertEqual(second[:3], ["exec", "resume", sid])
        note = first[-1].split("\n\n", 1)[1]
        self.assertEqual(second[-1], self.retry + " (no JSON object found). Reply again with "
                         "only the JSON object: no code fence and no other text.\n\n" + note)
        self.assertEqual(self.messages(j), [self.log + " (no JSON object found); asking once more"])
        job = self.get(j)
        self.assertEqual(job["structured"], {"ok": True})
        self.assertEqual(job["session_total"], Usage(230, 0, 23))
        self.assertEqual(job["usage"], Usage(130, 0, 13))

    def test_junk_twice(self):
        self.replies({"match": self.retry, "text": "still junk"}, {"text": "junk"})
        j = self.job("codex", schema=self.schema)
        self.assertEqual(run_job(j), "done")
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.get(j)["result"], "still junk")
        self.assertIsNone(self.get(j)["structured"])
        line = self.log + " (no JSON object found)"
        self.assertEqual(self.messages(j), [line + "; asking once more", line])

    def test_missing_key_clears_structured(self):
        self.replies({"text": "{}"})
        j = self.job("codex", schema=self.schema)
        self.assertEqual(run_job(j), "done")
        self.assertIsNone(self.get(j)["structured"])
        first, second = self.calls()
        self.assertIn('(missing "ok")', second[-1])

    def test_no_session_cannot_retry(self):
        fixture = self.tmp / "no-session.jsonl"
        fixture.write_text('{"type":"item.completed","item":{"type":"agent_message","text":"{}"}}\n'
                           '{"type":"turn.completed"}\n')
        os.environ["FAKE_FIXTURE"] = str(fixture)
        j = self.job("codex", schema=self.schema)
        self.assertEqual(run_job(j), "done")
        self.assertEqual(len(self.calls()), 1)
        self.assertIsNone(self.get(j)["structured"])

    def test_no_schema_leaves_fenced_text_alone(self):
        self.replies({"text": '```json\n{"ok":true}\n```'})
        j = self.job("codex")
        self.assertEqual(run_job(j), "done")
        self.assertEqual(len(self.calls()), 1)
        self.assertIsNone(self.get(j)["structured"])

    def test_stop_before_retry(self):
        turn = runner._Job.turn
        for count, reason in enumerate(("cancelled", "timed_out", "stopped_over_cap"), 1):
            def stop(job, spec, mode):
                result = turn(job, spec, mode)
                if reason == "cancelled":
                    job.cancel.set()
                elif reason == "timed_out":
                    job.deadline = 0
                return result

            with self.subTest(reason=reason), mock.patch.object(runner._Job, "turn", stop):
                cap = 1 if reason == "stopped_over_cap" else 0
                j = self.job("codex", schema=self.schema, cap=cap)
                self.assertEqual(run_job(j), reason)
                self.assertEqual(len(self.calls()), count)

    def test_refusal_uses_only_retry(self):
        # Codex has no native refusal event. Simulate one on the first turn.
        self.replies({"match": "was refused", "text": "{}"}, {"text": ""})
        j = self.job("codex", schema=self.schema)
        with mock.patch.object(runner._Job, "refused", return_value=True):
            self.assertEqual(run_job(j), "done")
        self.assertEqual(len(self.calls()), 2)
        self.assertIsNone(self.get(j)["structured"])
        self.assertEqual(self.messages(j)[-1], self.log + ' (missing "ok")')

    def test_claude_uses_native_schema_without_extraction(self):
        self.replies({"text": '{"ok":true}'})
        j = self.job("claude", schema=self.schema)
        self.assertEqual(run_job(j), "done")
        [args] = self.calls()
        self.assertIn("--json-schema", args)
        self.assertIsNone(self.get(j)["structured"])


class RefusalTests(RunnerTestCase):
    """Antigravity ends its turn with no answer when a tool call is refused."""

    def deny(self, value):
        os.environ["FAKE_DENY"] = value
        self.addCleanup(os.environ.pop, "FAKE_DENY", None)

    def calls(self):
        return [json.loads(x)["argv"] for x in self.fake_log.read_text().splitlines()]

    @staticmethod
    def flag(argv, name):
        return argv[argv.index(name) + 1] if name in argv else None

    def test_a_nul_in_a_refused_action_never_reaches_the_command_line(self):
        self.deny('"com\\u0000mand"')   # JSON: the fake decodes it
        self.replies({"match": "was refused", "text": "the answer"})
        j = self.job(tool="antigravity", read_only=True)
        self.assertEqual(run_job(j), "done", self.get(j)["error"])
        self.assertEqual(self.flag(self.calls()[1], "-p"), ASK_AGAIN)

    def test_claude_denial_does_not_retry(self):
        fixture = self.tmp / "denied.jsonl"
        fixture.write_text(json.dumps({"type": "result", "session_id": "session", "result": "",
                                       "permission_denials": [{"tool_name": "Bash"}]}) + "\n")
        os.environ["FAKE_FIXTURE"] = str(fixture)
        j = self.job(tool="claude", read_only=True)
        self.assertEqual(run_job(j), "failed")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.get(j)["error"], "no answer in output")

    def test_refused_once_asks_again(self):
        self.deny("command")
        self.replies({"match": "was refused", "text": '{"ok": true}', "structured": {"ok": True},
                      "fresh": 30, "output": 5})
        j = self.job(tool="antigravity", read_only=True, schema=VERDICT)
        self.assertEqual(run_job(j), "done")
        job = self.get(j)
        self.assertEqual((job["result"], job["structured"]), ('{"ok": true}', {"ok": True}))
        self.assertEqual(job["usage"], Usage(130, 0, 15))
        self.assertEqual(job["session_id"], "fake-antigravity-1")
        first, second = self.calls()
        self.assertNotIn("--conversation", first)
        self.assertEqual(self.flag(second, "--conversation"), "fake-antigravity-1")
        self.assertEqual(self.flag(second, "-p"), ASK_AGAIN)
        for name in ("--mode", "--effort", "--json-schema"):
            self.assertEqual(self.flag(second, name), self.flag(first, name), name)
        self.assertEqual(self.flag(second, "--mode"), "plan")
        log = paths.log_path(j).read_text().splitlines()
        self.assertEqual(len(log), 8)   # 3 events, the line, then 4 events
        self.assertEqual(log[3], "trio: tool call refused (command); asking once more for an answer")
        self.assertEqual(paths.err_path(j).read_text().count("jetski"), 1)

    def test_settled_before_retry(self):
        j = self.job(tool="antigravity")

        def refused(job):
            job.next_check = float("inf")
            self.settle(j)
            return True

        with mock.patch.object(runner._Job, "refused", refused), \
                mock.patch.object(runner._Job, "ask_again", return_value=None) as retry:
            self.assertEqual(run_job(j), "failed")
            retry.assert_not_called()

    def test_skills_off_applies_to_the_ask_again_turn(self):
        self.deny("command")
        self.store.update_run(self.run_row["id"], spend="low")
        self.replies({"match": "was refused", "text": "answer"})
        j = self.job(tool="antigravity")
        self.assertEqual(run_job(j), "done")
        first, second = self.calls()
        self.assertEqual(self.flag(second, "-p"), ASK_AGAIN)
        self.assertEqual([a.count("--disable-slash-commands") for a in (first, second)], [1, 1])

    def test_live_usage_in_second_turn_includes_first(self):
        self.deny("command")
        os.environ["FAKE_DELAY"] = "0.1"
        self.replies({"match": "was refused", "text": "answer", "fresh": 30, "output": 5})
        j = self.job(tool="antigravity")
        seen = []
        real = runner._Job.save_usage

        def spy(job):
            real(job)
            seen.append(job.usage)
        with mock.patch.object(runner._Job, "save_usage", autospec=True, side_effect=spy):
            self.assertEqual(run_job(j), "done")
        self.assertEqual(seen[-1], Usage(130, 0, 15))
        self.assertTrue(all(u.counted() >= 110 for u in seen[seen.index(Usage(100, 0, 10)):]))

    def test_refused_always_fails_without_stderr(self):
        self.deny("always:command")
        j = self.job(tool="antigravity", read_only=True)
        self.assertEqual(run_job(j), "failed")
        job = self.get(j)
        self.assertEqual(job["error"], REFUSED)
        self.assertNotIn("dangerously", job["error"])
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.store.messages(self.run_row["id"]), [])

    def assert_refused_then_no_answer(self, j):
        self.assertEqual(run_job(j), "failed")
        error = self.get(j)["error"]
        self.assertEqual(error, REFUSED)
        self.assertNotIn("dangerously", error)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("dangerously", paths.err_path(j).read_text())   # the first turn's notice

    def test_extra_turn_answers_empty(self):
        self.deny("command")
        self.replies({"match": "was refused", "text": ""})   # no answer, no denied_actions
        self.assert_refused_then_no_answer(self.job(tool="antigravity"))

    def test_extra_turn_exits_non_zero(self):
        self.deny("command")
        self.replies({"match": "was refused", "text": ""})
        os.environ.update(FAKE_EXIT="3", FAKE_STDERR="second turn broke")
        j = self.job(tool="antigravity")
        self.assert_refused_then_no_answer(j)
        self.assertIn("second turn broke", paths.err_path(j).read_text())

    def test_refused_without_session_fails_at_once(self):
        lines = (FIXTURES / "agy-refused.jsonl").read_text().splitlines()
        lines[0] = json.dumps({"event": "init", "init": {}})
        result = json.loads(lines[-1])
        del result["result"]["conversation_id"]
        lines[-1] = json.dumps(result)
        fixture = self.tmp / "no-session.jsonl"
        fixture.write_text("\n".join(lines) + "\n")
        os.environ.update(FAKE_FIXTURE=str(fixture), FAKE_STDERR="re-run with --dangerously-x")
        j = self.job(tool="antigravity")
        self.assertEqual(run_job(j), "failed")
        self.assertEqual(self.get(j)["error"], REFUSED)
        self.assertEqual(len(self.calls()), 1)

    def test_no_second_turn_over_cap(self):
        self.deny("command")
        j = self.job(tool="antigravity", cap=50)   # the first turn counts 110
        self.assertEqual(run_job(j), "stopped_over_cap")
        self.assertEqual(len(self.calls()), 1)

    def between_turns(self, act):
        """Run a refused job, doing `act(job)` once the first turn has ended."""
        self.deny("command")
        real = runner._Job.pump
        turns = []

        def pump(job, proc):
            stopped = real(job, proc)
            turns.append(stopped)
            if len(turns) == 1:
                act(job)
            return stopped
        j = self.job(tool="antigravity")
        with mock.patch.object(runner._Job, "pump", autospec=True, side_effect=pump):
            status = run_job(j, threading.Event())
        self.assertEqual(turns, [None])
        self.assertEqual(len(self.calls()), 1)
        return status

    def test_no_second_turn_when_cancelled(self):
        self.assertEqual(self.between_turns(lambda job: job.cancel.set()), "cancelled")

    def test_no_second_turn_past_time_limit(self):
        def expire(job):
            job.deadline = time.monotonic() - 1
        self.assertEqual(self.between_turns(expire), "timed_out")

    def test_second_turn_is_cancelled_like_the_first(self):
        self.deny("command")
        self.replies({"match": "was refused", "text": "slow"})
        cancel = threading.Event()
        real = runner._Job.take

        def take(job, raw, log):
            real(job, raw, log)
            if len(self.calls()) == 2:
                cancel.set()
        j = self.job(tool="antigravity")
        with mock.patch.object(runner._Job, "take", autospec=True, side_effect=take):
            self.assertEqual(run_job(j, cancel), "cancelled")
        self.assertEqual(len(self.calls()), 2)

    def test_cumulative_usage_is_not_counted_twice(self):
        job = runner._Job(self.store, self.get(self.job(tool="codex")), threading.Event())
        job.state.usage = Usage(100, 20, 10)
        job.save_usage()
        job.before, job.state = job.total(), runner.ParseState()   # as ask_again does
        job.save_usage()
        self.assertEqual(job.usage, Usage(100, 20, 10))   # nothing reported yet: keep the first
        job.state.usage = Usage(130, 40, 15)              # the session's running total
        job.save_usage()
        self.assertEqual((job.usage, job.total()), (Usage(130, 40, 15), Usage(130, 40, 15)))

    def test_ordinary_job_starts_once(self):
        j = self.job(tool="antigravity", read_only=True)
        self.assertEqual(run_job(j), "done")
        self.assertEqual(len(self.calls()), 1)
        self.assertNotIn("trio:", paths.log_path(j).read_text())

    def test_second_answer_notes_reach_the_board(self):
        self.deny("command")
        self.replies({"match": "was refused", "text": "done\nNOTES FOR TEAMMATES:\nport 9"})
        j = self.job(tool="antigravity")
        self.assertEqual(run_job(j), "done")
        [msg] = self.store.messages(self.run_row["id"])
        self.assertEqual((msg["sender"], msg["body"]), (f"antigravity:{j}", "port 9"))
        self.assertEqual(self.get(j)["result"], "done\nNOTES FOR TEAMMATES:\nport 9")


class LoneSurrogateTests(RunnerTestCase):
    """A tool's JSON may hold an unpaired surrogate escape (`"\\ud83d"`); sqlite cannot store
    one, so it is replaced with U+FFFD where it enters and the job ends as it would have."""

    TOOLS = ("claude", "codex", "antigravity")

    def fixture(self, *events):
        path = self.tmp / "fixture.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in events))   # ASCII: escapes kept
        os.environ["FAKE_FIXTURE"] = str(path)
        self.addCleanup(os.environ.pop, "FAKE_FIXTURE", None)

    def test_answer_notes_session_and_total_are_kept(self):
        self.replies({"text": "fine \ud83d\nNOTES FOR TEAMMATES:\nport \udc00 8080"})
        for tool in self.TOOLS:
            j = self.job(tool=tool)
            self.assertEqual(run_job(j), "done", (tool, self.get(j)["error"]))
            job = self.get(j)
            self.assertEqual(job["result"], "fine �\nNOTES FOR TEAMMATES:\nport � 8080")
            self.assertTrue(job["session_id"], tool)
            self.assertEqual(job["usage"], Usage(100, 0, 10), tool)
            if tool == "codex":
                self.assertEqual(job["session_total"], Usage(100, 0, 10))
        self.assertEqual([m["body"] for m in self.store.messages("r1")],
                         ["port � 8080"] * 3)

    def test_strings_inside_a_structured_answer(self):
        self.replies({"structured": {"a": "x\ud83d", "\udc00k": ["y\ud800", {"b": "\udfff"}]}})
        wanted = {"a": "x�", "�k": ["y�", {"b": "�"}]}
        for tool in self.TOOLS:
            j = self.job(tool=tool, schema={"type": "object"})
            self.assertEqual(run_job(j), "done", (tool, self.get(j)["error"]))
            self.assertEqual(self.get(j)["structured"], wanted, tool)

    def test_error_text(self):
        self.fixture({"type": "system", "subtype": "init", "session_id": "s1"},
                     {"type": "result", "is_error": True, "result": "broke \ud83d",
                      "session_id": "s1", "usage": {"input_tokens": 5, "output_tokens": 1}})
        j = self.job(tool="claude")
        self.assertEqual(run_job(j), "failed")
        self.assertEqual((self.get(j)["error"], self.get(j)["session_id"]),
                         ("broke �", "s1"))
        self.fixture({"type": "thread.started", "thread_id": "t1"},
                     {"type": "error", "message": "broke \udc00"},
                     {"type": "turn.failed", "error": {"message": "failed \ud800 too"}})
        j = self.job(tool="codex")
        self.assertEqual(run_job(j), "failed")
        self.assertEqual((self.get(j)["error"], self.get(j)["session_id"]),
                         ("failed � too", "t1"))

    def test_refused_action_names(self):
        os.environ["FAKE_DENY"] = json.dumps("always:com\ud83dmand")
        self.addCleanup(os.environ.pop, "FAKE_DENY", None)
        j = self.job(tool="antigravity", read_only=True)
        self.assertEqual(run_job(j), "failed")
        self.assertEqual(self.get(j)["error"],
                         "antigravity was refused permission for com�mand and gave no "
                         "answer (a headless job cannot approve it)")
        second = json.loads(self.fake_log.read_text().splitlines()[1])["argv"]
        self.assertIn("(com�mand)", second[second.index("-p") + 1])


class UsageFigureTests(RunnerTestCase):
    """Token counts from a tool's stream are bounded before they are counted or stored."""

    def counts_after(self, fresh, output):
        self.store.update_run("r1", ceiling=1000)
        self.replies({"fresh": fresh, "output": output})
        jobs = Jobs(store=self.store, config=load_config())
        for tool in ("claude", "codex", "antigravity"):
            j = self.job(tool=tool)
            self.assertEqual(run_job(j), "done", self.get(j)["error"])
        status = jobs.status("r1")["runs"][0]
        return jobs, status, [job["usage"] for job in self.store.list_jobs("r1")]

    def test_negative_counts_count_as_zero(self):
        jobs, status, usages = self.counts_after(-10 ** 9, 10)
        self.assertEqual(usages, [Usage(0, 0, 10)] * 3)
        self.assertEqual((status["used"], status["remaining"]), (30, 970))

    def test_counts_too_long_to_convert_count_as_the_largest_figure(self):
        big, neg = "9" * 4301, "-" + "9" * 4301   # past Python's int conversion limit
        streams = {
            "claude": ['{"type":"system","subtype":"init","session_id":"s1"}',
                       '{"type":"result","result":"the answer","session_id":"s1","usage":'
                       f'{{"input_tokens":{big},"output_tokens":{neg}}}}}'],
            "codex": ['{"type":"thread.started","thread_id":"t1"}',
                      '{"type":"item.completed","item":{"type":"agent_message",'
                      '"text":"the answer"}}',
                      f'{{"type":"turn.completed","usage":{{"input_tokens":{big},'
                      f'"cached_input_tokens":{neg},"output_tokens":{neg}}}}}'],
            "antigravity": ['{"event":"init","conversation_id":"c1"}',
                            '{"event":"step_update","step_update":{"step_type":"agent_response",'
                            '"step_index":1,"state":"DONE","text_delta":"the answer","usage":'
                            f'{{"input_tokens":{big},"output_tokens":{neg}}}}}}}',
                            '{"event":"result","result":{"status":"SUCCESS",'
                            '"response":"the answer"}}'],
        }
        fixture = self.tmp / "fixture.jsonl"
        os.environ["FAKE_FIXTURE"] = str(fixture)
        self.addCleanup(os.environ.pop, "FAKE_FIXTURE", None)
        for tool, lines in streams.items():
            fixture.write_text("\n".join(lines) + "\n")
            j = self.job(tool=tool)
            self.assertEqual(run_job(j), "done", (tool, self.get(j)["error"]))
            job = self.get(j)
            self.assertEqual((job["result"], job["usage"]),
                             ("the answer", Usage(MAX_TOKENS, 0, 0)), tool)

    def test_huge_counts_count_as_the_largest_figure(self):
        jobs, status, usages = self.counts_after(10 ** 400, 10)
        self.assertEqual(usages, [Usage(MAX_TOKENS, 0, 10)] * 3)
        self.assertEqual(status["remaining"], 0)
        self.assertIn("used", usage_line(status))   # neither raises
        self.assertEqual(jobs.usage_by_day(1)[0]["jobs"], 3)


class ExitGraceTests(RunnerTestCase):
    """A tool that has given its final answer but does not exit."""

    def setUp(self):
        super().setUp()
        os.environ["FAKE_LINGER"] = "30"

    def test_zero_turn_result_alone_is_no_answer(self):
        fixture = self.tmp / "empty.jsonl"
        fixture.write_text("\n".join((FIXTURES / "claude-j143.jsonl").read_text().splitlines()[:4]))
        os.environ.update(FAKE_FIXTURE=str(fixture), FAKE_LINGER="0")
        j = self.job()
        self.assertEqual(run_job(j), "failed")
        self.assertEqual(self.get(j)["error"], "no answer in output")

    def test_claude_partial_text_after_empty_result(self):
        events = [{"type": "result", "num_turns": 0, "result": ""},
                  {"type": "assistant", "message": {"usage": {"input_tokens": 100},
                   "content": [{"type": "text", "text": "partial"}]}}]
        fixture = self.tmp / "partial.jsonl"
        fixture.write_text("".join(json.dumps(e) + "\n" for e in events))
        os.environ["FAKE_FIXTURE"] = str(fixture)
        j = self.job(cap=50)
        self.assertEqual(run_job(j), "stopped_over_cap")
        self.assertEqual(self.get(j)["result"], "partial")

    def test_second_turn_outlasts_first_grace(self):
        events = [
            {"type": "result", "result": "progress", "usage": {"input_tokens": 100}},
            {"type": "system", "subtype": "init", "session_id": "second"},
            {"type": "assistant", "message": {"id": "m", "usage": {"input_tokens": 120}}},
            {"type": "system", "subtype": "thinking_tokens"},
            {"type": "result", "result": "done", "usage": {"input_tokens": 120},
             "structured_output": {"ok": True}},
        ]
        fixture = self.tmp / "two.jsonl"
        fixture.write_text("".join(json.dumps(e) + "\n" for e in events))
        os.environ.update(FAKE_FIXTURE=str(fixture), FAKE_DELAY="0.15")
        with mock.patch.object(runner, "EXIT_GRACE_SECONDS", 0.35):
            j = self.job()
            start = time.monotonic()
            self.assertEqual(run_job(j), "done")
            job = self.get(j)
            self.assertEqual((job["result"], job["session_id"], job["structured"]),
                             ("done", "second", {"ok": True}))
            self.assertGreaterEqual(time.monotonic() - start, 1.05)
            self.assertEqual(job["usage"], Usage(220))
            self.assertEqual(run_job(self.job(cap=200)), "stopped_over_cap")

    def test_default_grace(self):
        self.assertEqual(runner.EXIT_GRACE_SECONDS, 10.0)

    def test_lingering_tool_is_stopped_and_judged_by_its_answer(self):
        self.config(top="job_timeout_minutes = 0.05\n")   # 3 s
        j = self.job()
        started = time.monotonic()
        with mock.patch.object(runner, "EXIT_GRACE_SECONDS", 0.3):
            self.assertEqual(run_job(j), "done")
        self.assertLess(time.monotonic() - started, 2.5)
        job = self.get(j)
        self.assertEqual((job["result"], job["error"], job["usage"]), ("ok", "", Usage(100, 0, 10)))
        self.assertEqual(self.fakes_alive(), [])

    def test_time_limit_applies_during_the_grace(self):
        self.config(top="job_timeout_minutes = 0.005\n")   # 0.3 s, inside the 10 s grace
        self.assertEqual(run_job(self.job()), "timed_out")

    def test_cancel_applies_during_the_grace(self):
        cancel = threading.Event()
        timer = threading.Timer(0.5, cancel.set)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        self.assertEqual(run_job(self.job(), cancel), "cancelled")
        self.assertLess(time.monotonic() - started, 5)


class StopToolTests(RunnerTestCase):
    def test_stop_kills_a_child_that_ignores_sigterm(self):
        os.environ.update(FAKE_STUBBORN_CHILD="30", FAKE_DELAY="5")
        self.collect_fake_children()
        self.config(top="job_timeout_minutes = 0.01\n")   # 0.6 s
        self.assertEqual(run_job(self.job()), "timed_out")
        [child] = self.child_pids()
        self.assertFalse(pid_alive(child))


class ReapedToolTests(RunnerTestCase):
    def test_a_stop_after_the_tool_was_reaped_signals_nothing(self):
        r, w = os.pipe()
        self.addCleanup(os.close, w)
        with os.fdopen(r, "rb") as stdout:
            proc = mock.Mock(stdout=stdout, returncode=0)
            job = runner._Job.__new__(runner._Job)
            job.id = self.job()
            with mock.patch.object(runner._Job, "stop_reason", return_value="cancelled"), \
                    mock.patch.object(runner, "stop_tool") as stop:
                self.assertEqual(job.pump(proc), "cancelled")
            stop.assert_not_called()


class SettledTests(RunnerTestCase):
    """Something other than the runner settles a job whose tool is still running."""

    def run_in_thread(self, job_id):
        result = []
        thread = threading.Thread(target=lambda: result.append(run_job(job_id)), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        return thread, result

    def test_the_end_state_is_not_written_over_a_settled_one(self):
        j = self.job()
        real_take = runner._Job.take

        def take(job, raw, log):
            if job.state.text == "" and not getattr(job, "_settled_once", False):
                job._settled_once = True
                self.settle(j)
            real_take(job, raw, log)
        # The runner never notices on its own here: only the end state is under test.
        with mock.patch.object(runner._Job, "take", take), \
                mock.patch.object(runner, "SETTLED_CHECK_SECONDS", 3600):
            self.assertEqual(run_job(j), "failed")
        job = self.get(j)
        self.assertEqual((job["status"], job["error"]), ("failed", "runner exited unexpectedly"))
        self.assertEqual(job["usage"], Usage(100, 0, 10))   # what it spent is still booked
        self.assertEqual(self.store.messages(self.run_row["id"]), [])

    def test_the_error_path_does_not_write_over_a_settled_one(self):
        j = self.job()

        def boom(job):
            self.settle(j, "cancelled", "cancelled")
            raise RuntimeError("boom")
        with mock.patch.object(runner._Job, "run", boom):
            self.assertEqual(run_job(j), "cancelled")
        job = self.get(j)
        self.assertEqual((job["status"], job["error"]), ("cancelled", "cancelled"))

    def test_the_error_path_settles_the_job_even_if_cleanup_fails(self):
        j = self.job()
        with mock.patch.object(runner._Job, "run", side_effect=RuntimeError("boom")), \
                mock.patch.object(runner, "kill_leftovers", side_effect=UnicodeDecodeError(
                    "utf-8", b"\xff", 0, 1, "invalid start byte")):
            self.assertEqual(run_job(j), "failed")
        self.assertEqual(self.get(j)["error"], "runner error: boom")

    def test_a_running_job_settled_elsewhere_stops_its_tool(self):
        for status, error in (("failed", "runner exited unexpectedly"),
                              ("cancelled", "cancelled")):
            with self.subTest(status=status):
                os.environ["FAKE_DELAY"] = "5"
                j = self.job()
                thread, result = self.run_in_thread(j)
                self.assertTrue(wait_for(lambda: self.fakes_alive(), 5))
                self.settle(j, status, error)
                settled = time.monotonic()
                thread.join(8)
                self.assertFalse(thread.is_alive(), "the runner went on")
                self.assertLess(time.monotonic() - settled, 3)
                self.assertEqual(result, [status])
                job = self.get(j)
                self.assertEqual((job["status"], job["error"]), (status, error))
                self.assertEqual(self.fakes_alive(), [])


class GuardTests(RunnerTestCase):
    def test_job_not_queued_is_left_alone(self):
        for status in ("cancelled", "done"):
            with self.subTest(status=status):
                j = self.job(status=status)
                self.assertEqual(run_job(j), status)
                job = self.get(j)
                self.assertEqual((job["status"], job["pid"], job["started"]),
                                 (status, None, None))
                self.assertFalse(self.fake_log.exists())


class GrandchildTests(RunnerTestCase):
    """A detached grandchild keeps the tool's stdout open long after the tool is gone."""

    def setUp(self):
        super().setUp()
        os.environ["FAKE_GRANDCHILD"] = "30"
        self.collect_fake_children()

    def run_bounded(self, job_id, seconds):
        result = []
        thread = threading.Thread(target=lambda: result.append(run_job(job_id)), daemon=True)
        thread.start()
        thread.join(seconds)
        self.addCleanup(thread.join, 5)
        self.assertFalse(thread.is_alive(), f"run_job still blocked after {seconds} s")
        return result[0]

    def test_tool_exits_with_answer(self):
        j = self.job()
        self.assertEqual(self.run_bounded(j, 4), "done")
        job = self.get(j)
        self.assertEqual((job["result"], job["usage"]), ("ok", Usage(100, 0, 10)))
        [child] = self.child_pids()
        self.assertFalse(pid_alive(child))

    def test_clean_environment_survives(self):
        os.environ["FAKE_CLEAN_ENV"] = "1"
        self.assertEqual(self.run_bounded(self.job(), 4), "done")
        [child] = self.child_pids()
        self.assertTrue(pid_alive(child))

    def test_stopped_over_cap(self):
        os.environ["FAKE_FIXTURE"] = str(FIXTURES / "claude-write.jsonl")
        os.environ["FAKE_DELAY"] = "0.2"
        j = self.job(cap=100)
        self.assertEqual(self.run_bounded(j, 4), "stopped_over_cap")
        self.assertEqual(self.get(j)["status"], "stopped_over_cap")


class ProcessTests(RunnerTestCase):
    def test_pid_alive(self):
        self.assertTrue(pid_alive(os.getpid()))
        self.assertFalse(pid_alive(999999999))
        zombie = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(zombie.wait, timeout=5)
        self.addCleanup(zombie.kill)
        self.assertTrue(wait_for(lambda: not pid_alive(zombie.pid), 5))

    def test_old_launcher_restores_pythonpath_and_resolves_program(self):
        self.set_bin("claude", "claude")
        decoy = self.work / "claude"
        decoy.write_text("#!/bin/sh\nexit 1\n")
        decoy.chmod(0o755)
        keep = str(self.tmp / "keep")
        for saved, expected in [(json.dumps(keep), keep), ("null", None), ('""', None),
                                (keep, keep), ("", None)]:
            with self.subTest(saved=saved):
                j = self.job()
                env = dict(os.environ, PATH=f":.:{FAKES}", PYTHONPATH=str(REPO),
                           TRIO_OWN_PYTHONPATH=saved)
                env.pop("TRIO_PROGRAM", None)
                subprocess.run([sys.executable, "-P", "-m", "triolib.runner", j],
                               cwd=self.work, env=env, check=True, timeout=10)
                self.assertEqual(self.get(j)["status"], "done")
                call = json.loads(self.fake_log.read_text().splitlines()[-1])
                self.assertNotIn("TRIO_PROGRAM", call["env"])
                self.assertNotIn("TRIO_OWN_PYTHONPATH", call["env"])
                self.assertEqual(call["pythonpath"], expected)

    def test_spawn_runner_ignores_legacy_override(self):
        j = self.job()
        with mock.patch.dict(os.environ, PYTHONPATH=str(self.work), TRIO_OWN_PYTHONPATH="old"):
            self.start_runner(j)
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "done", 5))
        self.assertEqual(json.loads(self.fake_log.read_text())["pythonpath"], str(self.work))

    def test_spawn_runner_keeps_higher_of_given_and_inherited_depth(self):
        for inherited, depth, expected in [("3", 0, "3"), ("1", 2, "2"),
                                           (None, 2, "2"), ("junk", 2, "2")]:
            with self.subTest(inherited=inherited), mock.patch.dict(os.environ), \
                    mock.patch.object(subprocess, "Popen") as popen, \
                    mock.patch("triolib.context.wait_for_cmdline"):
                restore_env("TRIO_DEPTH", inherited)
                spawn_runner("j1", depth=depth)
                self.assertEqual(popen.call_args.kwargs["env"]["TRIO_DEPTH"], expected)

    def test_spawn_runner_requires_keyword_depth(self):
        with mock.patch.object(subprocess, "Popen"), mock.patch("triolib.context.wait_for_cmdline"):
            with self.assertRaises(TypeError):
                spawn_runner("j1")
            with self.assertRaises(TypeError):
                spawn_runner("j1", "", 0)

    def test_jobs_passes_depth_to_detached_runner(self):
        self.config(top="max_depth = 2\n")
        jobs = Jobs(store=self.store, depth=1)
        run = jobs.start_run("pair", cwd=self.work)
        job = jobs.start(run["id"], "codex", "task")
        self.addCleanup(self.stop_runner, job["pid"])
        [ended] = jobs.wait([job["id"]], timeout=5)
        self.assertEqual(ended["status"], "done", ended["error"])
        self.assertEqual(json.loads(self.fake_log.read_text())["env"]["TRIO_DEPTH"], "2")

    def test_spawn_runner_drops_job_marker(self):
        for marker in (None, "", "j42"):
            with self.subTest(marker=marker), mock.patch.dict(os.environ, clear=True), \
                    mock.patch.object(subprocess, "Popen") as popen, \
                    mock.patch("triolib.context.wait_for_cmdline"):
                restore_env("TRIO_JOB", marker)
                spawn_runner("j1", depth=0)
                self.assertNotIn("TRIO_JOB", popen.call_args.kwargs["env"])

    def test_nested_job_survives_parent_cleanup(self):
        self.collect_fake_children()
        self.config(top="max_depth = 2\n")
        self.run_row = Jobs(store=self.store).start_run("lead", cwd=self.work)
        release = self.tmp / "release"
        self.replies({"match": "start child", "delegate": "child task"},
                     {"match": "child task", "wait_for": str(release)})
        parent = self.job(prompt="start child")
        pid = self.start_runner(parent)
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 15))
        self.assertEqual(self.get(parent)["status"], "done", self.get(parent)["error"])
        child, tool = self.child_pids()
        self.assertEqual(self.get("j2")["pid"], child)
        self.assertTrue(pid_alive(child))
        self.assertIn(tool, self.fakes_alive())
        release.touch()
        self.assertTrue(wait_for(lambda: not pid_alive(child), 5))
        self.assertEqual(self.get("j2")["status"], "done")

    def test_spawn_runner(self):
        j = self.job()
        pid = self.start_runner(j)
        self.assertIsInstance(pid, int)
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "done", 5))
        self.assertEqual(self.get(j)["pid"], pid)
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))

    def from_a_folder_with_decoys(self, pythonpath):
        """Start a runner from a folder holding look-alike modules; return the tool's PYTHONPATH."""
        plant_decoys(self.tmp)
        saved = os.environ.get("PYTHONPATH")
        self.addCleanup(restore_env, "PYTHONPATH", saved)
        if pythonpath is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = pythonpath
        j = self.job()
        old = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, old)
        self.start_runner(j)
        self.assertTrue(wait_for(lambda: self.get(j)["status"] in ("done", "failed"), 5))
        self.assertEqual((self.get(j)["status"], self.get(j)["error"]), ("done", ""))
        [call] = [json.loads(x) for x in self.fake_log.read_text().splitlines()]
        return call["pythonpath"]

    def test_spawn_runner_from_another_directory(self):
        self.assertIsNone(self.from_a_folder_with_decoys(None))

    def test_tool_keeps_the_persons_own_pythonpath(self):
        keep = str(self.tmp / "keep")
        self.assertEqual(self.from_a_folder_with_decoys(keep), keep)

    def test_runner_ignores_an_empty_pythonpath_entry(self):
        value = os.pathsep + str(self.tmp / "keep")
        self.assertEqual(self.from_a_folder_with_decoys(value), value)

    def test_runner_does_not_import_sitecustomize_from_the_folder(self):
        marker = self.tmp / "sitecustomize-ran"
        (self.tmp / "sitecustomize.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
        value = os.pathsep + str(self.tmp / "keep")
        self.assertEqual(self.from_a_folder_with_decoys(value), value)
        self.assertFalse(marker.exists())

    def test_runner_ignores_a_dot_pythonpath_entry(self):
        self.assertEqual(self.from_a_folder_with_decoys("."), ".")

    def test_runner_ignores_python_user_base(self):
        base = self.tmp / "user"
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site = base / "lib" / version / "site-packages"
        site.mkdir(parents=True)
        marker = self.tmp / "user-site-ran"
        # The fake tool itself is Python and inherits the original environment.
        (site / "usercustomize.py").write_text(
            "from pathlib import Path\n"
            "if b'triolib.runner' in Path('/proc/self/cmdline').read_bytes():\n"
            f"    Path({str(marker)!r}).touch()\n")
        with mock.patch.dict(os.environ, PYTHONUSERBASE=str(base)):
            self.from_a_folder_with_decoys(None)
        self.assertFalse(marker.exists())

    def test_runner_ignores_python_cache_prefix(self):
        cache = self.tmp / "cache"
        with mock.patch.dict(os.environ, PYTHONPYCACHEPREFIX=str(cache)):
            self.from_a_folder_with_decoys(None)
        self.assertFalse(list(cache.rglob("triolib/*.pyc")))

    def test_spawn_runner_passes_absolute_state_folder(self):
        j = self.job()
        real = subprocess.Popen

        def from_work(cmd, **kwargs):
            self.assertEqual(kwargs["env"]["TRIO_HOME"], str(self.home))
            return real(cmd, cwd=self.work, **kwargs)

        with contextlib.chdir(self.tmp), mock.patch.dict(os.environ, TRIO_HOME="home"), \
                mock.patch.object(runner.subprocess, "Popen", side_effect=from_work):
            self.start_runner(j)
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "done", 5))

    def test_runner_is_started_with_safe_path(self):
        started = []
        real = subprocess.Popen

        def popen(cmd, *args, **kw):
            started.append(cmd)
            return real(cmd, *args, **kw)
        j = self.job()
        with mock.patch.object(runner.subprocess, "Popen", side_effect=popen):
            self.start_runner(j)
        self.assertEqual(started[0][:3], [sys.executable, "-I", "-c"])
        self.assertEqual(started[0][-2:], ["triolib.runner", j])
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "done", 5))

    def test_spawn_runner_for_a_job_that_does_not_exist(self):
        start = time.monotonic()
        pid = self.start_runner("j-no-such-job")   # the runner exits on its own at once
        self.assertIsInstance(pid, int)
        self.assertLess(time.monotonic() - start, 10)
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))

    def test_spawn_runner_waits_until_identifiable(self):
        j = self.job()
        calls = []
        with mock.patch("triolib.context.wait_for_cmdline",
                        side_effect=lambda pid, tail, **kw: calls.append((pid, tail)) or True):
            pid = self.start_runner(j)
        self.assertEqual(calls, [(pid, ["triolib.runner", j])])
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "done", 5))
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))

    def test_cancel(self):
        os.environ["FAKE_DELAY"] = "5"
        j = self.job()
        pid = self.start_runner(j)
        self.assertTrue(wait_for(lambda: self.fakes_alive(), 5))
        self.assertEqual(self.get(j)["status"], "running")
        os.kill(pid, signal.SIGTERM)
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "cancelled", 8))
        self.assertEqual(self.get(j)["error"], "cancelled")
        self.assertEqual(self.fakes_alive(), [])
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))

    def test_entry_point_unknown_job(self):
        out = subprocess.run(runner.runner_command("j99", REPO), cwd=REPO,
                             capture_output=True, text=True, timeout=10)
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(len(out.stderr.strip().splitlines()), 1)
        self.assertIn("j99", out.stderr)


class RunnerSignalTests(RunnerTestCase):
    """The runner process is signalled or killed while its tool runs."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self.kill_fakes)   # runs before assert_no_fakes_left

    def kill_fakes(self):
        for pid in self.fakes_alive(b"fake"):
            kill_quietly(pid)

    def started(self, **env):
        os.environ.update(env)
        j = self.job()
        pid = self.start_runner(j)
        self.assertTrue(wait_for(lambda: self.fakes_alive(), 5))
        self.assertEqual(self.get(j)["status"], "running")
        return j, pid

    def test_live_runner_invisible_to_proc_survives_sweep_and_accepts_cancel(self):
        j, pid = self.started(FAKE_DELAY="5")
        jobs = Jobs(self.store)
        alive = self.home / "logs" / f"{j}.alive"
        self.store.update_job(j, started=time.time() - 60)
        with mock.patch("triolib.jobs.is_runner", return_value=False):
            self.assertEqual(jobs.status("r1")["runs"][0]["jobs"][0]["status"], "running")
            first = alive.stat().st_mtime_ns
            self.assertTrue(wait_for(lambda: alive.stat().st_mtime_ns > first, 3))
            self.assertEqual(jobs.wait([j], timeout=0)[0]["status"], "running")
            with mock.patch("triolib.jobs.os.kill") as kill:
                self.assertEqual(jobs.cancel(j)["status"], "running")
                kill.assert_not_called()
            self.assertEqual(jobs.wait([j], timeout=5)[0]["status"], "cancelled")
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))
        self.assertFalse(alive.exists())

    def test_hup_int_and_quit_cancel_the_job_as_term_does(self):
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
            with self.subTest(signal=sig.name):
                j, pid = self.started(FAKE_DELAY="5")
                os.kill(pid, sig)
                self.assertTrue(wait_for(lambda: self.get(j)["status"] != "running", 8))
                self.assertEqual((self.get(j)["status"], self.get(j)["error"]),
                                 ("cancelled", "cancelled"))
                self.assertTrue(wait_for(lambda: not self.fakes_alive(), 3))
                self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))

    def test_a_killed_runner_takes_its_tool_with_it(self):
        # The test process adopts the orphaned tool, so it sees it end, by SIGTERM, and reaps
        # it rather than leave it to init.
        if not self.adopt_orphans():
            self.skipTest("no prctl")
        j, pid = self.started(FAKE_DELAY="30")   # without help it would live 30 s
        [tool] = self.fakes_alive()
        ended = {}
        # Bounded cleanup if the test fails: kill and reap it (before adoption is undone).
        self.addCleanup(lambda: "status" in ended or self.kill_and_reap([tool]))

        def reaped():
            try:
                got, status = os.waitpid(tool, os.WNOHANG)
            except ChildProcessError:   # not (yet) ours: the runner has not been reaped yet
                return False
            if got:
                ended["status"] = status
            return bool(got)
        os.kill(pid, signal.SIGKILL)
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))
        self.assertTrue(wait_for(reaped, 5), self.fakes_alive())
        self.assertTrue(os.WIFSIGNALED(ended["status"]))
        self.assertEqual(os.WTERMSIG(ended["status"]), signal.SIGTERM)   # the death signal

    def preexec_in_child(self, parent, then=""):
        """Run the tool's preexec in a child that, like the runner, catches SIGTERM."""
        script = ("import os, signal, sys, time\n"
                  "from triolib import runner\n"
                  "signal.signal(signal.SIGTERM, lambda *a: None)   # the runner's handler\n"
                  "runner._die_with(int(sys.argv[1]), runner._load_prctl())()\n"
                  + then +
                  "print('went on', flush=True)\n")
        return subprocess.run([sys.executable, "-c", script, str(parent)], cwd=REPO,
                              capture_output=True, text=True, timeout=10)

    def test_a_tool_whose_runner_died_before_prctl_does_not_go_on(self):
        out = self.preexec_in_child(1)   # its parent is not 1: the runner is gone
        self.assertNotIn("went on", out.stdout)
        self.assertNotEqual(out.returncode, 0)

    def test_a_tool_whose_runner_is_alive_goes_on(self):
        out = self.preexec_in_child(os.getpid())
        self.assertEqual((out.stdout, out.returncode), ("went on\n", 0), out.stderr)

    def test_the_death_signal_before_exec_is_not_caught(self):
        # The runner dies after prctl, before the tool's exec: SIGTERM must still end it.
        out = self.preexec_in_child(os.getpid(), "os.kill(os.getpid(), signal.SIGTERM)\n"
                                                 "time.sleep(2)\n")
        self.assertEqual((out.stdout, out.returncode), ("", -signal.SIGTERM), out.stderr)

    def in_process_main(self, j):
        handlers = {s: signal.getsignal(s) for s in
                    (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT)}
        try:
            return runner.main([j])
        finally:
            for s, h in handlers.items():
                signal.signal(s, h)

    def test_the_job_runs_without_ctypes(self):
        j = self.job()
        with mock.patch.object(runner, "ctypes", None):
            self.assertEqual(self.in_process_main(j), 0)
        self.assertEqual(self.get(j)["status"], "done")

    def test_the_job_runs_without_prctl(self):
        j = self.job()
        with mock.patch.object(runner, "_load_prctl", return_value=None):
            self.assertEqual(self.in_process_main(j), 0)
        self.assertEqual(self.get(j)["status"], "done")


class MarkedProcessTests(RunnerTestCase):
    """Check both the tool's own group and a separate session."""

    def setUp(self):
        super().setUp()
        self.collect_fake_children()
        os.environ.update(FAKE_GRANDCHILD="30", FAKE_STUBBORN_CHILD="30")

    def assert_children_gone(self):
        children = self.child_pids()
        self.assertEqual(len(children), 2)
        self.assertFalse(any(pid_alive(pid) for pid in children))

    def ended(self, j, want, act=None, settled=False):
        pid = self.start_runner(j)
        if act:
            self.assertTrue(wait_for(lambda: self.fakes_alive(b"fake-grandchild"), 5))
            act(pid)
        self.assertTrue(wait_for(lambda: self.get(j)["status"] not in ("queued", "running"), 15))
        self.assertEqual(self.get(j)["status"], want, self.get(j)["error"])
        if not settled:
            self.assert_children_gone()   # already gone when the runner writes the end state
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))
        self.assert_children_gone()

    def killed_runner(self):
        os.environ["FAKE_DELAY"] = "30"
        j = self.job()
        pid = self.start_runner(j)
        self.assertTrue(wait_for(lambda: len(self.child_pids()) == 2, 5))
        [tool] = self.fakes_alive()
        self.addCleanup(lambda: self.assertEqual(self.kill_and_reap([tool]), []))
        os.kill(pid, signal.SIGKILL)
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))
        return j

    @mock.patch("triolib.jobs.ALIVE_SECONDS", 0)
    def test_cancel_after_runner_killed(self):
        j = self.killed_runner()
        self.assertEqual(Jobs(self.store).cancel(j)["status"], "cancelled")
        self.assert_children_gone()

    def test_sweep_after_runner_killed(self):
        j = self.killed_runner()
        jobs = Jobs(self.store)
        self.assertEqual(jobs.wait([j], timeout=0)[0]["status"], "running")
        with mock.patch("triolib.jobs.ALIVE_SECONDS", 0.5):
            self.assertEqual(jobs.wait([j], timeout=3)[0]["status"], "failed")
        self.assertFalse((self.home / "logs" / f"{j}.alive").exists())
        self.assert_children_gone()

    def test_done(self):
        self.ended(self.job(), "done")

    def test_failed(self):
        os.environ["FAKE_EXIT"] = "3"
        self.ended(self.job(), "failed")

    def test_cancelled(self):
        os.environ["FAKE_DELAY"] = "5"
        self.ended(self.job(), "cancelled", lambda pid: os.kill(pid, signal.SIGTERM))

    def test_settled_elsewhere(self):
        os.environ["FAKE_DELAY"] = "5"
        j = self.job()
        self.ended(j, "failed", lambda pid: self.settle(j), settled=True)

    def test_stopped_over_cap(self):
        os.environ.update(FAKE_FIXTURE=str(FIXTURES / "claude-write.jsonl"), FAKE_DELAY="0.2")
        self.ended(self.job(cap=100), "stopped_over_cap")

    def test_timed_out(self):
        self.config(top="job_timeout_minutes = 0.02\n")   # 1.2 s
        os.environ["FAKE_DELAY"] = "5"
        self.ended(self.job(), "timed_out")


class StoppedBeforeUsageTests(RunnerTestCase):
    """Codex reports usage only in its last event: a job stopped before it is booked at its cap."""

    PROMPT = "p" * 4000   # a prompt estimate of 1000

    def setUp(self):
        super().setUp()
        os.environ["FAKE_DELAY"] = "5"   # nothing for 5 s, then the events

    def cancelled(self, j, after=0.5):
        cancel = threading.Event()
        timer = threading.Timer(after, cancel.set)
        timer.start()
        self.addCleanup(timer.cancel)
        return run_job(j, cancel)

    def test_adapters_that_report_only_at_the_end(self):
        from triolib.adapters import get_adapter
        self.assertEqual([get_adapter(t).reports_at_end for t in ("claude", "codex", "antigravity")],
                         [False, True, False])

    def test_cancelled_codex_job_is_booked_at_its_cap(self):
        self.config(extra="[weights]\ncodex = 1.5\n")
        j = self.job(tool="codex", cap=30001, prompt=self.PROMPT)
        self.assertEqual(self.cancelled(j), "cancelled")
        self.assertEqual(self.get(j)["usage"], Usage(20001, 0, 0, True))   # ceil(30001 / 1.5)
        jobs = Jobs(store=self.store, config=load_config(), spawn=spawn_missing_runner)
        self.assertGreaterEqual(jobs.counted(self.get(j)), 30001)
        self.assertTrue(jobs.status("r1")["runs"][0]["by_tool"]["codex"]["estimated"])

    def test_the_prompt_estimate_when_it_is_larger(self):
        for cap in (0, 400):   # no ceiling: cap 0
            j = self.job(tool="codex", cap=cap, prompt=self.PROMPT)
            self.assertEqual(self.cancelled(j), "cancelled")
            self.assertEqual(self.get(j)["usage"], Usage(1000, 0, 0, True), cap)

    def test_timed_out_codex_job_is_booked_at_its_cap(self):
        self.config(top="job_timeout_minutes = 0.01\n")
        j = self.job(tool="codex", cap=50000, prompt=self.PROMPT)
        self.assertEqual(run_job(j), "timed_out")
        self.assertEqual(self.get(j)["usage"], Usage(50000, 0, 0, True))

    def test_codex_job_settled_elsewhere_is_booked_at_its_cap(self):
        j = self.job(tool="codex", cap=50000, prompt=self.PROMPT)
        timer = threading.Timer(0.5, lambda: self.settle(j))
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual(run_job(j), "failed")
        job = self.get(j)
        self.assertEqual((job["error"], job["usage"]),
                         ("runner exited unexpectedly", Usage(50000, 0, 0, True)))

    def codex_events(self, *events):
        fixture = self.tmp / "fixture.jsonl"
        fixture.write_text("".join(json.dumps(e) + "\n" for e in (
            {"type": "thread.started", "thread_id": "t1"}, *events)))
        os.environ.update(FAKE_FIXTURE=str(fixture), FAKE_DELAY="0", FAKE_LINGER="5")

    def test_a_partial_answer_is_not_booked_on_top_of_the_cap(self):
        self.codex_events({"type": "item.completed",
                           "item": {"type": "agent_message", "text": "a" * 2000}})
        # max(ceil(cap / weight), len(prompt) // 4) fresh tokens, nothing for the partial answer
        for cap, fresh in ((10000, 10000), (1200, 1200), (0, 1000)):
            j = self.job(tool="codex", cap=cap, prompt=self.PROMPT)
            self.assertEqual(self.cancelled(j, 1), "cancelled")
            job = self.get(j)
            self.assertEqual((job["result"], job["usage"]),
                             ("a" * 2000, Usage(fresh, 0, 0, True)), cap)

    def test_the_estimate_is_kept_when_the_notes_cannot_be_posted(self):
        self.codex_events({"type": "item.completed", "item": {
            "type": "agent_message", "text": "partial\nNOTES FOR TEAMMATES:\nhalf done"}})
        j = self.job(tool="codex", cap=10000)
        with mock.patch.object(Store, "post", side_effect=sqlite3.OperationalError("full")):
            self.assertEqual(self.cancelled(j, 1), "failed")   # its end is never written
        self.assertEqual(self.get(j)["usage"], Usage(10000, 0, 0, True))

    def test_a_reported_zero_is_not_taken_for_no_report(self):
        self.codex_events({"type": "item.completed",
                           "item": {"type": "agent_message", "text": "b" * 400}},
                          {"type": "turn.completed", "usage": {
                              "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}})
        j = self.job(tool="codex", cap=10000, prompt=self.PROMPT)
        self.assertEqual(self.cancelled(j, 1), "cancelled")   # while it lingers after the end
        # The ordinary estimate for a tool that reports nothing, not the cap.
        self.assertEqual(self.get(j)["usage"], Usage(1000, 0, 100, True))

    def test_a_codex_job_whose_tool_never_started_costs_nothing(self):
        self.set_bin("codex", "/nonexistent/codex")
        j = self.job(tool="codex", cap=50000, prompt=self.PROMPT)
        self.assertEqual(run_job(j), "failed")
        self.assertEqual(self.get(j)["usage"], Usage())

    def test_a_codex_job_that_reported_keeps_its_figures(self):
        os.environ["FAKE_DELAY"] = "0"
        j = self.job(tool="codex", cap=50000, prompt=self.PROMPT)
        self.assertEqual(run_job(j), "done")
        self.assertEqual(self.get(j)["usage"], Usage(100, 0, 10))

    def test_other_tools_keep_the_prompt_estimate(self):
        j = self.job(tool="claude", cap=50000, prompt=self.PROMPT)
        self.assertEqual(self.cancelled(j, 0.3), "cancelled")
        self.assertEqual(self.get(j)["usage"], Usage(1000, 0, 0, True))
