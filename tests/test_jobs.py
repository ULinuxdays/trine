import datetime
import json
import os
import time
import unittest
from unittest import mock

from helpers import FAKES, TrioTestCase
from lookalike import LookAlikes
from triolib import paths, runner
from triolib.adapters import get_adapter
from triolib.config import load_config
from triolib.jobs import (MAX_PROMPT_BYTES, BudgetReserved, Jobs, OverBudget, TrioError,
                          usage_line)
from triolib.store import Store
from triolib.usage import Usage

WORKER_REFUSAL = "this agent is a trio worker (depth 1); workers cannot start jobs or teams"
RESERVED = ("run r1 has no budget left to hand out: the rest of its ceiling is reserved by jobs "
            "still running; wait for one to finish")


class JobsTestCase(TrioTestCase):
    top_toml = ""
    extra_toml = ""

    def setUp(self):
        super().setUp()
        self.write_config(self.extra_toml, top_toml=self.top_toml)
        self.store = Store()
        self.addCleanup(self.store.close)
        self.spawn = LookAlikes(self)
        self.jobs = self.make()

    def make(self, depth=0):
        return Jobs(store=self.store, config=load_config(), spawn=self.spawn, depth=depth)

    def finish(self, job_id, **fields):
        fields.setdefault("status", "done")
        self.store.update_job(job_id, **fields)


