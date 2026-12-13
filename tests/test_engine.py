import json
import unittest

from helpers import TrioTestCase
from triolib.config import load_config
from triolib.team import run_fields
from triolib import engine
from triolib.engine import LEAD_SCHEMA, VERDICT_SCHEMA, cut, cut_bytes, run_mode
from triolib.jobs import BudgetReserved, CeilingReached, TrioError


RESERVED = ("run r1 has no budget left to hand out: the rest of its ceiling is reserved by jobs "
            "still running; wait for one to finish")


def job(text="", status="done", structured=None, error=None, tokens=0):
    return {"status": status, "result": text, "structured": structured, "error": error,
            "tokens": tokens}


class FakeJobs:
    """Records every call; hands out scripted jobs in order."""

    def __init__(self, scripted, raises_at=None, reserved_at=(),
                 refusal="run r1 is at its ceiling (10 of 10 tokens used)"):
        self.script = list(scripted)
        self.attempts = 0
        self.reserved_at = set(reserved_at)   # attempts refused because the budget is reserved
        self.calls = []
        self.waits = []
        self.by_id = {}
        self.session = {}    # job id -> session key
        self.pending = set()  # started, not yet waited for
        self.n = 0
        self.raises_at = raises_at
        self.refusal = refusal

    def _next(self, tool, role, session=None):
        self.attempts += 1
        if self.attempts in self.reserved_at:
            raise BudgetReserved(RESERVED)
        self.n += 1
        if self.raises_at == self.n:
            raise TrioError(self.refusal)
        j = dict(self.script.pop(0), id=f"j{self.n}", tool=tool, role=role, tier="low")
        self.by_id[j["id"]] = j
        self.session[j["id"]] = session or j["id"]
        self.pending.add(j["id"])
        return j

    def start(self, run_id, tool, task, role="worker", tier=None, read_only=None, schema=None,
              board=True):
        self.calls.append(dict(method="start", tool=tool, role=role, read_only=read_only,
                               schema=schema, text=task, board=board))
        return self._next(tool, role)

    def reply(self, job_id, message, schema=None):
        self.calls.append(dict(method="reply", job=job_id, schema=schema, text=message))
        base = self.by_id[job_id]
        key = self.session[job_id]
        newest = [i for i in self.by_id if self.session[i] == key][-1]
        if newest in self.pending:
            raise TrioError(f"job {newest} is still queued; wait for it first")
        return self._next(base["tool"], base["role"], key)

    def wait(self, ids, timeout=None):
        self.waits.append(list(ids))
        self.pending -= set(ids)
        return [self.by_id[i] for i in ids]

    def counted(self, j):
        return j["tokens"]


def make_run(flow, parallel=3, rounds=1, workers=("codex", "antigravity")):
    return {"id": "r1", "flow": flow, "manager": "claude", "workers": list(workers),
            "parallel": parallel, "review_rounds": rounds}


def go(flow, script, **kw):
    fake = FakeJobs(script, kw.pop("raises_at", None), kw.pop("reserved_at", ()),
                    **({"refusal": kw.pop("refusal")} if "refusal" in kw else {}))
    lines = []
    result = run_mode(fake, make_run(flow, **kw), "the task", out=lines.append)
    return fake, result, lines


def shape(fake):
    return [(c["method"], c.get("tool") or c.get("job"), c.get("role")) for c in fake.calls]


OK = {"ok": True, "issues": []}
NO_ISSUES = "the checker did not approve and listed no issues"
NOTHING_TO_DO = "the manager did not accept the work and gave nothing more to do"
BAD = {"ok": False, "issues": ["typo"]}


class PairTests(unittest.TestCase):
    def test_verdict_ok(self):
        fake, r, lines = go("pair", [job("answer"), job("fine", structured=OK, tokens=1500)])
        self.assertEqual(shape(fake), [("start", "claude", "worker"), ("start", "codex", "checker")])
        self.assertIs(fake.calls[1]["schema"], VERDICT_SCHEMA)
        self.assertIn("answer", fake.calls[1]["text"])
        self.assertEqual(r, {"status": "done", "summary": "answer", "reason": None})
        self.assertEqual(lines[0], "j1 claude worker@low started")
        self.assertIn("j2 done · 2k", lines)

    def test_send_back_then_ok(self):
        fake, r, _ = go("pair", [job("v1"), job("", structured=BAD), job("v2"),
                                 job("", structured=OK)])
        self.assertEqual(shape(fake)[2:], [("reply", "j1", None), ("reply", "j2", None)])
        self.assertIn("typo", fake.calls[2]["text"])
        self.assertIs(fake.calls[3]["schema"], VERDICT_SCHEMA)
        self.assertIn("v2", fake.calls[3]["text"])
        self.assertEqual(r["status"], "done")
        self.assertEqual(r["summary"], "v2")

    def test_never_ok(self):
        fake, r, _ = go("pair", [job("v1"), job("", structured=BAD), job("v2"),
                                 job("", structured=BAD)])
        self.assertEqual(len(fake.calls), 4)
        self.assertEqual(r["status"], "done")
        self.assertIs(r["unresolved"], True)
        self.assertIn("v2", r["summary"])
        self.assertIn("Unresolved: typo", r["summary"])

    def test_no_verdict(self):
        for structured in (None, {"issues": []}, {"ok": "yes", "issues": []}):
            _, r, _ = go("pair", [job("v1"), job("", structured=structured)])
            self.assertEqual(r, {"status": "stopped", "summary": "v1",
                                 "reason": "checker returned no verdict"})


