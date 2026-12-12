"""One delegated job: start the tool headless, meter it, enforce its limits, record the result.

`run_job` is the body and is safe to call in-process. `python3 -m triolib.runner <job_id>`
is the detached process `spawn_runner` starts; it turns SIGTERM into a cancel request.
"""
import json
import os
import re
import selectors
import signal
import string
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

from . import paths
from .adapters import JobSpec, ParseState, get_adapter
from .config import load_config, skills_for
from .store import Store
from .usage import Usage

NOTES_MARKER = "NOTES FOR TEAMMATES:"
GRACE_SECONDS = 5.0   # SIGTERM to SIGKILL when stopping a tool
EXIT_GRACE_SECONDS = 10.0   # after its final event, how long the tool has to exit by itself
TICK_SECONDS = 0.05   # how often limits are checked while the tool is quiet
DRAIN_SECONDS = 1.0   # after the tool exits, how long to keep reading output still in the pipe
ASK_AGAIN = ("Your last tool call was refused ({actions}): a headless job cannot be asked to "
             "approve it. Do not try it again. Give your final answer now from what you have "
             "already done and read, and say plainly what you could not do.")


NOTES_LIMIT = 1000
_NO_NOTES = {"", "none", "n/a", "na", "nothing", "no notes"}
_NOTE_TRIM = string.whitespace + ".!*_\"'`"
_SAYS_NONE = re.compile(r"(none|nothing)\.\s")   # "None. This job only asked for one word."
# A notes section starts at a line that, after whitespace and markdown heading marks, opens
# with the marker; the marker anywhere else in a line is ordinary text.
_NOTES_LINE = re.compile(r"^(?:[^\S\n]|[#*_>])*" + re.escape(NOTES_MARKER), re.MULTILINE)


def _last_notes_line(text: str) -> "re.Match | None":
    found = None
    for found in _NOTES_LINE.finditer(text):
        pass
    return found


def notes_from(text: str) -> str:
    """The notes after the last marker, or "" when there are none or they say nothing."""
    marker = _last_notes_line(text)
    if marker is None:
        return ""
    notes = text[marker.end():].lstrip(string.whitespace + "*_").strip()
    said = notes.strip(_NOTE_TRIM).lower()
    if said in _NO_NOTES or _SAYS_NONE.match(said):
        return ""
    return notes if len(notes) <= NOTES_LIMIT else notes[:NOTES_LIMIT] + " …"


def answer_without_notes(text: str) -> str:
    """The answer before the last notes section; the whole text when there is none."""
    marker = _last_notes_line(text)
    return text if marker is None else text[:marker.start()].rstrip()


def pid_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[-1].split()[0] not in ("Z", "X")


OWN_PYTHONPATH = "TRIO_OWN_PYTHONPATH"   # the person's PYTHONPATH (JSON; null when unset)


def claimed_depth(environ) -> int:
    """The worker depth the environment claims; 0 when it claims none or nonsense."""
    try:
        return int(environ["TRIO_DEPTH"])
    except (KeyError, ValueError):
        return 0


def timeout_reason(minutes) -> str:
    shown = int(minutes) if float(minutes).is_integer() else minutes
    return f"no answer within {shown} minutes"