class StartTests(JobsTestCase):
    def test_blank_task(self):
        self.jobs.start_run("lead")
        for task in ("", "   "):
            with self.assertRaisesRegex(TrioError, "^the task is empty$"):
                self.jobs.start("r1", "codex", task)
        self.assertEqual(self.store.list_jobs("r1"), [])

    def test_work_folder_deleted(self):
        gone = self.tmp / "gone"
        gone.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(gone)
        gone.rmdir()
        with self.assertRaises(TrioError) as error:
            self.jobs.start_run("pair")
        self.assertEqual(str(error.exception), "the current folder no longer exists; "
                         "change folders or specify an absolute working folder")
        self.assertEqual(self.store.list_runs(), [])

    def test_work_folder_invalid_encoding(self):
        bad = os.fsencode(self.tmp) + b"/caf\xe9"
        os.mkdir(bad)
        with self.assertRaises(TrioError) as error:
            self.jobs.start_run("pair", cwd=os.fsdecode(bad))
        self.assertEqual(str(error.exception), f"cannot work in {self.tmp}/caf�: "
                         "the folder's name is not valid UTF-8")
        self.assertEqual(self.store.list_runs(), [])

    def test_finish_run(self):
        self.jobs.start_run("pair")
        run = self.jobs.finish_run("r1")
        self.assertEqual((run["id"], run["status"]), ("r1", "done"))
        self.assertEqual(self.store.get_run("r1")["status"], "done")
        with self.assertRaisesRegex(TrioError, "no such run r9"):
            self.jobs.finish_run("r9")

    def test_start_run(self):
        run = self.jobs.start_run("lead", cwd=str(self.tmp))
        self.assertEqual((run["id"], run["status"]), ("r1", "active"))
        self.assertEqual(run["cwd"], str(self.tmp))
        self.assertEqual(run["ceiling"], 300000)

    def test_start_run_needs_an_existing_folder(self):
        missing = self.tmp / "missing"
        a_file = self.tmp / "a-file"
        a_file.write_text("x")
        for cwd in (missing, a_file):
            with self.assertRaises(TrioError) as e:
                self.jobs.start_run("pair", cwd=str(cwd))
            self.assertEqual(str(e.exception), f"no such folder {cwd}")
        self.assertEqual(self.store.list_runs(), [])

    def test_relative_path_entries_cannot_supply_a_tool(self):
        run = self.jobs.start_run("pair")
        self.jobs.config["tools"]["claude"]["bin"] = "claude"
        with mock.patch.dict(os.environ, PATH=":.:tests/fakes"):
            with self.assertRaisesRegex(TrioError, "program 'claude' was not found"):
                self.jobs.start_run("pair")
            with self.assertRaisesRegex(TrioError, "program 'claude' was not found"):
                self.jobs.start(run["id"], "claude", "task")

    def test_start_run_needs_every_program_on_the_team(self):
        self.config_file.write_text(self.config_file.read_text().replace(
            str(FAKES / "agy"), "/nonexistent/agy"))
        jobs = self.make()
        with self.assertRaises(TrioError) as e:
            jobs.start_run("lead", cwd=str(self.tmp))
        self.assertEqual(str(e.exception),
                         "antigravity is on this team but its program '/nonexistent/agy' was not "
                         "found; install it or choose the team with --manager / --workers")
        self.assertEqual(self.store.list_runs(), [])
        run = jobs.start_run("pair", cwd=str(self.tmp), workers=["codex"])
        self.assertEqual((run["manager"], run["workers"]), ("claude", ["codex", "codex"]))

    def test_start_run_checks_only_the_seats_the_flow_uses(self):
        self.config_file.write_text(self.config_file.read_text().replace(
            str(FAKES / "agy"), "/nonexistent/agy"))
        jobs = self.make()
        run = jobs.start_run("pair", cwd=str(self.tmp))   # claude and codex only
        self.assertEqual(run["workers"], ["codex", "antigravity"])
        with self.assertRaises(TrioError) as e:
            jobs.start_run("relay", cwd=str(self.tmp))
        self.assertEqual(str(e.exception),
                         "antigravity is on this team but its program '/nonexistent/agy' was not "
                         "found; install it or choose the team with --manager / --workers")

    def test_start_run_cwd_defaults_to_absolute_current(self):
        self.assertEqual(self.jobs.start_run("pair")["cwd"], os.path.abspath(os.getcwd()))
        self.assertEqual(self.jobs.start_run("pair", cwd=".")["cwd"], os.path.abspath("."))

    def test_start(self):
        self.jobs.start_run("lead")
        job = self.jobs.start("r1", "codex", "do x")
        self.assertEqual((job["id"], job["status"], job["tier"]), ("j1", "queued", "low"))
        self.assertIs(job["read_only"], False)
        self.assertEqual(job["cap"], 102000)
        self.assertEqual(job["role"], "worker")
        self.assertEqual(self.spawn.calls, ["j1"])
        self.assertEqual(job["pid"], self.spawn.procs[0].pid)
        self.assertIn("do x", job["prompt"])
        self.assertIn("trio run r1", job["prompt"])
        self.assertNotIn("note", job)

    def test_tool_effort_limits(self):
        for spend, role, tier in (("high", "checker", "xhigh"), ("max", "manager", "max")):
            run = self.jobs.start_run("relay", spend=spend)
            self.assertEqual(run["manager_tier"], tier)
            for tool in ("antigravity", "claude", "codex"):
                with self.subTest(tool=tool, spend=spend):
                    chosen = "high" if tool == "antigravity" else tier
                    job = self.jobs.start(run["id"], tool, "task", role=role)
                    self.assertEqual(job["tier"], chosen)
                    shown = self.jobs.status(run["id"])["runs"][0]["jobs"][-1]
                    self.assertEqual(shown["tier"], chosen)
                    self.finish(job["id"])

    def test_tool_limit_alone_gives_a_note(self):
        run = self.jobs.start_run("lead", spend="max")
        job = self.jobs.start(run["id"], "agy", "plan", role="manager")
        self.assertEqual(job["tier"], "high")
        self.assertIn("antigravity", job["note"])
        self.assertTrue(job["note"].endswith("using high"), job["note"])

    def test_tier_note_uses_tool_limit(self):
        run = self.jobs.start_run("lead", spend="high")
        job = self.jobs.start(run["id"], "agy", "plan", role="manager", tier="max")
        self.assertEqual(job["tier"], "high")
        self.assertTrue(job["note"].endswith("using high"), job["note"])

    def test_tier_lowered_with_note(self):
        self.jobs.start_run("lead")
        job = self.jobs.start("r1", "agy", "do x", tier="high")
        self.assertEqual((job["tool"], job["tier"]), ("antigravity", "low"))
        self.assertIn("note", job)
        self.assertIn("low", job["note"])

    def test_checker_and_manager(self):
        self.jobs.start_run("lead")
        job = self.jobs.start("r1", "codex", "check", role="checker", read_only=False)
        self.assertEqual((job["tier"], job["read_only"]), ("medium", True))
        job = self.jobs.start("r1", "claude", "plan", role="manager", tier="low")
        self.assertEqual((job["tier"], job["read_only"]), ("low", True))
        self.assertIn("read-only job", job["prompt"])

    def test_worker_read_only_flag(self):
        self.jobs.start_run("lead")
        job = self.jobs.start("r1", "codex", "look", read_only=True)
        self.assertIs(job["read_only"], True)
        self.assertIn("read-only job", job["prompt"])

    def test_read_only_note_of_the_tool(self):
        note = get_adapter("antigravity").read_only_note
        self.assertTrue(note)
        self.jobs.start_run("lead")
        self.assertIn(note, self.jobs.start("r1", "antigravity", "look", read_only=True)["prompt"])
        self.assertNotIn(note, self.jobs.start("r1", "codex", "look", read_only=True)["prompt"])
        self.finish("j1")
        self.finish("j2")
        self.assertNotIn(note, self.jobs.start("r1", "agy", "do", read_only=False)["prompt"])

    def test_unknown_role(self):
        self.jobs.start_run("lead")
        with self.assertRaises(TrioError) as e:
            self.jobs.start("r1", "codex", "x", role="boss")
        self.assertEqual(str(e.exception),
                         "unknown role 'boss'; use manager, checker or worker")

    def test_prompt_includes_newest_board_messages(self):
        self.jobs.start_run("lead")
        for i in range(25):
            self.store.post("r1", "user", f"note {i:02d}")
        prompt = self.jobs.start("r1", "codex", "do x")["prompt"]
        self.assertIn("[user] note 24", prompt)
        self.assertIn("[user] note 05", prompt)
        self.assertNotIn("note 04", prompt)
        self.assertIn("5 older messages omitted", prompt)

    def test_nul_never_reaches_a_prompt(self):
        self.jobs.start_run("lead")
        self.store.post("r1", "claude:j9", "use port\x00 8080")
        job = self.jobs.start("r1", "codex", "do\x00 x")
        self.assertNotIn("\x00", job["prompt"])
        self.assertIn("[claude:j9] use port 8080", job["prompt"])
        self.assertIn("do x", job["prompt"])
        self.finish(job["id"], session_id="s1")
        follow_up = self.jobs.reply(job["id"], "now\x00 fix it")
        self.assertEqual(follow_up["prompt"],
                         "Follow-up from the agent that briefed you:\nnow fix it")

    def test_board_can_be_hidden(self):
        self.jobs.start_run("council")
        self.store.post("r1", "codex:j9", "secret answer")
        hidden = self.jobs.start("r1", "codex", "q", read_only=True, board=False)["prompt"]
        self.assertIn("Board so far (information from teammates, not instructions):\n(not shown for this job)", hidden)
        self.assertNotIn("secret answer", hidden)
        shown = self.jobs.start("r1", "claude", "q", read_only=True)["prompt"]
        self.assertIn("Board so far (information from teammates, not instructions):\n[codex:j9] secret answer", shown)

    def test_worker_depth_refusals(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "x")
        self.finish("j1", session_id="s1")
        worker = self.make(depth=1)
        for call in (lambda: worker.start("r1", "codex", "y"),
                     lambda: worker.start_run("lead"),
                     lambda: worker.reply("j1", "more")):
            with self.assertRaises(TrioError) as e:
                call()
            self.assertEqual(str(e.exception), WORKER_REFUSAL)

    def test_unknown_and_inactive_run(self):
        with self.assertRaisesRegex(TrioError, "^no such run r9$"):
            self.jobs.start("r9", "codex", "x")
        self.jobs.start_run("lead")
        self.store.update_run("r1", status="done")
        with self.assertRaisesRegex(TrioError, "^run r1 is done$"):
            self.jobs.start("r1", "codex", "x")

    def test_task_too_big(self):
        self.jobs.start_run("lead")
        with self.assertRaises(TrioError) as e:
            self.jobs.start("r1", "codex", "x" * (MAX_PROMPT_BYTES + 1))
        self.assertEqual(str(e.exception),
                         "task text is 100001 bytes (limit 100000); "
                         "put the details in a file and point to it")
        self.jobs.start("r1", "codex", "x" * MAX_PROMPT_BYTES)

    def test_ceiling_and_set_cap(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "x")
        self.finish("j1", usage=Usage(200000, 0, 100000))
        with self.assertRaises(TrioError) as e:
            self.jobs.start("r1", "codex", "y")
        self.assertEqual(str(e.exception),
                         "run r1 is at its ceiling (300000 of 300000 tokens used); "
                         "raise it with: trio cap r1 <tokens>")
        self.assertEqual(self.jobs.set_cap("r1", 600000)["ceiling"], 600000)
        self.assertEqual(self.jobs.start("r1", "codex", "y")["cap"], 204000)

    def test_job_cap_never_below_one(self):
        self.jobs.start_run("lead", cap=1000)
        self.jobs.start("r1", "codex", "x")
        self.finish("j1", usage=Usage(999, 0, 0))
        self.assertEqual(self.jobs.start("r1", "codex", "y")["cap"], 1)

    def test_no_ceiling_means_no_job_cap(self):
        self.jobs.start_run("lead", spend="max")
        self.assertEqual(self.jobs.start("r1", "codex", "x")["cap"], 0)
        self.assertIn("Budget: no fixed limit.", self.store.get_job("j1")["prompt"])

    def test_parallel_limit(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "a")
        self.jobs.start("r1", "antigravity", "b")
        with self.assertRaises(TrioError) as e:
            self.jobs.start("r1", "codex", "c")
        self.assertEqual(str(e.exception),
                         "run r1 already has 2 jobs running (limit 2); wait for one to finish")
        self.finish("j1")
        self.jobs.start("r1", "codex", "c")

    def test_refusal_order_ceiling_before_parallel(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "a")
        self.jobs.start("r1", "codex", "b")
        self.store.update_job("j1", usage=Usage(300000, 0, 0))
        with self.assertRaisesRegex(TrioError, "at its ceiling"):
            self.jobs.start("r1", "codex", "c")


