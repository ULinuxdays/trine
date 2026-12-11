"""Step engine for `trio run`: steps through a flow when no agent is in charge."""
from .config import TOOLS, ConfigError, canonical_tool, fmt_tokens
from .jobs import TrioError

MAX_EMBED = 20000

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "tasks": {"type": "array", "items": {
            "type": "object",
            "properties": {"tool": {"type": "string"}, "task": {"type": "string"}},
            "required": ["tool", "task"], "additionalProperties": False}},
        "notes": {"type": "string"},
    },
    "required": ["tasks", "notes"], "additionalProperties": False,
}
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "done": {"type": "boolean"},
        "summary": {"type": "string"},
        "followups": {"type": "array", "items": {
            "type": "object",
            "properties": {"job": {"type": "string"}, "message": {"type": "string"}},
            "required": ["job", "message"], "additionalProperties": False}},
        "new_tasks": {"type": "array", "items": {
            "type": "object",
            "properties": {"tool": {"type": "string"}, "task": {"type": "string"}},
            "required": ["tool", "task"], "additionalProperties": False}},
    },
    "required": ["done", "summary", "followups", "new_tasks"], "additionalProperties": False,
}
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "issues": {"type": "array", "items": {"type": "string"}}},
    "required": ["ok", "issues"], "additionalProperties": False,
}


def cut(text) -> str:
    text = text or ""
    return text if len(text) <= MAX_EMBED else text[:MAX_EMBED] + " (truncated)"


class _Stop(Exception):
    pass