def spawn_runner(job_id: str) -> int:
    env = dict(os.environ)
    package_parent = str(Path(__file__).resolve().parent.parent)
    env[OWN_PYTHONPATH] = json.dumps(env.get("PYTHONPATH"))
    env["PYTHONPATH"] = package_parent   # trio's own processes ignore the person's value
    # -P: never import from the folder the runner is started in, which a worker may write to.
    proc = subprocess.Popen([sys.executable, "-P", "-m", "triolib.runner", str(job_id)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True, env=env)
    threading.Thread(target=proc.wait, daemon=True).start()   # reap: no zombie in the caller
    # Do not hand out the pid until it is identifiable as this job's runner: a caller that
    # checks it at once would otherwise see an empty command line and think it dead.
    from . import context   # function-level: context imports this module
    context.wait_for_cmdline(proc.pid, [context.RUNNER_MODULE, str(job_id)])
    return proc.pid


def run_job(job_id: str, cancel: "threading.Event | None" = None) -> str:
    """Run one job to a terminal status and return it. Setting `cancel` stops the tool."""
    store = Store()
    try:
        with store.transaction():   # claim the job atomically: a second runner sees it taken
            job = store.get_job(job_id)
            if job is None:
                raise LookupError(f"unknown job {job_id!r}")
            if job["status"] != "queued":
                return job["status"]   # already running or ended: never revive it
            store.update_job(job["id"], status="running", pid=os.getpid(), started=time.time())
        try:
            return _Job(store, job, cancel or threading.Event()).run()
        except Exception as e:
            store.update_job(job["id"], status="failed", error=f"runner error: {e}",
                             finished=time.time())
            return "failed"
    finally:
        store.close()


class _NotStarted(Exception):
    """The tool could not be started; the message says why."""


class _Job:
    def __init__(self, store: Store, job: dict, cancel: threading.Event):
        self.store, self.job, self.cancel = store, job, cancel
        self.id, self.tool = job["id"], job["tool"]
        self.adapter = get_adapter(self.tool)
        self.state = ParseState()
        self.usage = Usage()
        self.before = Usage()   # what the job's earlier turn reported, if it had one
        self.refusal = ""   # the actions refused on the first turn, once the job asked again
        self.base = Usage()   # what a resumed cumulative session had already counted
        self.saved_total = None   # the session total last written with the usage
        if self.adapter.cumulative and job["parent"]:
            parent = store.get_job(job["parent"])
            self.base = (parent and parent["session_total"]) or Usage()

    def run(self) -> str:
        cfg = load_config()
        tool_cfg = cfg["tools"][self.tool]
        self.weight = cfg["weights"].get(self.tool, 1.0)
        self.deadline = time.monotonic() + cfg["job_timeout_minutes"] * 60
        run = self.store.get_run(self.job["run_id"])
        self.cwd = run["cwd"]
        self.bin = tool_cfg["bin"]

        spec = JobSpec(prompt=self.job["prompt"], tier=self.job["tier"],
                       read_only=self.job["read_only"], session_id=self.job["session_id"],
                       schema=self.job["schema"],
                       skills=skills_for(cfg, run["spend"]),
                       model=tool_cfg.get("models", {}).get(self.job["tier"]))
        if spec.schema is not None:
            schema_file = paths.schema_path(self.id)
            schema_file.write_text(json.dumps(spec.schema))
            spec.schema_file = str(schema_file)

        self.env = tool_environment(os.environ, TRIO_RUN=self.job["run_id"], TRIO_JOB=self.id,
                                    TRIO_DEPTH=str(claimed_depth(os.environ) + 1))
        self.err_file = paths.err_path(self.id)
        try:
            stopped = self.turn(spec, "wb")
        except _NotStarted as e:
            return self.finish("failed", str(e), ran=False)
        if not stopped and self.refused():
            # A refused call ended the turn with no answer: ask once more on the same session,
            # unless the job has already been cancelled or run out of time or budget.
            stopped = self.stop_reason() or ("stopped_over_cap" if self.over_cap() else None)
            if not stopped:
                try:
                    stopped = self.ask_again(spec)
                except _NotStarted as e:
                    return self.finish("failed", str(e))
        if stopped:
            return self.finish(stopped, self.stop_text(stopped, cfg["job_timeout_minutes"]))
        return self.finish(*self.outcome(self.returncode, self.err_file))

    def stop_text(self, stopped: str, minutes) -> str:
        """The reason stored with a stop."""
        if stopped == "timed_out":
            return timeout_reason(minutes)
        if stopped == "stopped_over_cap":
            return f"stopped over its cap of {self.job['cap']} tokens"
        return stopped

    def turn(self, spec: JobSpec, err_mode: str) -> "str | None":
        """Start the tool once and pump it to its end; a stop status if cancel or a limit ended it."""
        try:
            with open(self.err_file, err_mode) as err:
                proc = subprocess.Popen(self.adapter.command(self.bin, spec), cwd=self.cwd,
                                        env=self.env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=err,
                                        start_new_session=True)
        except FileNotFoundError as e:
            where = f"working folder '{self.cwd}' " if e.filename == self.cwd else ""
            raise _NotStarted(f"cannot run '{self.bin}': {where}not found")
        except OSError as e:
            raise _NotStarted(f"cannot run '{self.bin}': {e.strerror}")
        self.lingered = False
        try:
            stopped = self.pump(proc)
        finally:
            if proc.poll() is None:   # an exception escaped the pump: never leave the tool behind
                stop_tool(proc)
            proc.stdout.close()   # safe: nothing else reads it, and close never waits for the writer
        # A tool stopped for lingering after its final answer is judged by that answer.
        self.returncode = 0 if self.lingered else proc.returncode
        return stopped

    def refused(self) -> bool:
        """Whether a refused tool call cost this turn its answer on a session that can go on."""
        s = self.state
        return bool(s.denied and not s.text.strip() and s.session_id)

    def ask_again(self, spec: JobSpec) -> "str | None":
        """The job's one extra turn: ask the same session for an answer without the refused call."""
        actions = ", ".join(self.state.denied).replace("\x00", "")   # it goes on a command line
        with open(paths.log_path(self.id), "a") as log:
            log.write(f"trio: tool call refused ({actions}); asking once more for an answer\n")
        session_id = self.state.session_id
        self.refusal = actions
        self.before = self.total()
        self.state = ParseState(session_id=session_id)
        return self.turn(replace(spec, session_id=session_id,
                                 prompt=ASK_AGAIN.format(actions=actions)), "ab")

    def pump(self, proc) -> "str | None":
        """Feed output until the tool exits; a stop status if a limit or cancel ended it.

        Reads the raw pipe on this thread with a timeout, so nothing ever blocks on it:
        a detached grandchild may hold stdout open long after the tool itself is gone.
        """
        fd = proc.stdout.fileno()
        pending, eof, exited, answered = b"", False, None, None
        with selectors.DefaultSelector() as sel, open(paths.log_path(self.id), "a") as log:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                reason = self.stop_reason()
                if reason:
                    if proc.returncode is None:   # already reaped: its pid may be reused
                        stop_tool(proc)
                    return reason
                if proc.poll() is not None:
                    exited = exited or time.monotonic()
                    if eof or time.monotonic() - exited > DRAIN_SECONDS:
                        break
                elif self.state.finished:
                    answered = answered or time.monotonic()
                    if time.monotonic() - answered > EXIT_GRACE_SECONDS:
                        stop_tool(proc)   # it gave its final answer but does not exit
                        self.lingered = True
                        continue
                if eof:
                    time.sleep(TICK_SECONDS)
                    continue
                if not sel.select(TICK_SECONDS):
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    eof = True
                    sel.unregister(fd)
                    continue
                *lines, pending = (pending + chunk).split(b"\n")
                for line in lines:
                    self.take(line, log)
            if pending:
                self.take(pending, log)
        return None

    def take(self, raw: bytes, log) -> None:
        line = raw.decode("utf-8", errors="replace")
        log.write(line + "\n")
        log.flush()
        self.adapter.feed(self.state, line)
        self.save_usage()

    def stop_reason(self) -> "str | None":
        if self.cancel.is_set():
            return "cancelled"
        if time.monotonic() > self.deadline:
            return "timed_out"
        if not self.state.finished and self.over_cap():
            return "stopped_over_cap"
        return None

    def over_cap(self) -> bool:
        cap = self.job["cap"] or 0
        return cap > 0 and round(self.weight * self.usage.counted()) > cap

    def total(self) -> Usage:
        """What the tool has reported for this job's turns so far, as the tool counts it."""
        if self.adapter.cumulative:   # each turn reports the session's running total
            return self.state.usage if self.state.usage != Usage() else self.before
        return self.before + self.state.usage

    def session_total(self) -> Usage:
        """The session's running total after this job's turns: what the tool reports, never
        below what the session had counted before (a missing or negative count reads as 0)."""
        return self.total().at_least(self.base)

    def save_usage(self) -> None:
        total = self.total()
        if not self.adapter.cumulative:
            if total != self.usage:
                self.usage = total
                self.store.update_job(self.id, usage=total)
            return
        if total == Usage():
            return   # nothing reported yet: the row keeps the session total it started with
        # The job's share and the session's running total are written together: a runner
        # that fails or dies after this still hands the right base to the next reply.
        usage, total = total.minus(self.base), self.session_total()
        if (usage, total) != (self.usage, self.saved_total):
            self.usage, self.saved_total = usage, total
            self.store.update_job(self.id, usage=usage, session_total=total)

    def outcome(self, returncode: int, err_file: Path) -> "tuple[str, str]":
        if returncode == 0 and not self.state.error and self.state.text.strip():
            return "done", ""
        refused = self.refusal or ", ".join(self.state.denied)
        if refused and not self.state.text.strip():   # never the tool's stderr: it suggests a bypass
            return "failed", (f"{self.tool} was refused permission for {refused} and gave no "
                              "answer (a headless job cannot approve it)")
        stderr = err_file.read_text(errors="replace").strip()
        if self.state.error:
            return "failed", self.state.error
        if stderr:
            return "failed", stderr[-500:]
        if returncode != 0:
            return "failed", f"exit code {returncode}"
        return "failed", "no answer in output"

    def finish(self, status: str, error: str = "", ran: bool = True) -> str:
        text = self.state.text
        usage = self.usage
        if ran and usage.counted() == 0:
            usage = Usage(len(self.job["prompt"]) // 4, usage.cached, len(text) // 4, True)
        fields = dict(status=status, error=error, result=text, usage=usage,
                      structured=self.state.structured,
                      session_id=self.state.session_id or self.job["session_id"],
                      finished=time.time())
        if self.adapter.cumulative:
            # A turn that reported nothing, or never ran, leaves the session's total where it was.
            ended_with = self.session_total() if ran and self.total() != Usage() else self.base
            fields["session_total"] = ended_with
        notes = "" if self.job["schema"] is not None else notes_from(text)
        if notes:
            self.store.post(self.job["run_id"], f"{self.tool}:{self.id}", notes)
        self.store.update_job(self.id, **fields)
        return status


def tool_environment(environ, **extra) -> dict:
    """The tool's environment: the person's own, without the module path trio added for itself."""
    env = dict(environ, **extra)
    if OWN_PYTHONPATH in env:
        own = json.loads(env.pop(OWN_PYTHONPATH))
        if own is None:
            env.pop("PYTHONPATH", None)
        else:
            env["PYTHONPATH"] = own
    return env


def stop_tool(proc: subprocess.Popen) -> None:
    """SIGTERM the tool's process group, then SIGKILL the group, then reap the tool.

    The SIGKILL comes once the tool has exited or the grace period is over, and always:
    a member of the group that ignored SIGTERM must not outlive the tool. The tool is
    reaped only after it, so its pid (the group's id) cannot have been reused meanwhile.
    """
    _signal_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + GRACE_SECONDS
    while not _exited(proc) and time.monotonic() < deadline:
        time.sleep(TICK_SECONDS)
    _signal_group(proc, signal.SIGKILL)
    proc.wait()


def _exited(proc: subprocess.Popen) -> bool:
    """Whether the tool has exited, without reaping it."""
    if proc.returncode is not None:
        return True
    try:
        return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def main(argv: "list[str] | None" = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python3 -m triolib.runner <job_id>", file=sys.stderr)
        return 2
    cancel = threading.Event()
    signal.signal(signal.SIGTERM, lambda signum, frame: cancel.set())
    try:
        run_job(argv[0], cancel)
    except LookupError as e:
        print(f"trio runner: {e.args[0]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
