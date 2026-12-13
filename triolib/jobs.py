"""The one gate through which jobs are started, replied to, waited on, cancelled or counted."""
import datetime
import os
import signal
import time

from . import paths, team
from .adapters import get_adapter
from .config import TIERS, TOOLS, ConfigError, canonical_tool, fmt_tokens, load_config, parse_tokens
from .context import is_runner
from .leftovers import kill_leftovers
from .runner import EXIT_GRACE_SECONDS, GRACE_SECONDS, resolve_program, spawn_runner
from .store import ACTIVE, TERMINAL, Store
from .team import MAX_BRIEF_BYTES
from .usage import Usage

MAX_PROMPT_BYTES = 100_000   # the task text
ALIVE_SECONDS = 15.0
BOARD_LINES = 20
STATUS_TASK_LIMIT = 200
ROLES = ("manager", "checker", "worker")
FOLLOW_UP = "Follow-up from the agent that briefed you:\n"
_STATUS_HIDDEN = ("prompt", "result", "structured", "schema", "session_total")


def shown_status(run: dict, jobs: list) -> str:
    """What `trio status` and the MCP status tool show: an active run with no live job is idle."""
    if run["status"] == "active" and not any(j["status"] in ACTIVE for j in jobs):
        return "idle"
    return run["status"]


def usage_period(days: int, now: "float | None" = None) -> tuple:
    """(today, the first second of the last `days` local calendar days). Raises OverflowError,
    ValueError or OSError for a range of days too large to be dates."""
    today = datetime.date.fromtimestamp(time.time() if now is None else now)
    first = today - datetime.timedelta(days=days - 1)
    return today, datetime.datetime.combine(first, datetime.time.min).timestamp()


class TrioError(Exception):
    pass


class OverBudget(TrioError):
    """A job refused for the run's budget; `reason` is the message without any hint."""

    def __init__(self, reason: str, hint: str = ""):
        super().__init__(reason + hint)
        self.reason = reason


class CeilingReached(OverBudget):
    def __init__(self, run_id, used: int, ceiling: int):
        super().__init__(f"run {run_id} is at its ceiling ({used} of {ceiling} tokens used)",
                         f"; raise it with: trio cap {run_id} <tokens>")


class BudgetReserved(OverBudget):
    """Nothing is left to hand out: the rest of the ceiling is reserved by active jobs."""


def _work_folder(cwd) -> str:
    try:
        path = os.path.abspath(cwd or os.getcwd())
    except FileNotFoundError:
        raise TrioError("the current folder no longer exists; "
                        "change folders or specify an absolute working folder") from None
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        name = os.fsencode(path).decode("utf-8", "replace")
        raise TrioError(f"cannot work in {name}: the folder's name is not valid UTF-8") from None
    if not os.path.isdir(path):
        raise TrioError(f"no such folder {path}")
    return path