class _Engine:
    def __init__(self, jobs, run, task, out):
        self.jobs, self.run, self.task, self.out = jobs, run, task, out
        self.run_id = run["id"]
        self.best = ""   # the best answer available so far

    # -- shared steps

    def begin(self, kind, *args, **kw):
        job = getattr(self.jobs, kind)(*args, **kw)
        self.out(f"{job['id']} {job['tool']} {job['role']}@{job['tier']} started")
        return job

    def start(self, tool, text, role="worker", **kw):
        return self.begin("start", self.run_id, tool, text, role=role, **kw)

    def reply(self, job_id, text, schema=None):
        return self.begin("reply", job_id, text, schema=schema)

    def settle(self, jobs, allow_cap=False) -> list:
        """Wait for jobs; stop the flow if any ended badly."""
        done = self.jobs.wait([j["id"] for j in jobs])
        for j in done:
            self.out(f"{j['id']} {j['status']} · {fmt_tokens(self.jobs.counted(j))}")
        for j in done:
            if j["status"] == "stopped_over_cap" and not allow_cap:
                raise _Stop(f"job {j['id']} on {j['tool']} stopped over its cap "
                            f"({self.jobs.counted(j)} tokens); raise the ceiling with: "
                            f"trio cap {self.run_id} <tokens>")
            if j["status"] in ("failed", "timed_out", "cancelled"):
                raise _Stop(f"job {j['id']} on {j['tool']} {j['status']}: {j.get('error')}")
        return done

    def group(self, starters, allow_cap=False) -> list:
        """Call each starter (returns a started job) in groups of at most `parallel`."""
        size = max(1, self.run["parallel"])
        done = []
        for i in range(0, len(starters), size):
            started = [s() for s in starters[i:i + size]]
            done += self.settle(started, allow_cap)
        return done

    def one(self, starter, allow_cap=False) -> dict:
        return self.group([starter], allow_cap)[0]

    @staticmethod
    def verdict(job) -> dict:
        v = job.get("structured")
        if not isinstance(v, dict) or not isinstance(v.get("ok"), bool):
            raise _Stop("checker returned no verdict")
        return v

    # -- pair and relay

    def pair(self):
        m, w1 = self.run["manager"], self.run["workers"][0]
        doer = self.one(lambda: self.start(m, self.task))
        return self.review_loop(doer, w1, "Check this work against the task.\n\n"
                                f"The task:\n{self.task}")

    def relay(self):
        m, (w1, w2) = self.run["manager"], self.run["workers"]
        plan = self.one(lambda: self.start(
            m, f"Write a plan for this task. Do not edit any files.\n\nThe task:\n{self.task}",
            role="manager"))
        self.best = plan["result"] or ""
        builder = self.one(lambda: self.start(
            w1, f"Carry out this plan.\n\nThe task:\n{self.task}\n\nThe plan:\n{cut(plan['result'])}"))
        return self.review_loop(builder, w2, "Check this work against the task and the plan.\n\n"
                                f"The task:\n{self.task}\n\nThe plan:\n{cut(plan['result'])}")

    def review_loop(self, doer, checker_tool, brief):
        self.best = doer["result"] or ""
        check = self.one(lambda: self.start(
            checker_tool, f"{brief}\n\nThe work to check:\n{cut(doer['result'])}",
            role="checker", schema=VERDICT_SCHEMA))
        first_check = check["id"]
        verdict = self.verdict(check)
        rounds = self.run["review_rounds"]
        while not verdict["ok"] and rounds > 0:
            rounds -= 1
            issues = "\n".join(f"- {i}" for i in verdict.get("issues") or [])
            redo = self.one(lambda: self.reply(
                doer["id"], f"A checker found these issues with your work:\n{issues}\n"
                            "Please fix them and give your full updated answer."))
            self.best = redo["result"] or ""
            check = self.one(lambda: self.reply(
                first_check, "The work was revised. Here is the new answer:\n"
                             f"{cut(redo['result'])}\n\nPlease check it again.",
                VERDICT_SCHEMA))
            verdict = self.verdict(check)
        if verdict["ok"]:
            return self.best
        return f"{self.best}\n\nUnresolved: {'; '.join(verdict.get('issues') or [])}"

    # -- council

    def council(self):
        tools = [self.run["manager"], *self.run["workers"]]
        question = f"Answer this question. Do not edit any files.\n\n{self.task}"
        firsts = self.group([lambda t=t: self.start(t, question, read_only=True) for t in tools])
        answers = [j["result"] or "" for j in firsts]
        self.best = answers[0]

        def revise(i):
            others = "\n\n".join(f"Answer from {tools[k]}:\n{cut(answers[k])}"
                                 for k in range(3) if k != i)
            return lambda: self.reply(
                firsts[i]["id"], f"Here are the other two answers to the same question:\n\n"
                                 f"{others}\n\nRevise your answer or keep it, and give your final answer.")

        finals = self.group([revise(i) for i in range(3)])
        answers = [j["result"] or "" for j in finals]
        self.best = answers[0]
        shown = "\n\n".join(f"Answer {n + 1} (from {tools[n]}):\n{cut(a)}"
                            for n, a in enumerate(answers))
        merge = self.one(lambda: self.start(
            tools[0], f"Three agents answered the same question. Merge them into one answer.\n\n"
                      f"The question:\n{self.task}\n\n{shown}", role="manager"))
        self.best = merge["result"] or ""
        return self.best

    # -- lead

    def clean_tasks(self, tasks) -> list:
        """Fix tool names and enforce the per-round limit; returns [(tool, text)]."""
        workers = self.run["workers"]
        limit = 2 * len(workers)
        good, turn = [], 0
        for t in tasks if isinstance(tasks, list) else []:
            if not isinstance(t, dict) or not isinstance(t.get("task"), str):
                continue
            try:
                tool = canonical_tool(t.get("tool"))
            except (ConfigError, TypeError, AttributeError):
                tool = None
            if tool not in TOOLS:
                tool = workers[turn % len(workers)]
                turn += 1
            good.append((tool, t["task"]))
        if len(good) > limit:
            self.out(f"dropped {len(good) - limit} task(s) over the limit of {limit} per round")
            good = good[:limit]
        return good

    def lead(self):
        m, workers = self.run["manager"], self.run["workers"]
        plan = self.one(lambda: self.start(
            m, f"Plan this task as a list of jobs for your workers ({', '.join(workers)}). "
               f"Each job needs a tool and a self-contained task.\n\nThe task:\n{self.task}",
            role="manager", schema=PLAN_SCHEMA))
        structured = plan.get("structured")
        tasks = self.clean_tasks(structured.get("tasks") if isinstance(structured, dict) else None)
        if not tasks:
            raise _Stop("manager returned no tasks")
        threads = {}    # first job id of a worker thread -> its newest job
        owner = {}      # any worker job id -> its thread's first job id

        def launch(tool, text):
            def go():
                job = self.start(tool, text)
                threads[job["id"]] = job
                owner[job["id"]] = job["id"]
                return job
            return go

        self.absorb(threads, owner, self.group([launch(t, x) for t, x in tasks], allow_cap=True))
        rounds = self.run["review_rounds"]
        review = self.review(plan["id"], threads, owner)
        while not review["done"] and rounds > 0:
            rounds -= 1
            steps = []
            for root, message in review["followups"]:
                def go(root=root, message=message):
                    job = self.reply(root, message)
                    threads[root] = job
                    owner[job["id"]] = root
                    return job
                steps.append(go)
            steps += [launch(t, x) for t, x in review["new_tasks"]]
            self.absorb(threads, owner, self.group(steps, allow_cap=True))
            review = self.review(plan["id"], threads, owner)
        if review["done"]:
            return self.best
        self.out("the manager did not mark the work done; no review rounds left")
        return (f"{self.best}\nUnresolved: the manager still wanted {len(review['followups'])} "
                f"follow-ups and {len(review['new_tasks'])} new tasks when the review rounds ran out")

    @staticmethod
    def absorb(threads, owner, settled):
        """Keep each worker thread's newest, settled job."""
        for job in settled:
            threads[owner[job["id"]]] = job

    def review(self, plan_id, threads, owner) -> dict:
        shown = "\n\n".join(f"Job {j['id']} on {j['tool']} ended {j['status']}:\n{cut(j['result'])}"
                            for j in threads.values())
        job = self.one(lambda: self.reply(
            plan_id, f"Your workers have finished. Here are the results.\n\n{shown}\n\n"
                     "Say whether the task is done and give a summary. To have a worker continue, "
                     "list a follow-up naming its job id; to assign more work, list new tasks.",
            REVIEW_SCHEMA))
        r = job.get("structured")
        if not isinstance(r, dict) or not isinstance(r.get("done"), bool):
            raise _Stop("manager returned no review")
        self.best = r.get("summary") or ""
        followups = []
        for f in r.get("followups") or []:
            root = owner.get(f.get("job")) if isinstance(f, dict) else None
            if root is None:
                self.out(f"skipped a follow-up naming an unknown job: {f}")
            else:
                followups.append((root, str(f.get("message", ""))))
        return {"done": r["done"], "followups": followups,
                "new_tasks": self.clean_tasks(r.get("new_tasks"))}


def run_mode(jobs, run: dict, task: str, out=print) -> dict:
    engine = _Engine(jobs, run, task, out)
    flow = {"pair": engine.pair, "relay": engine.relay,
            "council": engine.council, "lead": engine.lead}[run["flow"]]
    try:
        return {"status": "done", "summary": flow(), "reason": None}
    except _Stop as e:
        reason = str(e)
    except TrioError as e:
        reason = str(e)
    return {"status": "stopped", "summary": engine.best, "reason": reason}