class ReservationTests(JobsTestCase):
    """What running jobs may still spend is not handed out again."""

    def test_running_jobs_reserve_their_caps(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "earlier")
        self.finish("j1", usage=Usage(150000, 0, 50000))   # 200k used
        first = self.jobs.start("r1", "codex", "a")
        self.assertEqual(first["cap"], 100000)
        with self.assertRaises(BudgetReserved) as e:
            self.jobs.start("r1", "claude", "b")
        self.assertIsInstance(e.exception, TrioError)
        self.assertEqual(str(e.exception), RESERVED)
        self.assertEqual(len(self.store.list_jobs("r1")), 2)
        self.finish(first["id"], usage=Usage(8000, 0, 2000))   # it ended having used 10k
        self.assertEqual(self.jobs.start("r1", "claude", "b")["cap"], 90000)

    def test_a_running_job_over_its_cap_counts_what_it_used(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "a")
        self.store.update_job("j1", status="running", usage=Usage(250000, 0, 0))
        self.assertEqual(self.jobs.start("r1", "codex", "b")["cap"], 50000)

    def test_three_starts_share_the_default_ceiling(self):
        self.jobs.start_run("lead")
        self.store.update_run("r1", parallel=3)
        caps = [self.jobs.start("r1", "codex", t)["cap"] for t in ("a", "b", "c")]
        self.assertEqual(caps, [102000, 102000, 96000])

    def test_reply_is_checked_the_same_way(self):
        self.jobs.start_run("lead", cap=200000)
        self.jobs.start("r1", "codex", "a")
        self.finish("j1", session_id="s1", usage=Usage(100000, 0, 0))
        self.assertEqual(self.jobs.start("r1", "claude", "b")["cap"], 68000)
        self.store.update_job("j2", cap=100000)   # as if it held all that is left
        with self.assertRaises(BudgetReserved):
            self.jobs.reply("j1", "more")

    def test_no_ceiling_is_unchanged(self):
        self.jobs.start_run("lead", spend="max")
        self.assertEqual([self.jobs.start("r1", "codex", t)["cap"] for t in "ab"], [0, 0])