ROLE_NOTE = ("A separate checker reviews your work when you finish, so do not arrange the "
             "checking yourself. Say what you did and how to check it.")


class RolePromptTests(unittest.TestCase):
    def test_checker_scope(self):
        rule = ("Judge the work against the task as written. Report only defects: something "
                "the task asks for that is missing or wrong, or a bug the work introduces. "
                "Do not ask for more than the task asks, and do not report a limit the task "
                "itself accepts. Set ok to true when no such defect is left.")
        for flow, extra in (("pair", ""), ("relay", " and the plan")):
            script = [job("built"), job("", structured=OK)]
            if flow == "relay":
                script.insert(0, job("plan"))
            fake, _, _ = go(flow, script)
            self.assertTrue(fake.calls[-1]["text"].startswith(
                f"Check this work against the task{extra}. {rule}\n\nThe task:"), flow)

    def test_pair_doer(self):
        fake, _, _ = go("pair", [job("answer"), job("", structured=OK)])
        self.assertEqual(fake.calls[0]["text"],
                         f"Do this task. {ROLE_NOTE}\n\nThe task:\nthe task")

    def test_relay_plan(self):
        fake, _, _ = go("relay", [job("plan"), job("built"), job("", structured=OK)])
        self.assertEqual(fake.calls[0]["text"],
                         "Write a plan for this task. Do not edit any files. "
                         "Keep it short: say what to change, in which files, and which tests "
                         "will prove it. Do not write the code and do not explore more than "
                         "the plan needs: the builder reads the code too.\n\nThe task:\nthe task")

    def test_relay_builder(self):
        fake, _, _ = go("relay", [job("THE PLAN"), job("built"), job("", structured=OK)])
        self.assertEqual(fake.calls[1]["text"], f"Carry out this plan. {ROLE_NOTE}\n\n"
                                                "The task:\nthe task\n\nThe plan:\nTHE PLAN")

    def test_relay_builder_plan_is_cut(self):
        fake, _, _ = go("relay", [job("p" * 30000), job("built"), job("", structured=OK)])
        self.assertTrue(fake.calls[1]["text"].endswith("p" * 20000 + " (truncated)"))

    def test_longest_prompts_fit(self):
        task = "t" * 30000
        for flow, script in (("pair", [job("é" * 30000), job("", structured=OK)]),
                             ("relay", [job("é" * 30000), job("é" * 30000),
                                        job("", structured=OK)])):
            fake = FakeJobs(script)
            run_mode(fake, make_run(flow), task, out=lambda _: None)
            for call in fake.calls:
                self.assertLess(len(call["text"].encode("utf-8")), 100000, flow)


class RelayTests(unittest.TestCase):
    def test_order_and_prompts(self):
        fake, r, _ = go("relay", [job("THE PLAN"), job("built"), job("", structured=OK)])
        self.assertEqual(shape(fake), [("start", "claude", "manager"), ("start", "codex", "worker"),
                                       ("start", "antigravity", "checker")])
        self.assertIn("THE PLAN", fake.calls[1]["text"])
        self.assertIn("built", fake.calls[2]["text"])
        self.assertIs(fake.calls[2]["schema"], VERDICT_SCHEMA)
        self.assertEqual(r["summary"], "built")

    def test_send_back_names_builder(self):
        fake, r, _ = go("relay", [job("P"), job("b1"), job("", structured=BAD), job("b2"),
                                  job("", structured=OK)])
        self.assertEqual(shape(fake)[3:], [("reply", "j2", None), ("reply", "j3", None)])
        self.assertEqual(r["summary"], "b2")


class DefaultRelayTeamTests(TrioTestCase):
    def test_default_team_builds_with_antigravity_checks_with_codex(self):
        self.write_config()
        run = dict(run_fields(load_config(), "relay", "low"), id="r1")
        fake = FakeJobs([job("P"), job("built"), job("", structured=OK)])
        run_mode(fake, run, "the task", out=lambda _l: None)
        self.assertEqual(shape(fake), [("start", "claude", "manager"),
                                       ("start", "antigravity", "worker"),
                                       ("start", "codex", "checker")])


class CouncilTests(unittest.TestCase):
    def test_flow(self):
        script = [job("A"), job("B"), job("C"), job("A2"), job("B2"), job("C2"), job("MERGED")]
        fake, r, _ = go("council", script, parallel=2)
        self.assertEqual([c["tool"] for c in fake.calls[:3]], ["claude", "codex", "antigravity"])
        self.assertEqual(fake.waits[:2], [["j1", "j2"], ["j3"]])
        self.assertTrue(all(c["read_only"] for c in fake.calls[:3]))
        replies = fake.calls[3:6]
        self.assertEqual([c["method"] for c in replies], ["reply"] * 3)
        self.assertEqual([c["job"] for c in replies], ["j1", "j2", "j3"])
        self.assertTrue(all("B" in c["text"] and "C" in c["text"] for c in replies[:1]))
        self.assertTrue("A" in replies[1]["text"] and "C" in replies[1]["text"])
        self.assertTrue("A" in replies[2]["text"] and "B" in replies[2]["text"])
        last = fake.calls[6]
        self.assertEqual((last["method"], last["role"], last["tool"]), ("start", "manager", "claude"))
        for a in ("A2", "B2", "C2"):
            self.assertIn(a, last["text"])
        self.assertEqual(r, {"status": "done", "summary": "MERGED", "reason": None})
        self.assertEqual([c["board"] for c in fake.calls[:3]], [False] * 3)
        self.assertIs(last["board"], True)