class Jobs:
    def __init__(self, store=None, config=None, spawn=spawn_runner, depth=0):
        self.store = store or Store()
        self.config = config or load_config()
        self.programs = {}
        self.spawn = spawn
        self.depth = depth

    # -- counting

    def counted(self, job: dict) -> int:
        weight = self.config["weights"].get(job["tool"], 1.0)
        return round(weight * job["usage"].counted())

    def _used(self, jobs: list) -> int:
        return sum(self.counted(j) for j in jobs)

    def usage_by_day(self, days: int, now: "float | None" = None) -> list:
        """What jobs counted on each of the last `days` local calendar days, newest day first.

        A job belongs to the day it was created. A range of days too large to be dates
        raises as `usage_period` does."""
        today, start = usage_period(days, now)
        per_day = {}
        for job in self.store.jobs_created_since(start):
            day = datetime.date.fromtimestamp(job["created"])
            if day > today:
                continue
            entry = per_day.setdefault(day, {"day": day, "tools": {}, "jobs": 0,
                                             "counted": 0, "estimated": False})
            counted = self.counted(job)
            entry["tools"][job["tool"]] = entry["tools"].get(job["tool"], 0) + counted
            entry["jobs"] += 1
            entry["counted"] += counted
            entry["estimated"] = entry["estimated"] or job["usage"].estimated
        return [per_day[day] for day in sorted(per_day, reverse=True)]

    def used_today(self) -> int:
        """What `trio usage` shows for today: every job created since local midnight."""
        rows = self.usage_by_day(1)
        return rows[0]["counted"] if rows else 0

    def _check_day(self) -> None:
        """Refuse once all runs together have used `day_ceiling` today (0: no day ceiling)."""
        ceiling = self.config["day_ceiling"]
        if not ceiling:
            return
        used = self.used_today()
        if used >= ceiling:
            raise TrioError(f"today's ceiling is reached ({used} of {ceiling} tokens used today); "
                            "it resets at midnight, or raise day_ceiling in the config")

    # -- runs

    def start_run(self, mode, spend="low", cwd=None, task="", caller=None, manager=None,
                  workers=None, cap=None) -> dict:
        self._refuse_workers()
        fields = team.run_fields(self.config, mode, spend, caller=caller, manager=manager,
                                 workers=workers, cap=cap)
        cwd = _work_folder(cwd)
        for tool in team.seats(fields["flow"], fields["manager"], fields["workers"]):
            self._program(tool)
        self._check_day()
        return self.store.create_run(cwd=cwd, task=task, **fields)

    def _program(self, tool: str) -> str:
        program = self.config["tools"][tool]["bin"]
        if program not in self.programs:
            path = resolve_program(program)
            if path is None:
                raise TrioError(f"{tool} is on this team but its program '{program}' was not "
                                "found; install it or choose the team with --manager / --workers")
            self.programs[program] = path
        return self.programs[program]

    def stop_run(self, run_id) -> dict:
        run_id = self._get_run(run_id)["id"]   # from here on the stored id, never the caller's
        self.store.update_run(run_id, status="stopped")   # first, so no new job slips in
        for job in self.store.list_jobs(run_id):
            if job["status"] in ACTIVE:
                self.cancel(job["id"])
        return self.store.get_run(run_id)

    def finish_run(self, run_id) -> dict:
        run_id = self._get_run(run_id)["id"]
        self.store.update_run(run_id, status="done")
        return self.store.get_run(run_id)

    def set_cap(self, run_id, tokens: int) -> dict:
        run = self._get_run(run_id)
        run_id = run["id"]
        tokens = parse_tokens(tokens)
        if tokens < 0:
            raise TrioError(f"cap must be 0 (no ceiling) or more tokens, not {tokens}")
        fields = {"ceiling": tokens}
        if run["status"] == "stopped":
            fields["status"] = "active"
        self.store.update_run(run_id, **fields)
        return self.store.get_run(run_id)

    # -- jobs

    def start(self, run_id, tool, task, role="worker", tier=None, read_only=None,
              schema=None, board: bool = True) -> dict:
        self._refuse_workers()
        if not task.strip():
            raise TrioError("the task is empty")
        tool = canonical_tool(tool)
        if role not in ROLES:
            raise TrioError(f"unknown role '{role}'; use manager, checker or worker")
        if tier is not None and tier not in TIERS:
            raise TrioError(f"unknown tier '{tier}'; use {', '.join(TIERS)}")
        note = None

        def fields(run, cap):
            nonlocal note
            limit = run["worker_tier"] if role == "worker" else run["manager_tier"]
            chosen = tier or limit
            if TIERS.index(chosen) > TIERS.index(limit):
                note = f"tier {chosen} is above the {role} limit for run {run['id']}"
                chosen = limit
            ro = bool(read_only) if role == "worker" else True
            shown = self.store.messages(run["id"], limit=BOARD_LINES) if board else None
            total = self.store.message_count(run["id"]) if shown else 0
            return dict(tool=tool, role=role, tier=chosen, read_only=ro, schema=schema,
                        prompt=team.brief(run, role, task, cap, shown, read_only=ro, board_total=total,
                                          tool_note=get_adapter(tool).read_only_note,
                                          structured=schema is not None))

        job = self._launch(run_id, task, fields)
        if note:
            job["note"] = f"{note}; " + job.get("note", f"using {job['tier']}")
        return job

    def reply(self, job_id, message, schema=None) -> dict:
        self._refuse_workers()
        if not message.strip():
            raise TrioError("the message is empty")
        named = self._get_job(job_id)
        last = named

        def check():
            nonlocal last
            last = self._newest_in_session(named)
            if last["status"] in ACTIVE:
                raise TrioError(f"job {last['id']} is still {last['status']}; wait for it first")
            if not last["session_id"]:
                raise TrioError(f"job {last['id']} has no session to continue")

        def fields(run, cap):
            # It starts with the session's total so far: a reply that never reports one of its
            # own (cancelled, failed, swept) still hands the right base to the next reply.
            return dict(tool=last["tool"], role=last["role"], tier=last["tier"],
                        read_only=last["read_only"], session_id=last["session_id"],
                        session_total=last["session_total"],
                        parent=last["id"], schema=schema, prompt=FOLLOW_UP + message)

        return self._launch(named["run_id"], message, fields, check)

    def _newest_in_session(self, job: dict) -> dict:
        if not job["session_id"]:
            return self.store.get_job(job["id"])
        same = [j for j in self.store.list_jobs(job["run_id"])
                if j["tool"] == job["tool"] and j["session_id"] == job["session_id"]]
        return same[-1]

    def _launch(self, run_id, text, fields, check=None) -> dict:
        """Admit a job against the run's limits, insert it, then start its runner."""
        with self.store.transaction():
            if check:
                check()
            run, cap = self._admit(run_id, text)
            built = fields(run, cap)
            requested = built["tier"]
            built["tier"] = team.tool_tier(built["tool"], requested)
            # A command-line argument cannot hold NUL: one in a task, an answer or a note
            # would make the job unstartable.
            built["prompt"] = built["prompt"].replace("\x00", "")
            size = len(built["prompt"].encode("utf-8"))
            if size > MAX_BRIEF_BYTES:
                raise TrioError(f"the brief for this job would be {size} bytes "
                                f"(limit {MAX_BRIEF_BYTES} bytes). "
                                "Move task details into a file and point to it.")
            program = self._program(built["tool"])
            job = self.store.create_job(run_id=run["id"], cap=cap, status="queued", **built)
        try:
            pid = self.spawn(job["id"], program, depth=self.depth)
        except OSError as e:
            self.store.update_job(job["id"], status="failed", finished=time.time(),
                                  error=f"cannot start runner: {e.strerror or e}")
            raise TrioError(f"cannot start a runner for job {job['id']}: {e.strerror or e}")
        self.store.update_job(job["id"], pid=pid)
        job = self.store.get_job(job["id"])
        if requested != job["tier"]:
            job["note"] = f"tier {requested} is above the {job['tool']} limit; using {job['tier']}"
        return job

    def _admit(self, run_id, text) -> tuple:
        """Checks 2-5 of the refusal order, the day ceiling after the task size; returns the
        run and the new job's cap."""
        run = self._get_run(run_id)
        run_id = run["id"]
        if run["status"] != "active":
            raise TrioError(f"run {run_id} is {run['status']}")
        size = len(text.encode("utf-8"))
        if size > MAX_PROMPT_BYTES:
            raise TrioError(f"task text is {size} bytes (limit {MAX_PROMPT_BYTES}); "
                            "put the details in a file and point to it")
        self._check_day()
        jobs = self.store.list_jobs(run_id)
        used, ceiling = self._used(jobs), run["ceiling"]
        if ceiling and used >= ceiling:
            raise CeilingReached(run_id, used, ceiling)
        active = sum(1 for j in jobs if j["status"] in ACTIVE)
        if active >= run["parallel"]:
            raise TrioError(f"run {run_id} already has {active} jobs running "
                            f"(limit {run['parallel']}); wait for one to finish")
        if not ceiling:
            return run, 0
        # A job still queued or running may yet spend up to its cap: that part is not free.
        reserved = sum(max(self.counted(j), j["cap"] or 0) if j["status"] in ACTIVE
                       else self.counted(j) for j in jobs)
        left = ceiling - reserved
        if left <= 0:
            raise BudgetReserved(f"run {run_id} has no budget left to hand out: the rest of its "
                                 "ceiling is reserved by jobs still running; wait for one to finish")
        return run, max(1, min(int(ceiling * self.config["job_share"]), left))

    def wait(self, job_ids: list, timeout: "float | None" = None) -> list:
        job_ids = [self._get_job(job_id)["id"] for job_id in job_ids]
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            jobs = [self.store.get_job(j) for j in job_ids]
            self._sweep(jobs)
            jobs = [self.store.get_job(j) for j in job_ids]
            if all(j["status"] in TERMINAL for j in jobs):
                return jobs
            pause = self.config["poll_seconds"]
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    return jobs
                pause = min(pause, left)
            time.sleep(pause)

    def _recent_heartbeat(self, job: dict) -> bool:
        now = time.time()
        start = job["started"]
        if not isinstance(start, (int, float)):
            start = job["created"]
            if not isinstance(start, (int, float)):
                return False
        minutes = self.config["job_timeout_minutes"]
        try:
            if paths.config_path().exists():
                minutes = max(minutes, load_config()["job_timeout_minutes"])
        except (ConfigError, OSError):
            pass   # keep the loaded limit
        # Allow a further minute for startup and writing the final job record.
        limit = minutes * 60 + GRACE_SECONDS + EXIT_GRACE_SECONDS + 60
        if now - start > limit:
            return False   # even a leftover tool could keep touching the file
        try:
            last = paths.alive_path(job["id"]).stat().st_mtime
        except (OSError, paths.StateError):
            last = start
        return -2 <= now - last < ALIVE_SECONDS

    def cancel(self, job_id) -> dict:
        job_id = self._get_job(job_id)["id"]   # the runner's command line holds the stored id
        with self.store.transaction():   # a runner cannot claim the job meanwhile
            job = self.store.get_job(job_id)
            if job["status"] in TERMINAL:
                return job
            cleanup = job["status"] == "queued" or not is_runner(job["pid"], job_id)
            if cleanup and job["status"] == "running" and self._recent_heartbeat(job):
                # The pid may belong to a stranger in this namespace. Let the runner
                # stop its own tool and book the usage before settling the job.
                try:
                    paths.cancel_path(job_id).touch()
                except (OSError, paths.StateError):
                    pass   # no writable logs folder, keep the startup grace
                return job
            if cleanup:
                # A queued job's runner sees the change and never claims it.
                self.store.update_job(job_id, status="cancelled", finished=time.time())
        if cleanup:
            paths.clear_runner_files(job_id)
            kill_leftovers(job_id, self.store.path.parent.resolve())
            return self.store.get_job(job_id)
        try:
            os.kill(job["pid"], signal.SIGTERM)   # the runner marks the job cancelled
        except ProcessLookupError:   # it ended between the check and the signal
            self._sweep([job])
        return self.store.get_job(job_id)

    def _sweep(self, jobs: list) -> None:
        """Mark active jobs whose runner is gone as failed."""
        for job in jobs:
            if job["status"] not in ACTIVE or job["pid"] is None:
                continue
            if is_runner(job["pid"], job["id"]):
                continue
            with self.store.transaction():   # the runner may have finished meanwhile
                fresh = self.store.get_job(job["id"])
                if fresh["status"] not in ACTIVE or fresh["pid"] != job["pid"]:
                    continue
                if self._recent_heartbeat(fresh):
                    continue
                self.store.update_job(job["id"], status="failed", finished=time.time(),
                                      error="runner exited unexpectedly")
            paths.clear_runner_files(job["id"])
            kill_leftovers(job["id"], self.store.path.parent.resolve())

    # -- status

    def status(self, run_id=None) -> dict:
        runs = [self._get_run(run_id)] if run_id is not None else self.store.list_runs(5)
        return {"runs": [self._run_status(run) for run in runs]}

    def _run_status(self, run: dict) -> dict:
        self._sweep(self.store.list_jobs(run["id"]))
        jobs = self.store.list_jobs(run["id"])
        used = self._used(jobs)
        by_tool = {}
        for tool in TOOLS:
            mine = [j for j in jobs if j["tool"] == tool]
            if not mine:
                continue
            total = sum((j["usage"] for j in mine), Usage())
            by_tool[tool] = {"fresh": total.fresh, "cached": total.cached,
                             "output": total.output, "counted": self._used(mine),
                             "estimated": total.estimated}
        entries = []
        for job in jobs:
            entry = {k: v for k, v in job.items() if k not in _STATUS_HIDDEN}
            entry["usage"] = job["usage"].to_dict()
            entry["counted"] = self.counted(job)
            entries.append(entry)
        remaining = max(0, run["ceiling"] - used) if run["ceiling"] else None
        run = dict(run, status=shown_status(run, jobs))
        if len(run["task"]) > STATUS_TASK_LIMIT:
            marker = "… (truncated)"
            run["task"] = run["task"][:STATUS_TASK_LIMIT - len(marker)] + marker
        return dict(run, used=used, remaining=remaining, by_tool=by_tool, jobs=entries)

    # -- helpers

    def _refuse_workers(self) -> None:
        if self.depth >= self.config["max_depth"]:
            raise TrioError(f"this agent is a trio worker (depth {self.depth}); "
                            "workers cannot start jobs or teams")

    def _get_run(self, run_id) -> dict:
        run = self.store.get_run(run_id)
        if run is None:
            raise TrioError(f"no such run {run_id}")
        return run

    def _get_job(self, job_id) -> dict:
        job = self.store.get_job(job_id)
        if job is None:
            raise TrioError(f"no such job {job_id}")
        return job


def usage_line(run_status: dict) -> str:
    line = f"used {fmt_tokens(run_status['used'])}"
    if run_status.get("ceiling"):
        line += f" of {fmt_tokens(run_status['ceiling'])}"
    by_tool = run_status.get("by_tool", {})
    parts = [f"{tool} {fmt_tokens(by_tool[tool]['counted'])}"
             for tool in TOOLS if by_tool.get(tool, {}).get("counted")]
    if parts:
        line += f" ({' · '.join(parts)})"
    if any(t.get("estimated") for t in by_tool.values()):
        line += " ~estimated"
    return line