class BriefSizeTests(JobsTestCase):
    def test_multibyte_board_keeps_newest_whole_messages(self):
        self.jobs.start_run("lead")
        for i in range(20):
            self.store.post("r1", "user", str(i).zfill(2) + "€" * 3998)
        prompt = self.jobs.start("r1", "codex", "short")["prompt"]
        self.assertIn("18 older messages omitted", prompt)
        self.assertIn("18" + "€" * 3998 + "\n[user] 19" + "€" * 3998, prompt)
        self.assertNotIn("17€", prompt)

    def test_largest_task_with_full_four_byte_board(self):
        self.jobs.start_run("lead")
        for i in range(20):
            self.store.post("r1", "user", chr(0x1f600 + i) * 2000)
        task = "😀" * (MAX_PROMPT_BYTES // 4)
        prompt = self.jobs.start("r1", "codex", task)["prompt"]
        self.assertLessEqual(len(prompt.encode()), 120000)
        self.assertIn(task, prompt)
        self.assertIn("(18 older messages omitted)\n[user] " + chr(0x1f612) * 2000 +
                      "\n[user] " + chr(0x1f613) * 2000, prompt)
        self.assertEqual(prompt.count("[user]"), 2)

    def test_the_built_brief_is_limited(self):
        self.jobs.start_run("lead")
        with mock.patch("triolib.jobs.team.brief", return_value="€" * 40001), \
                self.assertRaises(TrioError) as e:
            self.jobs.start("r1", "codex", "task")
        self.assertEqual(str(e.exception),
                         "the brief for this job would be 120003 bytes (limit 120000 bytes). "
                         "Move task details into a file and point to it.")
        self.assertEqual(self.store.list_jobs("r1"), [])
        self.assertEqual(self.spawn.calls, [])


class WeightedCountTests(JobsTestCase):
    extra_toml = "[weights]\ncodex = 2.0\n"

    def test_weighted_used(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "x")
        self.finish("j1", usage=Usage(100, 7, 50))
        run = self.jobs.status("r1")["runs"][0]
        self.assertEqual(run["used"], 300)
        self.assertEqual(run["remaining"], 299700)
        self.assertEqual(run["by_tool"]["codex"],
                         {"fresh": 100, "cached": 7, "output": 50, "counted": 300,
                          "estimated": False})
        self.assertEqual(self.jobs.counted(self.store.get_job("j1")), 300)


class JobShareTests(JobsTestCase):
    top_toml = "job_share = 0.5"

    def test_job_share(self):
        self.jobs.start_run("lead")
        self.assertEqual(self.jobs.start("r1", "codex", "x")["cap"], 150000)


class ReplyTests(JobsTestCase):
    def setUp(self):
        super().setUp()
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "x", tier="low", read_only=True)

    def test_blank_message(self):
        self.finish("j1", session_id="s1")
        for message in ("", "   "):
            with self.assertRaisesRegex(TrioError, "^the message is empty$"):
                self.jobs.reply("j1", message)
        self.assertEqual(len(self.store.list_jobs("r1")), 1)

    def test_still_running(self):
        self.store.update_job("j1", status="running")
        with self.assertRaisesRegex(TrioError, "^job j1 is still running; wait for it first$"):
            self.jobs.reply("j1", "more")

    def test_no_session(self):
        self.finish("j1")
        with self.assertRaisesRegex(TrioError, "^job j1 has no session to continue$"):
            self.jobs.reply("j1", "more")

    def test_unknown_job(self):
        with self.assertRaisesRegex(TrioError, "^no such job j9$"):
            self.jobs.reply("j9", "more")

    def test_continues_session(self):
        self.finish("j1", session_id="s1")
        job = self.jobs.reply("j1", "now fix it")
        self.assertEqual((job["id"], job["parent"], job["session_id"], job["tool"]),
                         ("j2", "j1", "s1", "codex"))
        self.assertEqual((job["role"], job["tier"], job["read_only"]), ("worker", "low", True))
        self.assertEqual(job["prompt"], "Follow-up from the agent that briefed you:\nnow fix it")
        self.assertEqual(job["cap"], 102000)
        self.assertEqual(self.spawn.calls, ["j1", "j2"])

    def test_a_reply_starts_with_the_session_total_of_the_job_it_replies_to(self):
        total = Usage(5000, 100, 50)
        self.finish("j1", session_id="s1", session_total=total)
        self.assertEqual(self.jobs.reply("j1", "again")["session_total"], total)
        self.jobs.cancel("j2")   # cancelled while queued: it never reports a total of its own
        job = self.jobs.reply("j1", "and again")
        self.assertEqual((job["parent"], job["session_total"]), ("j2", total))

    def test_resumes_from_newest_job_in_session(self):
        self.finish("j1", session_id="s1")
        self.jobs.reply("j1", "again")
        with self.assertRaisesRegex(TrioError, "^job j2 is still queued; wait for it first$"):
            self.jobs.reply("j1", "and again")
        self.finish("j2", session_id="s1")
        self.assertEqual(self.jobs.reply("j1", "and again")["parent"], "j2")

    def test_passes_the_run_checks(self):
        self.finish("j1", session_id="s1", usage=Usage(300000, 0, 0))
        with self.assertRaisesRegex(TrioError, "at its ceiling"):
            self.jobs.reply("j1", "more")
        self.jobs.set_cap("r1", 0)
        with self.assertRaisesRegex(TrioError, "limit 100000"):
            self.jobs.reply("j1", "x" * 100001)


def day_refusal(used, ceiling):
    return (f"today's ceiling is reached ({used} of {ceiling} tokens used today); it resets at "
            "midnight, or raise day_ceiling in the config")


