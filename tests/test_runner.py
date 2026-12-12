import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

from fake_env import isolate_fake_env
from helpers import FAKES, FIXTURES, TrioTestCase, plant_decoys
from triolib import paths, runner
from triolib.runner import answer_without_notes, notes_from, pid_alive, run_job, spawn_runner
from triolib.store import Store
from triolib.usage import Usage

REPO = Path(__file__).resolve().parent.parent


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

    def test_tool_environment_and_cwd(self):
        j = self.job()
        self.assertEqual(j, "j1")
        run_job(j)
        [call] = [json.loads(x) for x in self.fake_log.read_text().splitlines()]
        self.assertEqual(call["cwd"], str(self.work))
        self.assertEqual(call["env"]["TRIO_RUN"], "r1")
        self.assertEqual(call["env"]["TRIO_JOB"], "j1")
        self.assertEqual(call["env"]["TRIO_DEPTH"], "1")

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
        parent = self.job(tool="codex", status="done", session_id="01a265b3",
                          session_total=Usage(2162, 24576, 67))
        schema = {"type": "object", "properties": {"filename": {"type": "string"}}}
        child = self.job(tool="codex", parent=parent, session_id="01a265b3", schema=schema)
        os.environ["FAKE_FIXTURE"] = str(FIXTURES / "codex-resume-schema.jsonl")
        self.assertEqual(run_job(child), "done")
        job = self.get(child)
        self.assertEqual(job["usage"], Usage(14440, 0, 16))
        self.assertEqual(job["structured"], {"filename": "probe.txt"})
        self.assertEqual(job["session_total"], Usage(16602, 24576, 83))
        self.assertEqual(json.loads(paths.schema_path(child).read_text()), schema)
        [call] = [json.loads(x) for x in self.fake_log.read_text().splitlines()]
        self.assertEqual(call["argv"][:3], ["exec", "resume", "01a265b3"])
        self.assertIn(str(paths.schema_path(child)), call["argv"])

    def test_codex_turn_without_usage_carries_the_session_total_forward(self):
        before = Usage(2162, 24576, 67)
        parent = self.job(tool="codex", status="done", session_id="01a265b3",
                          session_total=before)
        broken = self.job(tool="codex", parent=parent, session_id="01a265b3")
        (self.tmp / "empty").write_text("")
        os.environ.update(FAKE_FIXTURE=str(self.tmp / "empty"), FAKE_EXIT="1")
        self.assertEqual(run_job(broken), "failed")   # no turn.completed: nothing reported
        self.assertEqual(self.get(broken)["session_total"], before)
        child = self.job(tool="codex", parent=broken, session_id="01a265b3")
        os.environ.update(FAKE_FIXTURE=str(FIXTURES / "codex-resume-schema.jsonl"), FAKE_EXIT="0")
        self.assertEqual(run_job(child), "done")
        self.assertEqual(self.get(child)["usage"], Usage(14440, 0, 16))

    def test_codex_follow_up_that_never_started_keeps_the_session_total(self):
        before = Usage(2162, 24576, 67)
        parent = self.job(tool="codex", status="done", session_id="01a265b3",
                          session_total=before)
        self.set_bin("codex", "/nonexistent/codex")
        unstarted = self.job(tool="codex", parent=parent, session_id="01a265b3")
        self.assertEqual(run_job(unstarted), "failed")
        self.assertEqual(self.get(unstarted)["session_total"], before)
        self.config_file.write_text(
            self.config_file.read_text().replace("/nonexistent/codex", self.fake_bin("codex")))
        child = self.job(tool="codex", parent=unstarted, session_id="01a265b3")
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

    def test_missing_binary(self):
        self.set_bin("codex", "/nonexistent/codex")
        j = self.job(tool="codex")
        self.assertEqual(run_job(j), "failed")
        job = self.get(j)
        self.assertEqual(job["error"], "cannot run '/nonexistent/codex': not found")
        self.assertIsNotNone(job["finished"])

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