class BoardFlagTests(unittest.TestCase):
    def test_only_council_first_answers_hide_the_board(self):
        runs = [("pair", [job("v1"), job("", structured=BAD), job("v2"), job("", structured=OK)]),
                ("relay", [job("P"), job("b"), job("", structured=OK)]),
                ("lead", [plan(("codex", "a")), job("ra"),
                          review(False, "w", new_tasks=[("codex", "c")]), job("rc"), review()])]
        for flow, script in runs:
            fake, r, _ = go(flow, script)
            self.assertEqual(r["status"], "done", flow)
            starts = [c for c in fake.calls if c["method"] == "start"]
            self.assertTrue(all(c["board"] is True for c in starts), flow)


def plan(*tasks):
    return job("plan", structured={"done": False, "summary": "", "followups": [],
                                   "new_tasks": [{"tool": t, "task": x} for t, x in tasks]})


def review(done=True, summary="all good", followups=(), new_tasks=()):
    return job("", structured={"done": done, "summary": summary, "followups": list(followups),
                               "new_tasks": [{"tool": t, "task": x} for t, x in new_tasks]})


class LeadTests(unittest.TestCase):
    def test_plan_run_review(self):
        script = [plan(("codex", "a"), ("antigravity", "b")), job("ra"), job("rb"), review()]
        fake, r, _ = go("lead", script)
        self.assertIs(fake.calls[0]["schema"], LEAD_SCHEMA)
        self.assertEqual(shape(fake)[:3], [("start", "claude", "manager"), ("start", "codex", "worker"),
                                           ("start", "antigravity", "worker")])
        self.assertEqual((fake.calls[1]["text"], fake.calls[2]["text"]), ("a", "b"))
        rv = fake.calls[3]
        self.assertEqual((rv["method"], rv["job"], rv["schema"]), ("reply", "j1", LEAD_SCHEMA))
        for part in ("j2", "ra", "j3", "rb", "done"):
            self.assertIn(part, rv["text"])
        self.assertEqual(r, {"status": "done", "summary": "all good", "reason": None})

    def test_summary_drops_the_notes_for_teammates(self):
        script = [plan(("codex", "a")), job("ra"),
                  review(summary="All done.\n\nNOTES FOR TEAMMATES:\n- x")]
        _, r, _ = go("lead", script)
        self.assertEqual(r["summary"], "All done.")

    def test_unknown_tool_goes_to_workers_in_turn(self):
        script = [plan(("gpt", "a"), ("gpt", "b")), job("x"), job("y"), review()]
        fake, _, _ = go("lead", script)
        self.assertEqual([c["tool"] for c in fake.calls[1:3]], ["codex", "antigravity"])

    def test_planned_tasks_for_tools_off_the_team_go_to_the_workers(self):
        script = [plan(("antigravity", "a"), ("claude", "b")), job("x"), job("y"), review()]
        fake, r, _ = go("lead", script, workers=("codex",))
        self.assertEqual([(c["method"], c["tool"], c["text"]) for c in fake.calls[1:3]],
                         [("start", "codex", "a"), ("start", "codex", "b")])
        self.assertEqual(r["status"], "done")

    def test_new_tasks_for_tools_off_the_team_go_to_the_workers_in_turn(self):
        script = [plan(("codex", "a")), job("ra"),
                  review(False, "more", new_tasks=[("claude", "c"), ("agy", "d"),
                                                   ("claude", "e")]),
                  job("rc"), job("rd"), job("re"), review()]
        fake, r, _ = go("lead", script, workers=("codex", "antigravity"))
        starts = [(c["tool"], c["text"]) for c in fake.calls if c["method"] == "start"]
        self.assertEqual(starts[2:], [("codex", "c"), ("antigravity", "d"), ("antigravity", "e")])
        self.assertEqual(r["status"], "done")

    def test_too_many_tasks_dropped(self):
        script = [plan(*[("codex", str(i)) for i in range(5)])] + [job("x")] * 4 + [review()]
        fake, _, lines = go("lead", script)
        self.assertEqual(len([c for c in fake.calls if c["method"] == "start"]), 5)  # 1 plan + 4
        self.assertTrue(any("dropped" in line for line in lines))

    def test_followups_and_new_tasks(self):
        script = [plan(("codex", "a"), ("antigravity", "b")), job("ra"), job("rb"),
                  review(False, "not yet", followups=[{"job": "j3", "message": "fix"},
                                                      {"job": "nope", "message": "zzz"}],
                         new_tasks=[("codex", "c")]),
                  job("rb2"), job("rc"), review(True, "final")]
        fake, r, lines = go("lead", script, rounds=2)
        self.assertEqual(fake.calls[4]["method"], "reply")
        self.assertEqual((fake.calls[4]["job"], fake.calls[4]["text"]), ("j3", "fix"))
        self.assertEqual((fake.calls[5]["method"], fake.calls[5]["tool"], fake.calls[5]["text"]),
                         ("start", "codex", "c"))
        self.assertEqual(fake.calls[6]["job"], "j1")
        self.assertIn("rb2", fake.calls[6]["text"])
        self.assertNotIn("Job j3 ", fake.calls[6]["text"])   # listed under its newest id
        self.assertIn("Job j5 ", fake.calls[6]["text"])
        self.assertEqual(len(fake.calls), 7)
        self.assertTrue(any("unknown job" in line for line in lines))
        self.assertEqual(r["summary"], "final")

    def test_rounds_run_out(self):
        nd = lambda: review(False, "wip", followups=[{"job": "j2", "message": "f"},
                                                     {"job": "nope", "message": "z"}],
                            new_tasks=[("codex", "c")])
        script = [plan(("codex", "a")), job("ra"), nd(), job("ra2"), job("rc"), nd()]
        fake, r, _ = go("lead", script, rounds=1)
        self.assertEqual(len(fake.calls), 6)   # plan, worker, review, reply, start, review
        self.assertEqual(r["status"], "done")
        self.assertIs(r["unresolved"], True)
        self.assertIsNone(r["reason"])
        self.assertEqual(r["summary"], "wip\nUnresolved: the manager still wanted 1 follow-ups "
                                       "and 1 new tasks when the review rounds ran out")

    def test_zero_rounds(self):
        script = [plan(("codex", "a")), job("ra"),
                  review(False, "wip", followups=[{"job": "j2", "message": "f"}])]
        fake, r, _ = go("lead", script, rounds=0)
        self.assertEqual(len(fake.calls), 3)
        self.assertTrue(r["summary"].endswith(
            "\nUnresolved: the manager still wanted 1 follow-ups and 0 new tasks "
            "when the review rounds ran out"))

    def test_plan_prompt(self):
        fake, _, _ = go("lead", [plan(("codex", "a")), job("ra"), review()])
        self.assertEqual(
            fake.calls[0]["text"],
            "Plan this task as a list of jobs for your workers (codex, antigravity). Each job "
            "needs a tool and a self-contained task. Give at most 4 jobs; more are dropped. "
            "List the jobs under `new_tasks`; set `done` to false and leave `summary` and "
            "`followups` empty.\n\nThe task:\nthe task")

    def test_plan_reads_only_new_tasks(self):
        done_plan = job("plan", structured={"done": True, "summary": "ignored",
                                            "followups": [{"job": "j1", "message": "m"}],
                                            "new_tasks": [{"tool": "codex", "task": "a"}]})
        fake, r, _ = go("lead", [done_plan, job("ra"), review(summary="final")])
        self.assertEqual([(c["method"], c.get("tool"), c["text"]) for c in fake.calls[1:2]],
                         [("start", "codex", "a")])
        self.assertEqual(fake.calls[2]["method"], "reply")
        self.assertEqual(r, {"status": "done", "summary": "final", "reason": None})

    def test_plan_with_the_old_tasks_key_has_no_tasks(self):
        old = job("p", structured={"tasks": [{"tool": "codex", "task": "a"}], "notes": ""})
        fake, r, _ = go("lead", [old])
        self.assertEqual((r["status"], r["reason"]), ("stopped", "manager returned no tasks"))
        self.assertEqual(len(fake.calls), 1)

    def test_no_tasks(self):
        for p in (job("p", structured=None),
                  job("p", structured={"done": False, "summary": "", "followups": [],
                                       "new_tasks": []})):
            fake, r, _ = go("lead", [p])
            self.assertEqual(r["status"], "stopped")
            self.assertEqual(r["reason"], "manager returned no tasks")
            self.assertEqual(len(fake.calls), 1)

    def test_no_review(self):
        _, r, _ = go("lead", [plan(("codex", "a")), job("ra"), job("", structured=None)])
        self.assertEqual((r["status"], r["reason"]), ("stopped", "manager returned no review"))

    def test_over_cap_worker_reported_to_manager(self):
        script = [plan(("codex", "a")), job("partial", status="stopped_over_cap"), review()]
        fake, r, _ = go("lead", script)
        self.assertIn("stopped_over_cap", fake.calls[2]["text"])
        self.assertIn("partial", fake.calls[2]["text"])
        self.assertEqual(r["status"], "done")