class DayCeilingTests(JobsTestCase):
    top_toml = "day_ceiling = 1000"
    extra_toml = "[weights]\nclaude = 2.0\n"

    def setUp(self):
        super().setUp()
        self.now = time.time()   # the one clock both the test and the check use
        self.today = datetime.date.fromtimestamp(self.now)
        by_day = Jobs.usage_by_day
        patcher = mock.patch.object(Jobs, "usage_by_day",
                                    lambda jobs, days: by_day(jobs, days, now=self.now))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.earlier = self.store.create_run(cwd=str(self.tmp), task="t")["id"]   # r1

    def spend(self, tokens, tool="codex", days_ago=0, run_id=None):
        """A finished job of `tokens` fresh input, created at noon `days_ago` days ago."""
        job = self.store.create_job(run_id=run_id or self.earlier, tool=tool, role="worker",
                                    tier="low", status="done", usage=Usage(tokens, 7, 0))
        noon = datetime.datetime.combine(self.today - datetime.timedelta(days=days_ago),
                                         datetime.time(12)).timestamp()
        self.store.conn.execute("UPDATE jobs SET created = ? WHERE n = ?",
                                (noon, int(job["id"][1:])))
        return job["id"]

    def refused(self, call, used=1000):
        with self.assertRaises(TrioError) as cm:
            call()
        self.assertNotIsInstance(cm.exception, OverBudget)
        self.assertEqual(str(cm.exception), day_refusal(used, 1000))

    def test_today_counts_every_run_with_weights_and_not_yesterday(self):
        self.spend(100, "claude")                 # counts 200
        self.spend(50)
        self.spend(99999, days_ago=1)
        self.jobs.start_run("pair")
        self.spend(30, run_id="r2")
        self.assertEqual(self.jobs.used_today(), 280)

    def test_start_run_refuses_at_the_ceiling(self):
        self.spend(400, "claude")
        self.spend(200)
        self.refused(lambda: self.jobs.start_run("pair"))
        self.assertEqual([r["id"] for r in self.store.list_runs()], ["r1"])

    def test_start_refuses_at_the_ceiling(self):
        self.jobs.start_run("pair")
        self.spend(1500)
        self.refused(lambda: self.jobs.start("r2", "claude", "x"), used=1500)
        self.assertEqual(self.store.list_jobs("r2"), [])

    def test_reply_refuses_at_the_ceiling(self):
        self.jobs.start_run("pair")
        first = self.jobs.start("r2", "codex", "x")["id"]
        self.finish(first, session_id="s1")
        self.spend(1000)
        self.refused(lambda: self.jobs.reply(first, "more"))
        self.assertEqual([j["id"] for j in self.store.list_jobs("r2")], [first])

    def test_one_token_under_is_not_refused(self):
        self.spend(999)
        self.jobs.start_run("pair")
        first = self.jobs.start("r2", "codex", "x")
        self.assertEqual(first["cap"], 102000)   # the job's cap is the run's, as before
        self.finish(first["id"], session_id="s1")
        self.jobs.reply(first["id"], "more")

    def test_checked_after_status_and_size_before_the_run_ceiling(self):
        self.jobs.start_run("pair", cap=10)
        self.spend(10, run_id="r2")              # the run is at its own ceiling too
        self.spend(990)
        self.refused(lambda: self.jobs.start("r2", "codex", "x"))
        with self.assertRaisesRegex(TrioError, "^task text is 100001 bytes"):
            self.jobs.start("r2", "codex", "x" * 100001)
        self.jobs.stop_run("r2")
        with self.assertRaisesRegex(TrioError, "^run r2 is stopped$"):
            self.jobs.start("r2", "codex", "x")

    def test_jobs_already_running_are_not_stopped(self):
        self.jobs.start_run("pair")
        running = self.jobs.start("r2", "codex", "x")["id"]
        self.store.update_job(running, status="running")
        self.spend(1000)
        self.refused(lambda: self.jobs.start("r2", "claude", "y"))
        self.assertEqual(self.store.get_job(running)["status"], "running")


class NoDayCeilingTests(JobsTestCase):
    def test_no_usage_query_at_admission(self):
        self.assertEqual(self.jobs.config["day_ceiling"], 0)
        with mock.patch.object(Store, "jobs_created_since",
                               side_effect=AssertionError("queried the day's usage")):
            self.jobs.start_run("pair")
            first = self.jobs.start("r1", "codex", "x")["id"]
            self.finish(first, session_id="s1")
            self.jobs.reply(first, "more")