class ExitGraceTests(RunnerTestCase):
    """A tool that has given its final answer but does not exit."""

    def setUp(self):
        super().setUp()
        os.environ["FAKE_LINGER"] = "30"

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
    def kill_stubborn(self):
        for pid in self.fakes_alive(b"fake-stubborn"):
            kill_quietly(pid)

    def test_stop_kills_a_child_that_ignores_sigterm(self):
        os.environ.update(FAKE_STUBBORN_CHILD="30", FAKE_DELAY="5")
        self.addCleanup(self.kill_stubborn)
        self.config(top="job_timeout_minutes = 0.01\n")   # 0.6 s
        self.assertEqual(run_job(self.job()), "timed_out")
        self.assertEqual(self.fakes_alive(b"fake-stubborn"), [])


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
        self.addCleanup(self.kill_grandchildren)

    def kill_grandchildren(self):
        for pid in self.fakes_alive(b"fake-grandchild"):
            kill_quietly(pid)
        self.assertTrue(wait_for(lambda: not self.fakes_alive(b"fake-grandchild"), 3))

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
        self.assertTrue(self.fakes_alive(b"fake-grandchild"))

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
        self.assertTrue(wait_for(lambda: not pid_alive(zombie.pid), 5))
        zombie.wait()

    def test_spawn_runner(self):
        j = self.job()
        pid = spawn_runner(j)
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
        spawn_runner(j)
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

    def test_runners_own_pythonpath_is_only_trios_folder(self):
        seen = []
        real = subprocess.Popen

        def popen(cmd, *args, **kw):
            seen.append(kw["env"])
            return real(cmd, *args, **kw)
        os.environ["PYTHONPATH"] = os.pathsep + "/somewhere"
        self.addCleanup(restore_env, "PYTHONPATH", None)
        j = self.job()
        with mock.patch.object(runner.subprocess, "Popen", side_effect=popen):
            spawn_runner(j)
        self.assertEqual(seen[0]["PYTHONPATH"], str(REPO))
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "done", 5))

    def test_runner_is_started_with_safe_path(self):
        started = []
        real = subprocess.Popen

        def popen(cmd, *args, **kw):
            started.append(cmd)
            return real(cmd, *args, **kw)
        j = self.job()
        with mock.patch.object(runner.subprocess, "Popen", side_effect=popen):
            spawn_runner(j)
        self.assertEqual(started[0], [sys.executable, "-P", "-m", "triolib.runner", j])
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "done", 5))

    def test_spawn_runner_for_a_job_that_does_not_exist(self):
        start = time.monotonic()
        pid = spawn_runner("j-no-such-job")   # the runner exits on its own at once
        self.assertIsInstance(pid, int)
        self.assertLess(time.monotonic() - start, 10)
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))

    def test_spawn_runner_waits_until_identifiable(self):
        j = self.job()
        calls = []
        with mock.patch("triolib.context.wait_for_cmdline",
                        side_effect=lambda pid, tail, **kw: calls.append((pid, tail)) or True):
            pid = spawn_runner(j)
        self.assertEqual(calls, [(pid, ["triolib.runner", j])])
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "done", 5))
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))

    def test_cancel(self):
        os.environ["FAKE_DELAY"] = "5"
        j = self.job()
        pid = spawn_runner(j)
        self.addCleanup(kill_quietly, pid)
        self.assertTrue(wait_for(lambda: self.fakes_alive(), 5))
        self.assertEqual(self.get(j)["status"], "running")
        os.kill(pid, signal.SIGTERM)
        self.assertTrue(wait_for(lambda: self.get(j)["status"] == "cancelled", 8))
        self.assertEqual(self.get(j)["error"], "cancelled")
        self.assertEqual(self.fakes_alive(), [])
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))

    def test_entry_point_unknown_job(self):
        out = subprocess.run([sys.executable, "-m", "triolib.runner", "j99"], cwd=REPO,
                             capture_output=True, text=True, timeout=10)
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(len(out.stderr.strip().splitlines()), 1)
        self.assertIn("j99", out.stderr)