def raw_review(**fields):
    base = {"done": False, "summary": "s", "followups": [], "new_tasks": []}
    return job("", structured=dict(base, **fields))


class MalformedOutputTests(unittest.TestCase):
    def pair_summary(self, issues):
        _, r, _ = go("pair", [job("v1"), job("", structured={"ok": False, "issues": issues})],
                     rounds=0)
        self.assertEqual(r["status"], "done")
        return r["summary"]

    def test_issue_shapes(self):
        self.assertTrue(self.pair_summary(5).endswith(f"Unresolved: {NO_ISSUES}"))
        self.assertTrue(self.pair_summary("typo").endswith(f"Unresolved: {NO_ISSUES}"))
        self.assertTrue(self.pair_summary([1]).endswith("Unresolved: 1"))
        self.assertIn("Unresolved: {'a': 1}", self.pair_summary([{"a": 1}]))

    def test_issue_shapes_on_send_back(self):
        fake, r, lines = go("pair", [job("v1"), job("", structured={"ok": False, "issues": 5}),
                                     job("v2"), job("", structured=OK)])
        self.assertEqual(len(fake.calls), 2)   # nothing to send back
        self.assertEqual((r["status"], r["summary"], r["unresolved"]),
                         ("done", f"v1\n\nUnresolved: {NO_ISSUES}", True))
        self.assertIn("j2 verdict: not ok (no issues listed)", lines)

    def test_no_issues_after_a_send_back(self):
        fake, r, lines = go("pair", [job("v1"), job("", structured=BAD), job("v2"),
                                     job("", structured={"ok": False, "issues": []})], rounds=3)
        self.assertEqual(len(fake.calls), 4)
        self.assertEqual((r["summary"], r["unresolved"]), (f"v2\n\nUnresolved: {NO_ISSUES}", True))
        self.assertIn("j4 verdict: not ok (no issues listed)", lines)

    def test_lead_review_shapes(self):
        bad = [
            {"followups": [{"job": ["x"], "message": "m"}]},
            {"followups": 5},
            {"followups": ["str", 7, None]},
            {"followups": [{"job": "j2", "message": 5}, {"job": "j2"}]},
            {"new_tasks": 5},
            {"new_tasks": [5, "x", {"tool": ["a"], "task": 3}, {"tool": {}, "task": "ok"}]},
            {"summary": 7},
            {"followups": None, "new_tasks": None},
        ]
        for fields in bad:
            script = [plan(("codex", "a")), job("ra"), raw_review(**fields)]
            if fields.get("new_tasks") == [5, "x", {"tool": ["a"], "task": 3},
                                           {"tool": {}, "task": "ok"}]:
                script += [job("rc")]
            script += [review()]
            _, r, _ = go("lead", script, rounds=1)
            self.assertEqual(r["status"], "done", fields)
            self.assertIsInstance(r["summary"], str)