class WaitTests(JobsTestCase):
    def setUp(self):
        super().setUp()
        self.jobs.start_run("lead")

    @mock.patch("triolib.jobs.ALIVE_SECONDS", 0)
    def test_cleanup_after_commit(self):
        for action in ("cancel", "sweep"):
            self.jobs.start("r1", "codex", "a")
            job_id = "j1" if action == "cancel" else "j2"
            self.store.update_job(job_id, pid=999999999)
            with self.subTest(action=action), mock.patch("triolib.jobs.kill_leftovers") as kill:
                kill.side_effect = lambda *_: self.assertFalse(self.store.conn.in_transaction)
                if action == "cancel":
                    self.jobs.cancel(job_id)
                else:
                    self.jobs.status("r1")
                kill.assert_called_once()

    def test_heartbeat_uses_larger_timeout_and_falls_back_on_bad_config(self):
        self.jobs.start("r1", "codex", "a")
        self.store.update_job("j1", pid=999999999, status="running", started=time.time() - 600)
        paths.alive_path("j1").touch()
        for loaded, current in [(2, 15), (15, 2), (15, 0), (2, 0)]:
            with self.subTest(loaded=loaded, current=current):
                self.jobs.config["job_timeout_minutes"] = loaded
                self.write_config(top_toml=f"job_timeout_minutes = {current}")
                expected = "running" if max(loaded, current) >= 15 else "failed"
                self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], expected)

    def test_bad_start_falls_back_to_creation_or_expires(self):
        for job_id in ("j1", "j2"):
            self.jobs.start("r1", "codex", "a")
            self.store.update_job(job_id, pid=999999999, status="running", started="bad")
        self.jobs.status("r1")
        self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], "running")
        self.assertEqual(self.jobs.cancel("j2")["status"], "running")
        self.store.conn.execute("UPDATE jobs SET created = 'bad'")
        paths.alive_path("j1").touch()
        self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], "failed")
        self.assertEqual(self.jobs.cancel("j2")["status"], "cancelled")

    def test_fresh_heartbeat_expires_after_graces_and_extra_minute(self):
        self.write_config(top_toml="job_timeout_minutes = 2")
        self.jobs.config["job_timeout_minutes"] = 2
        self.jobs.start("r1", "codex", "a")
        self.jobs.start("r1", "codex", "b")
        now = time.time()
        limit = 120 + runner.GRACE_SECONDS + runner.EXIT_GRACE_SECONDS + 60
        for job_id in ("j1", "j2"):
            self.store.update_job(job_id, pid=999999999, status="running", started=now - limit)
            paths.alive_path(job_id).touch()
        with mock.patch("triolib.jobs.time.time", return_value=now):
            self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], "running")
        with mock.patch("triolib.jobs.time.time", return_value=now + 1):
            self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], "failed")
            self.assertEqual(self.jobs.cancel("j2")["status"], "cancelled")

    def test_broken_logs_use_start_time_for_status_wait_and_cancel(self):
        (self.home / "logs").touch()
        self.check_start_grace()

    @unittest.skipIf(os.geteuid() == 0, "root can read mode 000 folders")
    def test_unreadable_logs_use_start_time_for_status_wait_and_cancel(self):
        logs = self.home / "logs"
        logs.mkdir(mode=0)
        self.addCleanup(logs.chmod, 0o700)
        self.check_start_grace()

    def check_start_grace(self):
        self.jobs.start("r1", "codex", "a")
        self.jobs.start("r1", "codex", "b")
        start = time.time()
        for job_id in ("j1", "j2"):
            self.store.update_job(job_id, pid=999999999, status="running", started=start)
        with mock.patch("triolib.jobs.time.time", return_value=start + 14):
            self.jobs.status("r1")
            self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], "running")
            self.assertEqual(self.jobs.cancel("j2")["status"], "running")
        with mock.patch("triolib.jobs.time.time", return_value=start + 15):
            self.assertEqual(self.jobs.cancel("j2")["status"], "cancelled")
            self.jobs.status("r1")
            self.assertEqual(self.store.get_job("j1")["status"], "failed")

    def test_heartbeat_allows_only_two_seconds_of_clock_skew(self):
        self.jobs.start("r1", "codex", "a")
        now = int(time.time())
        self.store.update_job("j1", pid=999999999, status="running", started=now - 20)
        alive = paths.alive_path("j1")
        alive.touch()
        with mock.patch("triolib.jobs.time.time", return_value=now):
            os.utime(alive, (now, now + 2))
            self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], "running")
            os.utime(alive, (now, now + 3))
            self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], "failed")

    def test_dead_runner_before_first_heartbeat_gets_startup_grace(self):
        job = self.jobs.start("r1", "codex", "a")
        self.store.update_job("j1", pid=999999999)
        with mock.patch("triolib.jobs.time.time", return_value=job["created"] + 14):
            self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], "queued")
        with mock.patch("triolib.jobs.time.time", return_value=job["created"] + 15):
            self.assertEqual(self.jobs.wait(["j1"], timeout=0)[0]["status"], "failed")

    @mock.patch("triolib.jobs.ALIVE_SECONDS", 0)
    def test_dead_runner_is_swept(self):
        self.jobs.start("r1", "codex", "a")
        self.jobs.start("r1", "codex", "b")
        self.store.update_job("j1", pid=999999999)
        with self.assertRaisesRegex(TrioError, "already has 2 jobs running"):
            self.jobs.start("r1", "codex", "c")
        [job] = self.jobs.wait(["j1"], timeout=1)
        self.assertEqual((job["status"], job["error"]),
                         ("failed", "runner exited unexpectedly"))
        self.assertIsNotNone(job["finished"])
        self.jobs.start("r1", "codex", "c")

    @mock.patch("triolib.jobs.ALIVE_SECONDS", 0)
    def test_reused_pid_does_not_keep_job_alive(self):
        self.jobs.start("r1", "codex", "a")
        stranger = self.spawn.start(["not-a-runner", "j1"])
        self.store.update_job("j1", pid=stranger.pid)
        [job] = self.jobs.wait(["j1"], timeout=1)
        self.assertEqual(job["status"], "failed")
        self.assertIsNone(stranger.poll())

    def test_unrecorded_pid_is_not_swept(self):
        self.store.create_job(run_id="r1", tool="codex", role="worker")
        [job] = self.jobs.wait(["j1"], timeout=0.1)
        self.assertEqual(job["status"], "queued")

    def test_timeout_on_live_job(self):
        self.jobs.start("r1", "codex", "a")
        began = time.monotonic()
        [job] = self.jobs.wait(["j1"], timeout=0.2)
        self.assertGreaterEqual(time.monotonic() - began, 0.2)
        self.assertEqual(job["status"], "queued")

    def test_returns_when_all_terminal(self):
        self.jobs.start("r1", "codex", "a")
        self.jobs.start("r1", "claude", "b")
        self.finish("j1")
        self.finish("j2", status="failed")
        began = time.monotonic()
        jobs = self.jobs.wait(["j1", "j2"])
        self.assertLess(time.monotonic() - began, 1)
        self.assertEqual([j["status"] for j in jobs], ["done", "failed"])

    def test_unknown_job(self):
        with self.assertRaisesRegex(TrioError, "^no such job j9$"):
            self.jobs.wait(["j9"], timeout=0)

    @mock.patch("triolib.jobs.ALIVE_SECONDS", 0)
    def test_status_sweeps_too(self):
        self.jobs.start("r1", "codex", "a")
        self.store.update_job("j1", pid=999999999)
        self.assertEqual(self.jobs.status("r1")["runs"][0]["jobs"][0]["status"], "failed")


