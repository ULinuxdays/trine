"""Step engine for `trio run`: steps through a flow when no agent is in charge."""
from .config import ConfigError, canonical_tool, fmt_tokens
from .jobs import BudgetReserved, OverBudget, TrioError
from .runner import answer_without_notes, notes_from

EMBED_BUDGET = 60000   # bytes of answers embedded in one prompt
PIECE_LIMIT = 20000    # bytes for one embedded answer
TASK_LIMIT = 30000     # bytes of task text
CHECK_SCOPE = ("Judge the work against the task as written. Report only defects: something "
               "the task asks for that is missing or wrong, or a bug the work introduces. "
               "Do not ask for more than the task asks, and do not report a limit the task "
               "itself accepts. Set ok to true when no such defect is left.")
CHECKED = ("A separate checker reviews your work when you finish, so do not arrange the "
           "checking yourself. Say what you did and how to check it.")

LEAD_SCHEMA = {   # the plan and every review: one answer format, one Claude prompt cache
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


def cut_bytes(text, limit: int) -> str:
    """At most `limit` UTF-8 bytes of text, on a character boundary, marked when cut."""
    text = text if isinstance(text, str) else ""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", "ignore") + " (truncated)"


def cut(text, pieces: int = 1) -> str:
    """Cut one of `pieces` answers that share a prompt's embed budget."""
    return cut_bytes(text, min(PIECE_LIMIT, EMBED_BUDGET // max(1, pieces)))


def as_list(value) -> list:
    return value if isinstance(value, list) else []


def _issue_text(issue: str) -> str:
    """An issue without a notes section; an issue that is nothing but notes is its notes."""
    return answer_without_notes(issue).strip() or notes_from(issue)


class _Stop(Exception):
    def __init__(self, reason: str, budget: bool = False):
        super().__init__(reason)
        self.budget = budget   # stopped for the run's budget: the ceiling or a job's cap


class _Engine:
    def __init__(self, jobs, run, task, out):
        self.jobs, self.run, self.task, self.out = jobs, run, task, out
        self.run_id = run["id"]
        self.best = ""   # the best answer available so far
        self.unresolved = False   # the flow ended with the checker or manager still objecting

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
                            f"({self.jobs.counted(j)} tokens)", budget=True)
            if j["status"] in ("failed", "timed_out", "cancelled"):
                detail = j.get("error")
                said = f": {detail}" if detail and detail != j["status"] else ""
                raise _Stop(f"job {j['id']} on {j['tool']} {j['status']}{said}")
        return done

    def group(self, starters, allow_cap=False) -> list:
        """Call each starter (returns a started job) in groups of at most `parallel`."""
        size = max(1, self.run["parallel"])
        done = []
        for i in range(0, len(starters), size):
            started = []
            try:
                for s in starters[i:i + size]:
                    try:
                        started.append(s())
                    except BudgetReserved:
                        if not started:
                            raise
                        # The rest of the ceiling is held by this group's jobs: let them
                        # finish, then try once more.
                        done += self.settle(started, allow_cap)
                        started = []
                        started.append(s())
            except TrioError:
                if started:     # do not leave the earlier jobs running unwaited
                    try:
                        self.settle(started, allow_cap=True)
                    except _Stop:
                        pass
                raise
            done += self.settle(started, allow_cap)
        return done

    def one(self, starter, allow_cap=False) -> dict:
        return self.group([starter], allow_cap)[0]

    def verdict(self, job) -> dict:
        v = job.get("structured")
        if not isinstance(v, dict) or not isinstance(v.get("ok"), bool):
            raise _Stop("checker returned no verdict")
        issues = [" ".join(_issue_text(str(i)).split()) for i in as_list(v.get("issues"))]
        issues = [i for i in issues if i]
        if v["ok"]:
            said = "ok"
        elif issues:
            text = "; ".join(issues)
            text = text if len(text) <= 200 else text[:199] + "…"
            said = f"{len(issues)} issue(s): {text}"
        else:
            said = "not ok (no issues listed)"
        self.out(f"{job['id']} verdict: {said}")
        return {"ok": v["ok"], "issues": issues}

    # -- pair and relay

    def pair(self):
        m, w1 = self.run["manager"], self.run["workers"][0]
        doer = self.one(lambda: self.start(m, f"Do this task. {CHECKED}\n\nThe task:\n{self.task}"))
        return self.review_loop(doer, w1, f"Check this work against the task. {CHECK_SCOPE}\n\n"
                                f"The task:\n{self.task}")

    def relay(self):
        m, w1, w2 = self.run["manager"], self.run["workers"][0], self.run["workers"][1]
        plan = self.one(lambda: self.start(
            m, "Write a plan for this task. Do not edit any files. "
               "Keep it short: say what to change, in which files, and which tests will prove it. "
               "Do not write the code and do not explore more than the plan needs: "
               f"the builder reads the code too.\n\nThe task:\n{self.task}",
            role="manager"))
        self.best = answer_without_notes(plan["result"] or "")
        builder = self.one(lambda: self.start(
            w1, f"Carry out this plan. {CHECKED}\n\n"
                f"The task:\n{self.task}\n\nThe plan:\n{cut(plan['result'])}"))
        return self.review_loop(builder, w2, "Check this work against the task and the plan. "
                                f"{CHECK_SCOPE}\n\n"
                                f"The task:\n{self.task}\n\nThe plan:\n{cut(plan['result'], 2)}",
                                pieces=2)

    def review_loop(self, doer, checker_tool, brief, pieces=1):
        self.best = answer_without_notes(doer["result"] or "")
        check = self.one(lambda: self.start(
            checker_tool, f"{brief}\n\nThe work to check:\n{cut(doer['result'], pieces)}",
            role="checker", schema=VERDICT_SCHEMA))
        first_check = check["id"]
        verdict = self.verdict(check)
        rounds = self.run["review_rounds"]
        while not verdict["ok"] and verdict["issues"] and rounds > 0:
            rounds -= 1
            issues = "\n".join(f"- {i}" for i in verdict["issues"])
            redo = self.one(lambda: self.reply(
                doer["id"], f"A checker found these issues with your work:\n{issues}\n"
                            "Please fix them and give your full updated answer."))
            self.best = answer_without_notes(redo["result"] or "")
            check = self.one(lambda: self.reply(
                first_check, "The work was revised. Here is the new answer:\n"
                             f"{cut(redo['result'])}\n\nPlease check it again.",
                VERDICT_SCHEMA))
            verdict = self.verdict(check)
        if verdict["ok"]:
            return self.best
        self.unresolved = True
        said = "; ".join(verdict["issues"]) or "the checker did not approve and listed no issues"
        return f"{self.best}\n\nUnresolved: {said}"

    # -- council

    def council(self):
        tools = [self.run["manager"], *self.run["workers"][:2]]
        question = f"Answer this question. Do not edit any files.\n\n{self.task}"
        firsts = self.group([lambda t=t: self.start(t, question, read_only=True, board=False)
                             for t in tools])
        answers = [j["result"] or "" for j in firsts]
        self.best = answer_without_notes(answers[0])

        def revise(i):
            others = "\n\n".join(f"Answer from {tools[k]}:\n{cut(answers[k], 2)}"
                                 for k in range(3) if k != i)
            return lambda: self.reply(
                firsts[i]["id"], f"Here are the other two answers to the same question:\n\n"
                                 f"{others}\n\nRevise your answer or keep it, and give your final answer.")

        finals = self.group([revise(i) for i in range(3)])
        answers = [j["result"] or "" for j in finals]
        self.best = answer_without_notes(answers[0])
        shown = "\n\n".join(f"Answer {n + 1} (from {tools[n]}):\n{cut(a, 3)}"
                            for n, a in enumerate(answers))
        merge = self.one(lambda: self.start(
            tools[0], f"Three agents answered the same question. Merge them into one answer.\n\n"
                      f"The question:\n{self.task}\n\n{shown}", role="manager"))
        self.best = answer_without_notes(merge["result"] or "")
        return self.best

    # -- lead

    def clean_tasks(self, tasks) -> list:
        """Keep tasks on the run's workers and enforce the per-round limit; returns [(tool, text)]."""
        workers = self.run["workers"]
        limit = 2 * len(workers)
        good, turn = [], 0
        for t in tasks if isinstance(tasks, list) else []:
            if not isinstance(t, dict) or not isinstance(t.get("task"), str) \
                    or not t["task"].strip():
                continue
            try:
                tool = canonical_tool(t.get("tool"))
            except (ConfigError, TypeError, AttributeError):
                tool = None
            if tool not in workers:   # unknown, left off the team, or the manager itself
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
               f"Each job needs a tool and a self-contained task. Give at most "
               f"{2 * len(workers)} jobs; more are dropped. List the jobs under `new_tasks`; "
               "set `done` to false and leave `summary` and `followups` empty."
               f"\n\nThe task:\n{self.task}",
            role="manager", schema=LEAD_SCHEMA))
        structured = plan.get("structured")
        tasks = self.clean_tasks(structured.get("new_tasks") if isinstance(structured, dict)
                                 else None)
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
            if not review["followups"] and not review["new_tasks"]:
                break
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
        self.unresolved = True
        if not review["followups"] and not review["new_tasks"]:
            return f"{self.best}\nUnresolved: the manager did not accept the work and gave " \
                   "nothing more to do"
        self.out("the manager did not mark the work done; no review rounds left")
        return (f"{self.best}\nUnresolved: the manager still wanted {len(review['followups'])} "
                f"follow-ups and {len(review['new_tasks'])} new tasks when the review rounds ran out")

    @staticmethod
    def absorb(threads, owner, settled):
        """Keep each worker thread's newest, settled job."""
        for job in settled:
            threads[owner[job["id"]]] = job

    def review(self, plan_id, threads, owner) -> dict:
        shown = "\n\n".join(f"Job {j['id']} on {j['tool']} ended {j['status']}:\n{cut(j['result'], len(threads))}"
                            for j in threads.values())
        job = self.one(lambda: self.reply(
            plan_id, f"Your workers have finished. Here are the results.\n\n{shown}\n\n"
                     "Say whether the task is done and give a summary. To have a worker continue, "
                     "list a follow-up naming its job id; to assign more work, list new tasks.",
            LEAD_SCHEMA))
        r = job.get("structured")
        if not isinstance(r, dict) or not isinstance(r.get("done"), bool):
            raise _Stop("manager returned no review")
        self.best = answer_without_notes(r["summary"]) if isinstance(r.get("summary"), str) else ""
        merged = {}    # thread -> follow-up messages, in the order given
        skipped = 0
        for f in as_list(r.get("followups")):
            root = owner.get(f.get("job")) if isinstance(f, dict) and isinstance(f.get("job"), str) \
                and isinstance(f.get("message"), str) and f["message"].strip() else None
            if root is None:
                skipped += 1
            else:
                merged.setdefault(root, []).append(f["message"])
        if skipped:   # a count only: the items are untrusted model output
            self.out(f"skipped {skipped} follow-up(s) that were blank, malformed or named an "
                     "unknown job")
        cleaned = {"done": r["done"],
                   "followups": [(root, "\n\n".join(m)) for root, m in merged.items()],
                   "new_tasks": self.clean_tasks(r.get("new_tasks"))}
        said = "done" if cleaned["done"] else \
            f"{len(cleaned['followups'])} follow-ups, {len(cleaned['new_tasks'])} new tasks"
        self.out(f"{job['id']} review: {said}")
        return cleaned


def run_mode(jobs, run: dict, task: str, out=print) -> dict:
    size = len(task.encode("utf-8"))
    if size > TASK_LIMIT:
        return {"status": "stopped", "summary": "", "reason":
                f"task text is {size} bytes (limit {TASK_LIMIT}); "
                "put the details in a file and point to it"}
    engine = _Engine(jobs, run, task, out)
    flow = {"pair": engine.pair, "relay": engine.relay,
            "council": engine.council, "lead": engine.lead}[run["flow"]]
    try:
        result = {"status": "done", "summary": flow(), "reason": None}
        if engine.unresolved:
            result["unresolved"] = True
        return result
    except _Stop as e:
        reason, budget = str(e), e.budget
    except OverBudget as e:
        reason, budget = e.reason, True
    except TrioError as e:
        reason, budget = str(e), False
    result = {"status": "stopped", "summary": engine.best, "reason": reason}
    if budget:
        result["budget"] = True   # the ceiling or a job's cap stopped it
    return result