class LeadNothingToDoTests(unittest.TestCase):
    def test_blank_followups_and_tasks_start_nothing(self):
        script = [plan(("codex", "a"), ("codex", "  "), ("antigravity", "")), job("ra"),
                  review(False, "w", followups=[{"job": "j2", "message": "  "},
                                                {"job": "j2", "message": "fix it"}],
                         new_tasks=[("codex", "\n"), ("codex", "c")]),
                  job("ra2"), job("rc"), review()]
        fake, r, _ = go("lead", script, rounds=1)
        work = [(c["method"], c["text"]) for c in fake.calls if c["schema"] is None]
        self.assertEqual(work, [("start", "a"), ("reply", "fix it"), ("start", "c")])
        self.assertEqual(r["status"], "done")

    def test_skipped_followups_are_counted_not_shown(self):
        script = [plan(("codex", "a")), job("ra"),
                  review(False, "w", followups=[{"job": "nope", "message": "SECRET"},
                                                {"job": "j2", "message": " "}, "junk",
                                                {"job": "j2", "message": "go"}]),
                  job("ra2"), review()]
        _, _, lines = go("lead", script)
        self.assertIn("skipped 3 follow-up(s) that were blank, malformed or named an unknown job",
                      lines)
        self.assertFalse([x for x in lines if "SECRET" in x or "junk" in x], lines)

    def test_plan_prompt_gives_the_limit(self):
        fake, _, _ = go("lead", [plan(("codex", "a")), job("ra"), review()])
        self.assertIn("Give at most 4 jobs; more are dropped.", fake.calls[0]["text"])

    def test_not_done_with_nothing_to_start_ends_unresolved(self):
        for rounds in (0, 2):
            script = [plan(("codex", "a")), job("ra"),
                      review(False, "wip", followups=[{"job": "j2", "message": ""}]),
                      review()]
            fake, r, lines = go("lead", script, rounds=rounds)
            self.assertEqual(len(fake.calls), 3, rounds)   # plan, worker, one review
            self.assertEqual((r["status"], r["summary"], r["unresolved"]),
                             ("done", f"wip\nUnresolved: {NOTHING_TO_DO}", True))
            self.assertNotIn("the manager did not mark the work done; no review rounds left",
                             lines)


class SameThreadFollowupTests(unittest.TestCase):
    def test_merged_into_one_reply(self):
        script = [plan(("codex", "a")), job("ra"),
                  review(False, "w", followups=[{"job": "j2", "message": "one"},
                                                {"job": "j2", "message": "two"}]),
                  job("ra2"),
                  review(False, "w2", followups=[{"job": "j2", "message": "x"},
                                                 {"job": "j4", "message": "y"}]),
                  job("ra3"), review()]
        fake, r, _ = go("lead", script, rounds=2)
        replies = [c for c in fake.calls if c["method"] == "reply" and c["schema"] is None]
        self.assertEqual([(c["job"], c["text"]) for c in replies],
                         [("j2", "one\n\ntwo"), ("j2", "x\n\ny")])
        self.assertEqual(r["status"], "done")

    def test_unresolved_counts_threads(self):
        script = [plan(("codex", "a")), job("ra"),
                  review(False, "w", followups=[{"job": "j2", "message": "one"},
                                                {"job": "j2", "message": "two"}])]
        _, r, _ = go("lead", script, rounds=0)
        self.assertIn("wanted 1 follow-ups and 0 new tasks", r["summary"])

    def test_fake_models_the_gate(self):
        fake = FakeJobs([job("a"), job("b")])
        first = fake.start("r1", "codex", "t")
        with self.assertRaises(TrioError):
            fake.reply(first["id"], "m")