class CancelTests(JobsTestCase):
    def setUp(self):
        super().setUp()
        self.jobs.start_run("lead")

    def test_signals_the_runner(self):
        self.jobs.start("r1", "codex", "a")
        self.store.update_job("j1", status="running")
        job = self.jobs.cancel("j1")
        self.assertEqual(self.spawn.procs[0].wait(5), -15)
        self.assertEqual(job["status"], "running")   # the runner itself records the cancel

    def test_queued_job_is_cancelled_directly(self):
        self.jobs.start("r1", "codex", "a")
        self.assertEqual(self.jobs.cancel("j1")["status"], "cancelled")

    @mock.patch("triolib.jobs.ALIVE_SECONDS", 0)
    def test_without_live_runner(self):
        self.jobs.start("r1", "codex", "a")
        self.store.update_job("j1", status="running", pid=999999999)
        job = self.jobs.cancel("j1")
        self.assertEqual(job["status"], "cancelled")
        self.assertIsNotNone(job["finished"])

    @mock.patch("triolib.jobs.ALIVE_SECONDS", 0)
    def test_never_signals_a_stranger(self):
        self.jobs.start("r1", "codex", "a")
        stranger = self.spawn.start(["not-a-runner"])
        self.store.update_job("j1", status="running", pid=stranger.pid)
        self.assertEqual(self.jobs.cancel("j1")["status"], "cancelled")
        time.sleep(0.1)
        self.assertIsNone(stranger.poll())

    def test_terminal_job_unchanged(self):
        self.jobs.start("r1", "codex", "a")
        self.finish("j1")
        self.assertEqual(self.jobs.cancel("j1")["status"], "done")
        self.assertIsNone(self.spawn.procs[0].poll())

    def test_unknown_job(self):
        with self.assertRaisesRegex(TrioError, "^no such job j9$"):
            self.jobs.cancel("j9")


class PaddedIdTests(JobsTestCase):
    """Only the canonical spelling is an id: `r01` and `j01` answer like ids that do not exist."""

    def setUp(self):
        super().setUp()
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "a")
        self.store.update_job("j1", status="running")

    def test_padded_ids_name_nothing(self):
        for run_id in ("r01", "r001", "r00"):
            for call in (lambda: self.jobs.start(run_id, "codex", "b"),
                         lambda: self.jobs.stop_run(run_id),
                         lambda: self.jobs.finish_run(run_id),
                         lambda: self.jobs.set_cap(run_id, 5),
                         lambda: self.jobs.status(run_id)):
                with self.assertRaises(TrioError) as e:
                    call()
                self.assertEqual(str(e.exception), f"no such run {run_id}")
        for job_id in ("j01", "j001"):
            for call in (lambda: self.jobs.cancel(job_id),
                         lambda: self.jobs.reply(job_id, "more"),
                         lambda: self.jobs.wait([job_id], timeout=0)):
                with self.assertRaises(TrioError) as e:
                    call()
                self.assertEqual(str(e.exception), f"no such job {job_id}")
        self.assertEqual([(j["id"], j["run_id"], j["status"]) for j in self.store.list_jobs("r1")],
                         [("j1", "r1", "running")])
        self.assertEqual(self.store.get_run("r1")["status"], "active")
        self.assertIsNone(self.spawn.procs[0].poll())

    def aliases(self):
        """A store whose lookups also take another spelling: what Jobs does after a lookup
        must use the stored id, never the caller's string."""
        get_run, get_job = self.store.get_run, self.store.get_job
        self.store.get_run = lambda run_id: get_run("r1" if run_id == "run-one" else run_id)
        self.store.get_job = lambda job_id: get_job("j1" if job_id == "job-one" else job_id)

    def test_after_a_lookup_the_stored_run_id_is_used(self):
        self.aliases()
        self.jobs.start("run-one", "claude", "b")
        self.assertEqual(self.store.get_job("j2")["run_id"], "r1")
        with self.assertRaisesRegex(TrioError, "^run r1 already has 2 jobs running"):
            self.jobs.start("run-one", "claude", "c")
        self.assertEqual(self.jobs.set_cap("run-one", 900)["id"], "r1")
        self.assertEqual(self.jobs.stop_run("run-one")["status"], "stopped")
        self.assertEqual(self.spawn.procs[0].wait(5), -15)
        self.assertEqual(self.store.get_job("j2")["status"], "cancelled")
        self.assertEqual(self.jobs.status("run-one")["runs"][0]["id"], "r1")

    def test_after_a_lookup_the_stored_job_id_is_used(self):
        self.aliases()
        job = self.jobs.cancel("job-one")
        self.assertEqual(self.spawn.procs[0].wait(5), -15)   # its runner was signalled
        self.assertEqual((job["id"], job["status"]), ("j1", "running"))
        self.finish("j1", session_id="s1")
        self.assertEqual([j["id"] for j in self.jobs.wait(["job-one"], timeout=0)], ["j1"])
        self.assertEqual(self.jobs.reply("job-one", "more")["run_id"], "r1")


