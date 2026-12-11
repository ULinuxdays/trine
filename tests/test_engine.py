import json
import unittest

from triolib.engine import PLAN_SCHEMA, REVIEW_SCHEMA, VERDICT_SCHEMA, cut, run_mode
from triolib.jobs import TrioError


def job(text="", status="done", structured=None, error=None, tokens=0):
    return {"status": status, "result": text, "structured": structured, "error": error,
            "tokens": tokens}


class FakeJobs:
    """Records every call; hands out scripted jobs in order."""

    def __init__(self, scripted, raises_at=None):
        self.script = list(scripted)
        self.calls = []
        self.waits = []
        self.by_id = {}
        self.n = 0
        self.raises_at = raises_at

    def _next(self, tool, role):
        self.n += 1
        if self.raises_at == self.n:
            raise TrioError("run r1 is at its ceiling (10 of 10 tokens used)")
        j = dict(self.script.pop(0), id=f"j{self.n}", tool=tool, role=role, tier="low")
        self.by_id[j["id"]] = j
        return j

    def start(self, run_id, tool, task, role="worker", tier=None, read_only=None, schema=None):
        self.calls.append(dict(method="start", tool=tool, role=role, read_only=read_only,
                               schema=schema, text=task))
        return self._next(tool, role)

    def reply(self, job_id, message, schema=None):
        self.calls.append(dict(method="reply", job=job_id, schema=schema, text=message))
        base = self.by_id[job_id]
        return self._next(base["tool"], base["role"])

    def wait(self, ids, timeout=None):
        self.waits.append(list(ids))
        return [self.by_id[i] for i in ids]

    def counted(self, j):
        return j["tokens"]


def make_run(flow, parallel=3, rounds=1, workers=("codex", "antigravity")):
    return {"id": "r1", "flow": flow, "manager": "claude", "workers": list(workers),
            "parallel": parallel, "review_rounds": rounds}


def go(flow, script, **kw):
    fake = FakeJobs(script, kw.pop("raises_at", None))
    lines = []
    result = run_mode(fake, make_run(flow, **kw), "the task", out=lines.append)
    return fake, result, lines


def shape(fake):
    return [(c["method"], c.get("tool") or c.get("job"), c.get("role")) for c in fake.calls]


OK = {"ok": True, "issues": []}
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
        self.assertIn("v2", r["summary"])
        self.assertIn("Unresolved: typo", r["summary"])

    def test_no_verdict(self):
        for structured in (None, {"issues": []}, {"ok": "yes", "issues": []}):
            _, r, _ = go("pair", [job("v1"), job("", structured=structured)])
            self.assertEqual(r, {"status": "stopped", "summary": "v1",
                                 "reason": "checker returned no verdict"})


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


def plan(*tasks):
    return job("plan", structured={"tasks": [{"tool": t, "task": x} for t, x in tasks], "notes": ""})


def review(done=True, summary="all good", followups=(), new_tasks=()):
    return job("", structured={"done": done, "summary": summary, "followups": list(followups),
                               "new_tasks": [{"tool": t, "task": x} for t, x in new_tasks]})


class LeadTests(unittest.TestCase):
    def test_plan_run_review(self):
        script = [plan(("codex", "a"), ("antigravity", "b")), job("ra"), job("rb"), review()]
        fake, r, _ = go("lead", script)
        self.assertIs(fake.calls[0]["schema"], PLAN_SCHEMA)
        self.assertEqual(shape(fake)[:3], [("start", "claude", "manager"), ("start", "codex", "worker"),
                                           ("start", "antigravity", "worker")])
        self.assertEqual((fake.calls[1]["text"], fake.calls[2]["text"]), ("a", "b"))
        rv = fake.calls[3]
        self.assertEqual((rv["method"], rv["job"], rv["schema"]), ("reply", "j1", REVIEW_SCHEMA))
        for part in ("j2", "ra", "j3", "rb", "done"):
            self.assertIn(part, rv["text"])
        self.assertEqual(r, {"status": "done", "summary": "all good", "reason": None})

    def test_unknown_tool_goes_to_workers_in_turn(self):
        script = [plan(("gpt", "a"), ("gpt", "b")), job("x"), job("y"), review()]
        fake, _, _ = go("lead", script)
        self.assertEqual([c["tool"] for c in fake.calls[1:3]], ["codex", "antigravity"])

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

    def test_no_tasks(self):
        for p in (job("p", structured=None), job("p", structured={"tasks": [], "notes": ""})):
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
        self.assertEqual(r["reason"], "job j1 on claude stopped over its cap (1234 tokens); "
                                      "raise the ceiling with: trio cap r1 <tokens>")

    def test_trio_error_start(self):
        fake, r, _ = go("pair", [job("a")], raises_at=1)
        self.assertEqual(r, {"status": "stopped", "summary": "",
                             "reason": "run r1 is at its ceiling (10 of 10 tokens used)"})

    def test_trio_error_reply_keeps_best_answer(self):
        _, r, _ = go("pair", [job("v1"), job("", structured=BAD)], raises_at=3)
        self.assertEqual((r["status"], r["summary"]), ("stopped", "v1"))
        self.assertIn("ceiling", r["reason"])


class SchemaTests(unittest.TestCase):
    def check(self, schema):
        if schema.get("type") == "object":
            self.assertIs(schema["additionalProperties"], False)
            self.assertEqual(sorted(schema["required"]), sorted(schema["properties"]))
            for sub in schema["properties"].values():
                self.check(sub)
        elif schema.get("type") == "array":
            self.check(schema["items"])

    def test_schemas(self):
        for s in (PLAN_SCHEMA, REVIEW_SCHEMA, VERDICT_SCHEMA):
            self.assertEqual(json.loads(json.dumps(s)), s)
            self.check(s)


class CutTests(unittest.TestCase):
    def test_cut(self):
        self.assertEqual(cut("abc"), "abc")
        long = cut("x" * 20001)
        self.assertEqual(long, "x" * 20000 + " (truncated)")


if __name__ == "__main__":
    unittest.main()