class BudgetTests(unittest.TestCase):
    def test_eight_big_results(self):
        big = "é" * 20000
        tasks = [("codex", str(i)) for i in range(8)]
        script = [plan(*tasks)] + [job(big)] * 8 + [review()]
        fake, _, _ = go("lead", script, parallel=8, workers=("codex", "antigravity", "claude",
                                                             "codex"))
        text = fake.calls[-1]["text"]
        self.assertLess(len(text.encode("utf-8")), 100000)
        self.assertEqual(text.count(" (truncated)"), 8)

    def test_cut_never_splits_a_character(self):
        for text in ("é" * 50, "日本語" * 20, "a😀" * 40):
            for limit in range(1, 30):
                out = cut_bytes(text, limit)
                out.encode("utf-8").decode("utf-8")
                self.assertTrue(out.endswith(" (truncated)"))
                self.assertLessEqual(len(out[:-len(" (truncated)")].encode("utf-8")), limit)

    def test_cut_uses_shared_budget(self):
        self.assertEqual(cut("x" * 30000, pieces=1), "x" * 20000 + " (truncated)")
        self.assertEqual(cut("x" * 30000, pieces=4), "x" * 15000 + " (truncated)")
        self.assertEqual(cut("x" * 15000, pieces=4), "x" * 15000)

    def test_long_task_starts_nothing(self):
        fake = FakeJobs([])
        r = run_mode(fake, make_run("pair"), "x" * 30001, out=lambda _: None)
        self.assertEqual(fake.calls, [])
        self.assertEqual(r, {"status": "stopped", "summary": "", "reason":
                             "task text is 30001 bytes (limit 30000); put the details in a file "
                             "and point to it"})


class WorkerCountTests(unittest.TestCase):
    def test_relay_with_three_workers(self):
        fake, r, _ = go("relay", [job("P"), job("b"), job("", structured=OK)],
                        workers=("codex", "antigravity", "claude"))
        self.assertEqual([c["tool"] for c in fake.calls], ["claude", "codex", "antigravity"])
        self.assertEqual(r["status"], "done")

    def test_council_with_three_workers(self):
        fake, r, _ = go("council", [job("A")] * 7, workers=("codex", "antigravity", "claude"))
        self.assertEqual([c["tool"] for c in fake.calls[:3]], ["claude", "codex", "antigravity"])
        self.assertEqual(r["status"], "done")


class PartialGroupTests(unittest.TestCase):
    def test_started_jobs_are_waited_for(self):
        fake, r, lines = go("council", [job("A", tokens=5), job("B")], raises_at=2)
        self.assertEqual(fake.waits, [["j1"]])
        self.assertIn("j1 done · 5", lines)
        self.assertEqual((r["status"], r["reason"]),
                         ("stopped", "run r1 is at its ceiling (10 of 10 tokens used)"))


    def test_a_day_ceiling_refusal_waits_for_the_group_and_is_no_budget_stop(self):
        day = ("today's ceiling is reached (2000 of 2000 tokens used today); it resets at "
               "midnight, or raise day_ceiling in the config")
        fake, r, lines = go("lead", [plan(("codex", "a"), ("antigravity", "b")),
                                     job("ra", tokens=7)], raises_at=3, refusal=day)
        self.assertEqual(fake.waits, [["j1"], ["j2"]])
        self.assertIn("j2 done · 7", lines)
        self.assertEqual(r, {"status": "stopped", "summary": "", "reason": day})


class ReservedBudgetTests(unittest.TestCase):
    def test_refused_start_waits_for_the_group_then_tries_again(self):
        fake, r, lines = go("council", [job("A", tokens=5)] * 7, reserved_at={2})
        self.assertEqual(fake.waits[:2], [["j1"], ["j2", "j3"]])
        self.assertEqual([c["tool"] for c in fake.calls[:4]],
                         ["claude", "codex", "codex", "antigravity"])
        self.assertEqual(r["status"], "done")

    def test_second_refusal_stops_the_flow(self):
        fake, r, _ = go("council", [job("A")] * 7, reserved_at={2, 3})
        self.assertEqual(fake.waits, [["j1"]])
        self.assertEqual((r["status"], r["reason"]), ("stopped", RESERVED))

    def test_refusal_of_a_groups_first_start_stops_the_flow(self):
        fake, r, _ = go("pair", [job("a")], reserved_at={1})
        self.assertEqual((fake.waits, r["status"], r["reason"]), ([], "stopped", RESERVED))