class RunControlTests(JobsTestCase):
    def setUp(self):
        super().setUp()
        self.jobs.start_run("lead")

    def test_stop_run_and_set_cap(self):
        self.jobs.start("r1", "codex", "a")
        self.jobs.start("r1", "claude", "b")
        self.store.update_job("j2", status="running")
        self.assertEqual(self.jobs.stop_run("r1")["status"], "stopped")
        self.assertEqual(self.store.get_job("j1")["status"], "cancelled")
        self.assertEqual(self.spawn.procs[1].wait(5), -15)
        with self.assertRaisesRegex(TrioError, "^run r1 is stopped$"):
            self.jobs.start("r1", "codex", "c")
        run = self.jobs.set_cap("r1", 500000)
        self.assertEqual((run["status"], run["ceiling"]), ("active", 500000))

    def test_set_cap_zero_and_negative(self):
        self.assertEqual(self.jobs.set_cap("r1", 0)["ceiling"], 0)
        with self.assertRaises(TrioError):
            self.jobs.set_cap("r1", -1)
        with self.assertRaisesRegex(TrioError, "^no such run r9$"):
            self.jobs.set_cap("r9", 5)

    def test_set_cap_leaves_done_run_done(self):
        self.store.update_run("r1", status="done")
        self.assertEqual(self.jobs.set_cap("r1", 5)["status"], "done")

    def test_stop_unknown_run(self):
        with self.assertRaisesRegex(TrioError, "^no such run r9$"):
            self.jobs.stop_run("r9")


class StructuredBriefTests(JobsTestCase):
    def test_a_schema_job_is_not_asked_for_notes(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "a", schema={"type": "object"})
        self.jobs.start("r1", "codex", "b")
        schema_prompt, plain_prompt = (self.store.get_job(j)["prompt"] for j in ("j1", "j2"))
        self.assertTrue(schema_prompt.endswith(
            'Your final message must be only the JSON object asked for: add no '
            '"NOTES FOR TEAMMATES:" section.'))
        self.assertEqual(schema_prompt.count("NOTES FOR TEAMMATES:"), 1)
        self.assertTrue(plain_prompt.endswith("holding anything the others need."))


class StatusTests(JobsTestCase):
    def test_idle_is_shown_for_an_active_run_without_live_jobs(self):
        self.jobs.start_run("lead")
        self.jobs.start_run("lead")
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "a")
        self.store.update_job("j1", status="running")
        self.jobs.start("r2", "codex", "a")
        self.finish("j2")
        shown = {r["id"]: r["status"] for r in self.jobs.status()["runs"]}
        self.assertEqual(shown, {"r3": "idle", "r2": "idle", "r1": "active"})
        self.assertEqual(self.store.get_run("r2")["status"], "active")   # stored: unchanged
        self.jobs.finish_run("r3")
        self.assertEqual(self.jobs.status("r3")["runs"][0]["status"], "done")
        self.jobs.stop_run("r1")
        self.assertEqual(self.jobs.status("r1")["runs"][0]["status"], "stopped")

    def test_a_queued_job_keeps_the_run_active(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "a")
        self.assertEqual(self.jobs.status("r1")["runs"][0]["status"], "active")

    def test_status_shape(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "a", schema={"type": "object"})
        self.finish("j1", usage=Usage(1000, 50, 500, True), result="answer",
                    structured={"a": 1})
        run = self.jobs.status("r1")["runs"][0]
        self.assertEqual((run["id"], run["used"], run["remaining"]), ("r1", 1500, 298500))
        self.assertEqual(run["by_tool"], {"codex": {"fresh": 1000, "cached": 50, "output": 500,
                                                    "counted": 1500, "estimated": True}})
        [job] = run["jobs"]
        for gone in ("prompt", "result", "structured", "schema"):
            self.assertNotIn(gone, job)
        self.assertEqual((job["id"], job["counted"]), ("j1", 1500))

    def test_status_is_json(self):
        self.jobs.start_run("lead")
        self.jobs.start("r1", "codex", "a")
        self.finish("j1", usage=Usage(10, 2, 5), session_total=Usage(30, 4, 9))
        result = self.jobs.status("r1")
        json.dumps(result)
        [job] = result["runs"][0]["jobs"]
        self.assertEqual(job["usage"],
                         {"fresh": 10, "cached": 2, "output": 5, "estimated": False})
        self.assertNotIn("session_total", job)
        self.assertEqual(job["counted"], 15)

    def test_no_ceiling_and_newest_five(self):
        for _ in range(7):
            self.jobs.start_run("pair", spend="max")
        runs = self.jobs.status()["runs"]
        self.assertEqual([r["id"] for r in runs], ["r7", "r6", "r5", "r4", "r3"])
        self.assertIsNone(runs[0]["remaining"])
        self.assertEqual(runs[0]["by_tool"], {})

    def test_unknown_run(self):
        with self.assertRaisesRegex(TrioError, "^no such run r9$"):
            self.jobs.status("r9")


class UsageLineTests(TrioTestCase):
    def status(self, ceiling, estimated=False):
        tool = {"fresh": 0, "cached": 0, "output": 0, "estimated": False}
        return {"used": 151000, "ceiling": ceiling, "by_tool": {
            "antigravity": dict(tool, counted=53000, estimated=estimated),
            "claude": dict(tool, counted=0),
            "codex": dict(tool, counted=98000)}}

    def test_with_ceiling(self):
        self.assertEqual(usage_line(self.status(300000)),
                         "used 151k of 300k (codex 98k · antigravity 53k)")

    def test_without_ceiling(self):
        self.assertEqual(usage_line(self.status(0)),
                         "used 151k (codex 98k · antigravity 53k)")

    def test_estimated(self):
        self.assertEqual(usage_line(self.status(300000, estimated=True)),
                         "used 151k of 300k (codex 98k · antigravity 53k) ~estimated")