class FailureTests(unittest.TestCase):
    def test_failed_job(self):
        script = [plan(("codex", "a"), ("antigravity", "b")),
                  job("", status="failed", error="not signed in"), job("ok")]
        fake, r, _ = go("lead", script)
        self.assertEqual((r["status"], r["reason"]),
                         ("stopped", "job j2 on codex failed: not signed in"))
        self.assertEqual(len(fake.calls), 3)

    def test_timed_out_and_cancelled(self):
        for status in ("timed_out", "cancelled"):
            _, r, _ = go("pair", [job("", status=status, error="e")])
            self.assertEqual(r["reason"], f"job j1 on claude {status}: e")

    def test_over_cap_elsewhere_stops(self):
        _, r, _ = go("pair", [job("part", status="stopped_over_cap", tokens=1234)])
        self.assertEqual(r["status"], "stopped")
        self.assertEqual(r["reason"], "job j1 on claude stopped over its cap (1234 tokens)")
        self.assertIs(r["budget"], True)

    def test_ceiling_and_reservation_are_budget_stops(self):
        for error, reason in ((CeilingReached("r1", 10, 10),
                               "run r1 is at its ceiling (10 of 10 tokens used)"),
                              (BudgetReserved(RESERVED), RESERVED)):
            fake = FakeJobs([])
            fake.start = lambda *a, error=error, **kw: (_ for _ in ()).throw(error)
            r = run_mode(fake, make_run("pair"), "the task", out=lambda line: None)
            self.assertEqual((r["status"], r["reason"], r["budget"]),
                             ("stopped", reason, True))

    def test_other_stops_are_not_budget_stops(self):
        _, r, _ = go("pair", [job("a")], raises_at=1)
        self.assertNotIn("budget", r)
        _, r, _ = go("pair", [job("", status="failed", error="boom")])
        self.assertNotIn("budget", r)

    def test_no_bare_colon_without_an_error(self):
        for status, error, reason in (("failed", "", "job j1 on claude failed"),
                                      ("failed", None, "job j1 on claude failed"),
                                      ("cancelled", "cancelled", "job j1 on claude cancelled"),
                                      ("timed_out", "no answer within 30 minutes",
                                       "job j1 on claude timed_out: no answer within 30 minutes")):
            _, r, _ = go("pair", [job("", status=status, error=error)])
            self.assertEqual(r["reason"], reason)

    def test_trio_error_start(self):
        fake, r, _ = go("pair", [job("a")], raises_at=1)
        self.assertEqual(r, {"status": "stopped", "summary": "",
                             "reason": "run r1 is at its ceiling (10 of 10 tokens used)"})

    def test_trio_error_reply_keeps_best_answer(self):
        _, r, _ = go("pair", [job("v1"), job("", structured=BAD)], raises_at=3)
        self.assertEqual((r["status"], r["summary"]), ("stopped", "v1"))
        self.assertIn("ceiling", r["reason"])


NOTED = "done it\n\nNOTES FOR TEAMMATES:\n- file is x"


class TerminalOutputTests(unittest.TestCase):
    def test_pair_summary_drops_notes_and_reports_verdict(self):
        fake, r, lines = go("pair", [job(NOTED), job("", structured=OK)])
        self.assertEqual(r["summary"], "done it")
        self.assertIn("file is x", fake.calls[1]["text"])   # embedded answers are unchanged
        self.assertIn("j2 verdict: ok", lines)
        self.assertLess(lines.index("j2 done · 0"), lines.index("j2 verdict: ok"))

    def test_verdict_with_issues(self):
        _, r, lines = go("pair", [job(NOTED), job("", structured={
            "ok": False, "issues": ["typo", "wrong name"]})], rounds=0)
        self.assertIn("j2 verdict: 2 issue(s): typo; wrong name", lines)
        self.assertEqual(r["summary"], "done it\n\nUnresolved: typo; wrong name")

    def test_long_issues_are_cut(self):
        _, _, lines = go("pair", [job("v"), job("", structured={
            "ok": False, "issues": ["x" * 150, "y" * 150]})], rounds=0)
        [line] = [x for x in lines if "verdict" in x]
        text = ("x" * 150 + "; " + "y" * 150)[:199] + "…"
        self.assertEqual(line, "j2 verdict: 2 issue(s): " + text)
        self.assertEqual(len(text), 200)

    def test_a_500_character_issue_is_cut_to_200_with_an_ellipsis(self):
        _, _, lines = go("pair", [job("v"), job("", structured={
            "ok": False, "issues": ["z" * 500]})], rounds=0)
        [line] = [x for x in lines if "verdict" in x]
        prefix = "j2 verdict: 1 issue(s): "
        self.assertEqual(line[len(prefix):], "z" * 199 + "…")

    def test_issue_with_notes_is_cleaned_everywhere(self):
        messy = {"ok": False, "issues": ["Too long.\n\nNOTES FOR TEAMMATES:\nKeep it short"]}
        fake, r, lines = go("pair", [job("v"), job("", structured=messy), job("v2"),
                                     job("", structured=OK)])
        self.assertIn("j2 verdict: 1 issue(s): Too long.", lines)
        self.assertIn("- Too long.", fake.calls[2]["text"])
        self.assertNotIn("NOTES FOR TEAMMATES", fake.calls[2]["text"])
        _, r, _ = go("pair", [job("v"), job("", structured=messy)], rounds=0)
        self.assertTrue(r["summary"].endswith("Unresolved: Too long."), r["summary"])

    def test_an_issue_that_quotes_the_marker_stays_whole(self):
        quoted = ('The "NOTES FOR TEAMMATES:" section claims the tests pass, '
                  "but they were never run.")
        fake, _, lines = go("pair", [job("v"), job("", structured={"ok": False, "issues": [quoted]}),
                                     job("v2"), job("", structured=OK)])
        self.assertIn(f"j2 verdict: 1 issue(s): {quoted}", lines)
        self.assertIn(f"- {quoted}\n", fake.calls[2]["text"])

    def test_an_issue_that_is_only_notes_keeps_the_notes(self):
        fake, r, lines = go("pair", [job("v"), job("", structured={
            "ok": False, "issues": ["NOTES FOR TEAMMATES: the build is broken"]}),
                                     job("v2"), job("", structured=OK)])
        self.assertIn("j2 verdict: 1 issue(s): the build is broken", lines)
        self.assertIn("- the build is broken\n", fake.calls[2]["text"])
        _, r, _ = go("pair", [job("v"), job("", structured={
            "ok": False, "issues": ["### NOTES FOR TEAMMATES:\nthe build\nis broken"]})], rounds=0)
        self.assertTrue(r["summary"].endswith("Unresolved: the build is broken"), r["summary"])

    def test_issue_whitespace_is_collapsed_and_blank_issues_dropped(self):
        _, _, lines = go("pair", [job("v"), job("", structured={
            "ok": False, "issues": ["  a \n\t b  ", "", "   \n", "c"]})], rounds=0)
        self.assertIn("j2 verdict: 2 issue(s): a b; c", lines)

    def test_no_issue_left_is_not_ok_with_no_issues_listed(self):
        for issues in (["", "  ", "\n"], ["NOTES FOR TEAMMATES: none"], []):
            _, r, lines = go("pair", [job("v"), job("", structured={
                "ok": False, "issues": issues})], rounds=0)
            self.assertIn("j2 verdict: not ok (no issues listed)", lines, issues)
            self.assertTrue(r["summary"].endswith(NO_ISSUES), r["summary"])

    def test_every_check_reports(self):
        _, r, lines = go("relay", [job("P"), job("b1"), job("", structured=BAD), job(NOTED),
                                   job("", structured=OK)])
        self.assertIn("j3 verdict: 1 issue(s): typo", lines)
        self.assertIn("j5 verdict: ok", lines)
        self.assertEqual(r["summary"], "done it")

    def test_no_verdict_prints_none(self):
        _, _, lines = go("pair", [job("v1"), job("", structured=None)])
        self.assertFalse(any("verdict" in x for x in lines))

    def test_lead_reviews(self):
        script = [plan(("codex", "a")), job("ra"),
                  review(False, "w", followups=[{"job": "j2", "message": "f"},
                                                {"job": "nope", "message": "z"}],
                         new_tasks=[("codex", "c"), ("antigravity", "d")]),
                  job("ra2"), job("rc"), job("rd"), review()]
        _, r, lines = go("lead", script)
        self.assertIn("j3 review: 1 follow-ups, 2 new tasks", lines)
        self.assertIn("j7 review: done", lines)
        self.assertEqual(r["summary"], "all good")

    def test_council_summary_drops_notes(self):
        script = [job("A"), job("B"), job("C"), job("A2"), job("B2"), job("C2"),
                  job("MERGED\nNOTES FOR TEAMMATES: none")]
        _, r, _ = go("council", script)
        self.assertEqual(r["summary"], "MERGED")


class SchemaTests(unittest.TestCase):
    def check(self, schema):
        if schema.get("type") == "object":
            self.assertIs(schema["additionalProperties"], False)
            self.assertEqual(sorted(schema["required"]), sorted(schema["properties"]))
            for sub in schema["properties"].values():
                self.check(sub)
        elif schema.get("type") == "array":
            self.check(schema["items"])

    def test_lead_schema(self):
        pair = lambda a, b: {"type": "array", "items": {
            "type": "object", "properties": {a: {"type": "string"}, b: {"type": "string"}},
            "required": [a, b], "additionalProperties": False}}
        self.assertEqual(LEAD_SCHEMA, {
            "type": "object",
            "properties": {"done": {"type": "boolean"}, "summary": {"type": "string"},
                           "followups": pair("job", "message"), "new_tasks": pair("tool", "task")},
            "required": ["done", "summary", "followups", "new_tasks"],
            "additionalProperties": False})
        self.assertFalse(hasattr(engine, "PLAN_SCHEMA"))
        self.assertFalse(hasattr(engine, "REVIEW_SCHEMA"))

    def test_schemas(self):
        for s in (LEAD_SCHEMA, VERDICT_SCHEMA):
            self.assertEqual(json.loads(json.dumps(s)), s)
            self.check(s)


class CutTests(unittest.TestCase):
    def test_cut(self):
        self.assertEqual(cut("abc"), "abc")
        long = cut("x" * 20001)
        self.assertEqual(long, "x" * 20000 + " (truncated)")


if __name__ == "__main__":
    unittest.main()
