"""One delegated job: start the tool headless, meter it, enforce its limits, record the result.

`run_job` is the body and is safe to call in-process. An isolated interpreter
is the detached process `spawn_runner` starts; it turns SIGTERM, SIGHUP, SIGINT and SIGQUIT
into a cancel request, and its tool gets SIGTERM if the runner itself dies.
"""
import json
import math
import os
import re
import selectors
import shutil
import signal
import string
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

try:
    import ctypes
except ImportError:   # a Python built without it: the job runs without the parent-death signal
    ctypes = None

from . import paths
from .adapters import JobSpec, ParseState, get_adapter
from .adapters.base import without_lone_surrogates
from .answer_format import extract_object, format_problem
from .config import load_config, skills_for
from .leftovers import kill_leftovers
from .store import Store
from .usage import Usage

ERROR_LIMIT = 500
NOTES_MARKER = "NOTES FOR TEAMMATES:"
GRACE_SECONDS = 5.0   # SIGTERM to SIGKILL when stopping a tool
EXIT_GRACE_SECONDS = 10.0   # after its final event, how long the tool has to exit by itself
TICK_SECONDS = 0.05   # how often limits are checked while the tool is quiet
MAX_LINE_BYTES = 16 * 1024 * 1024
DRAIN_SECONDS = 1.0   # after the tool exits, how long to keep reading output still in the pipe
SETTLED_CHECK_SECONDS = 1.0   # how often the runner re-reads its own row while the tool runs
ASK_AGAIN = ("Your last tool call was refused ({actions}): a headless job cannot be asked to "
             "approve it. Do not try it again. Give your final answer now from what you have "
             "already done and read, and say plainly what you could not do.")
FORMAT_RETRY = ("Your last message was not the JSON object asked for ({problem}). "
                "Reply again with only the JSON object: no code fence and no other text.")
FORMAT_LOG = "trio: the answer was not the JSON object asked for ({problem})"


PR_SET_PDEATHSIG = 1
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT)


def _libc():
    """The C library through ctypes, or None when ctypes or it is not there."""
    if ctypes is None:
        return None
    try:
        return ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None


def _load_prctl():
    """libc's prctl, or None when ctypes or prctl is not there."""
    prctl = getattr(_libc(), "prctl", None)
    if prctl is None:
        return None
    prctl.restype = ctypes.c_int
    prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    return prctl


def _load_signal():
    """libc's `signal`, or None. In the forked child about to exec the tool it puts SIGTERM
    back to its default: the child inherits the runner's handler, which only sets a flag, so a
    parent-death signal arriving before exec would be swallowed and the tool would run on.
    Python's own `signal.signal` refuses outside the main thread (a test runs jobs in threads),
    and it is looked up here, before the fork, never in the child."""
    set_handler = getattr(_libc(), "signal", None)
    if set_handler is not None:
        set_handler.restype = ctypes.c_void_p
        set_handler.argtypes = [ctypes.c_int, ctypes.c_void_p]
    return set_handler


def _die_with(parent: int, prctl):
    """A preexec_fn: the tool gets SIGTERM when the runner dies, even by SIGKILL."""
    set_handler = _load_signal()

    def preexec():
        if set_handler is not None:
            set_handler(signal.SIGTERM, signal.SIG_DFL)
        if prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0) == 0 and os.getppid() != parent:
            os._exit(128 + signal.SIGTERM)   # the runner died before the call took hold
    return preexec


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


def short_error(text: str, *, tail=False) -> str:
    text = " ".join(text.splitlines())
    if len(text) <= ERROR_LIMIT:
        return text
    marker = "… (truncated)"
    keep = ERROR_LIMIT - len(marker)
    return marker + text[-keep:] if tail else text[:keep] + marker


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


RUNNER_MODULE = "triolib.runner"
BOOTSTRAP = ("import sys, runpy; sys.path.insert(0, sys.argv.pop(1)); "
             "sys.argv.pop(0); runpy.run_module(sys.argv[0], run_name='__main__')")


def runner_command(job_id: str, package_parent: Path) -> list[str]:
    return [sys.executable, "-I", "-c", BOOTSTRAP, str(package_parent), RUNNER_MODULE, job_id]


def claimed_depth(environ) -> int:
    """The worker depth the environment claims; 0 when it claims none or nonsense."""
    try:
        return int(environ["TRIO_DEPTH"])
    except (KeyError, ValueError):
        return 0


def timeout_reason(minutes) -> str:
    shown = int(minutes) if float(minutes).is_integer() else minutes
    return f"no answer within {shown} minutes"


def resolve_program(program: str) -> "str | None":
    if os.path.dirname(program):
        return shutil.which(os.path.abspath(program))
    # A relative entry would be searched from the tool's writable working folder.
    search = os.pathsep.join(d for d in os.get_exec_path() if os.path.isabs(d))
    return shutil.which(program, path=search)


def spawn_runner(job_id: str, program: str = "", *, depth: int) -> int:
    command = runner_command(str(job_id), Path(__file__).resolve().parent.parent)
    depth = max(depth, claimed_depth(os.environ))
    env = dict(os.environ, TRIO_PROGRAM=program, TRIO_DEPTH=str(depth))
    env.pop("TRIO_JOB", None)   # the parent must not reap this runner as a leftover
    env.pop("TRIO_OWN_PYTHONPATH", None)
    if "TRIO_HOME" in env:
        env["TRIO_HOME"] = str(paths.state_home())
    proc = subprocess.Popen(command, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    threading.Thread(target=proc.wait, daemon=True).start()   # reap: no zombie in the caller
    # Do not hand out the pid until it is identifiable as this job's runner: a caller that
    # checks it at once would otherwise see an empty command line and think it dead.
    from . import context   # function-level: context imports this module
    context.wait_for_cmdline(proc.pid, [RUNNER_MODULE, str(job_id)])
    return proc.pid


def run_job(job_id: str, cancel: "threading.Event | None" = None, program: str = "") -> str:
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
            worker = _Job(store, job, cancel or threading.Event(), program)
            worker.alive.touch()
            return worker.run()
        except Exception as e:
            try:
                kill_leftovers(job["id"], store.path.parent.resolve())
            except Exception:   # preserve the original error and settle the job
                pass
            with store.transaction():   # never over an end state something else wrote
                now = store.get_job(job["id"])
                if now["status"] != "running":
                    return now["status"]
                store.update_job(job["id"], status="failed", error=f"runner error: {e}",
                                 finished=time.time())
            return "failed"
        finally:
            paths.clear_runner_files(job["id"])
    finally:
        store.close()


class _NotStarted(Exception):
    """The tool could not be started; the message says why."""


class _Job:
    def __init__(self, store: Store, job: dict, cancel: threading.Event, program: str = ""):
        self.bin = program
        self.store, self.job, self.cancel = store, job, cancel
        self.id, self.tool = job["id"], job["tool"]
        self.adapter = get_adapter(self.tool)
        self.state = ParseState()
        self.usage = Usage()
        self.before = Usage()   # what the job's earlier turn reported, if it had one
        self.refusal = ""   # the actions refused on the first turn, once the job asked again
        self.base = Usage()   # what a resumed cumulative session had already counted
        self.saved_total = None   # the session total last written with the usage
        self.saved_session = None   # the session id written with it
        self.reported = False   # whether any turn's tool reported usage, even all zeros
        self.alive = paths.alive_path(self.id)
        self.cancel_file = paths.cancel_path(self.id)
        self.next_check = 0.0   # when to re-read the job's own row next (monotonic)
        self.settled = None   # the end state something else gave the job while it ran
        if self.adapter.cumulative and job["parent"]:
            # The parent's latest total, while it is on the session this job resumes; once it
            # has moved to another session, the total this job was given when it was queued.
            parent = store.get_job(job["parent"])
            same = parent and parent["session_id"] == job["session_id"]
            self.base = (parent["session_total"] if same else job["session_total"]) or Usage()

    def run(self) -> str:
        cfg = load_config()
        tool_cfg = cfg["tools"][self.tool]
        self.weight = cfg["weights"].get(self.tool, 1.0)
        self.deadline = time.monotonic() + cfg["job_timeout_minutes"] * 60
        run = self.store.get_run(self.job["run_id"])
        self.cwd = run["cwd"]
        if not os.path.isabs(self.bin):
            self.bin = resolve_program(tool_cfg["bin"])

        spec = JobSpec(prompt=self.job["prompt"], tier=self.job["tier"],
                       read_only=self.job["read_only"], session_id=self.job["session_id"],
                       schema=self.job["schema"],
                       skills=skills_for(cfg, run["spend"]),
                       model=tool_cfg.get("models", {}).get(self.job["tier"]))

        self.env = dict({**os.environ, **self.adapter.env},
                        TRIO_RUN=self.job["run_id"], TRIO_JOB=self.id,
                        TRIO_HOME=str(self.store.path.parent.resolve()),
                        TRIO_DEPTH=str(claimed_depth(os.environ) + 1))
        self.env.pop("TRIO_PROGRAM", None)
        saved = self.env.pop("TRIO_OWN_PYTHONPATH", None)
        if saved is not None:
            # Older launchers put trio on PYTHONPATH and saved the original as JSON.
            if saved == "null" or saved.startswith('"'):
                saved = json.loads(saved)
            if saved:
                self.env["PYTHONPATH"] = saved
            else:
                self.env.pop("PYTHONPATH", None)
        if not self.bin:
            return self.finish("failed", f"cannot run '{tool_cfg['bin']}': not found", ran=False)
        self.err_file = paths.err_path(self.id)
        prctl = _load_prctl()
        self.preexec = _die_with(os.getpid(), prctl) if prctl else None
        try:
            stopped = self.turn(spec, "wb")
        except _NotStarted as e:
            return self.finish("failed", str(e), ran=False)
        problem = None if stopped else self.check_answer(spec)
        if not stopped and (self.refused() or (problem and self.state.session_id)):
            # A refusal and a bad answer share the job's one extra turn.
            self.next_check = 0.0   # check for settlement immediately before retrying
            stopped = self.stop_reason() or ("stopped_over_cap" if self.over_cap() else None)
            if not stopped:
                try:
                    stopped = self.ask_again(spec, problem)
                except _NotStarted as e:
                    return self.finish("failed", str(e))
                problem = None if stopped else self.check_answer(spec)
        if problem and not stopped:
            with open(paths.log_path(self.id), "a") as log:
                log.write(FORMAT_LOG.format(problem=problem) + "\n")
        if stopped:
            return self.finish(stopped, self.stop_text(stopped, cfg["job_timeout_minutes"]),
                               stopped=True)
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
                                        start_new_session=True, preexec_fn=self.preexec)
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

    def check_answer(self, spec: JobSpec) -> "str | None":
        if not self.adapter.prompt_format or spec.schema is None:
            return None
        state = self.state
        state.structured = None
        if self.returncode or state.error or not state.text.strip():
            return None
        obj = extract_object(state.text)
        if obj is None:
            return "no JSON object found"
        obj = without_lone_surrogates(obj)
        problem = format_problem(obj, spec.schema)
        if not problem:
            state.structured = obj
        return problem

    def ask_again(self, spec: JobSpec, problem: "str | None") -> "str | None":
        """Resume once, keeping the job's schema, deadline and usage accounting."""
        if problem:
            prompt = FORMAT_RETRY.format(problem=problem)
            message = FORMAT_LOG.format(problem=problem) + "; asking once more"
        else:
            actions = ", ".join(self.state.denied).replace("\x00", "")
            self.refusal = actions
            prompt = ASK_AGAIN.format(actions=actions)
            message = f"trio: tool call refused ({actions}); asking once more for an answer"
        with open(paths.log_path(self.id), "a") as log:
            log.write(message + "\n")
        session_id = self.state.session_id
        self.before = self.total()
        self.state = ParseState(session_id=session_id)
        return self.turn(replace(spec, session_id=session_id, prompt=prompt), "ab")

    def pump(self, proc) -> "str | None":
        """Feed output until the tool exits; a stop status if a limit or cancel ended it.

        Reads the raw pipe on this thread with a timeout, so nothing ever blocks on it:
        a detached grandchild may hold stdout open long after the tool itself is gone.
        """
        fd = proc.stdout.fileno()
        eof, exited, answered = False, None, None
        pending, size = [], 0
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
                parts = chunk.split(b"\n")
                for i, part in enumerate(parts):
                    if size <= MAX_LINE_BYTES:
                        size += len(part)
                        if size > MAX_LINE_BYTES:
                            pending.clear()
                            log.write("trio: skipped oversized output line\n")
                            log.flush()
                        elif part:
                            pending.append(part)
                    if i == len(parts) - 1:
                        break   # no newline yet, keep buffering or discarding
                    if size <= MAX_LINE_BYTES:
                        previous = self.state.result_count
                        self.take(b"".join(pending), log)
                        if not self.state.finished or self.state.result_count != previous:
                            answered = None
                    pending.clear()
                    size = 0
            if pending:
                self.take(b"".join(pending), log)
        return None

    def take(self, raw: bytes, log) -> None:
        line = raw.decode("utf-8", errors="replace")
        log.write(line + "\n")
        log.flush()
        self.adapter.feed(self.state, line)
        self.reported = self.reported or self.state.usage_reported
        self.save_usage()

    def stop_reason(self) -> "str | None":
        if self.cancel.is_set():
            return "cancelled"
        if self.settled_elsewhere():
            return self.settled
        if time.monotonic() > self.deadline:
            return "timed_out"
        if not self.state.finished and self.over_cap():
            return "stopped_over_cap"
        return None

    def settled_elsewhere(self) -> bool:
        """Refresh the heartbeat and check for settlement or a remote stop request."""
        if self.settled is None and time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + SETTLED_CHECK_SECONDS
            self.alive.touch()
            status = self.store.get_job(self.id)["status"]
            if status != "running":
                self.settled = status
            elif self.cancel_file.exists():
                self.settled = "cancelled"
        return self.settled is not None

    def over_cap(self) -> bool:
        cap = self.job["cap"] or 0
        return cap > 0 and round(self.weight * self.usage.counted()) > cap

    def total(self) -> Usage:
        """What the tool has reported for this job's turns so far, as the tool counts it."""
        if self.adapter.cumulative:   # each turn reports the session's running total
            return self.state.usage if self.state.usage != Usage() else self.before
        return self.before + self.state.usage

    def current_base(self) -> Usage:
        """What the session had counted before this job: the stored base while the tool reports
        the session the job resumed, zero once it reports another (a new session counts afresh)."""
        reported = self.state.session_id
        if reported is not None and reported != self.job["session_id"]:
            return Usage()
        return self.base

    def session_total(self) -> Usage:
        """The session's running total after this job's turns: what the tool reports, never
        below what the session had counted before (a missing or negative count reads as 0)."""
        return self.total().at_least(self.current_base())

    def save_usage(self) -> None:
        total = self.total()
        if not self.adapter.cumulative:
            if total != self.usage:
                self.usage = total
                self.store.update_job(self.id, usage=total)
            return
        if total == Usage():
            return   # nothing reported yet: the row keeps the session total it started with
        # The job's share, the session's running total and the session it belongs to are written
        # together: a runner that fails or dies after this still hands the right base, for the
        # right session, to the next reply.
        usage, total = total.minus(self.current_base()), self.session_total()
        session = self.state.session_id or self.job["session_id"]
        if (usage, total, session) != (self.usage, self.saved_total, self.saved_session):
            self.usage, self.saved_total, self.saved_session = usage, total, session
            self.store.update_job(self.id, usage=usage, session_total=total, session_id=session)

    def outcome(self, returncode: int, err_file: Path) -> "tuple[str, str]":
        if returncode == 0 and not self.state.error and self.state.text.strip():
            return "done", ""
        refused = self.refusal or ", ".join(self.state.denied)
        if refused and not self.state.text.strip():   # never the tool's stderr: it suggests a bypass
            reason = (f"{self.tool} was refused permission for {refused} and gave no "
                      "answer (a headless job cannot approve it)")
            return "failed", short_error(reason)
        stderr = err_file.read_text(errors="replace").strip()
        if self.state.error:
            return "failed", short_error(self.state.error)
        if stderr:
            return "failed", short_error(stderr, tail=True)
        if returncode != 0:
            return "failed", f"exit code {returncode}"
        return "failed", "no answer in output"

    def finish(self, status: str, error: str = "", ran: bool = True, stopped: bool = False) -> str:
        kill_leftovers(self.id, self.env["TRIO_HOME"])
        text = self.state.text
        usage = self.usage
        if ran and usage.counted() == 0:
            prompt = len(self.job["prompt"]) // 4
            if stopped and self.adapter.reports_at_end and not self.reported:
                # Stopped before the only event that carries usage: it may have spent up to its
                # cap (what admission reserved for it), so that is what it is booked at, or the
                # prompt's estimate when that is larger. Any partial answer is inside that figure.
                usage = Usage(max(math.ceil((self.job["cap"] or 0) / self.weight), prompt),
                              0, 0, True)
            else:
                usage = Usage(prompt, usage.cached, len(text) // 4, True)
        fields = dict(status=status, error=error, result=text, usage=usage,
                      structured=self.state.structured,
                      session_id=self.state.session_id or self.job["session_id"],
                      finished=time.time())
        if self.adapter.cumulative:
            # A turn that reported nothing, or never ran, leaves the session's total where it was.
            ended_with = self.session_total() if ran and self.total() != Usage() \
                else self.current_base()
            fields["session_total"] = ended_with
        # What it spent, and on which session, is booked first and on its own: it stands whether
        # or not the end state below can be written (settled elsewhere, the notes post failing).
        spent = ("usage", "session_total", "session_id")
        self.store.update_job(self.id, **{k: fields[k] for k in spent if k in fields})
        notes = "" if self.job["schema"] is not None else notes_from(text)
        with self.store.transaction():
            now = self.store.get_job(self.id)["status"]
            if now != "running":
                return now   # settled elsewhere: its end state stands
            if notes:
                self.store.post(self.job["run_id"], f"{self.tool}:{self.id}", notes)
            self.store.update_job(self.id, **fields)
        return status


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
    for sig in STOP_SIGNALS:   # each ends the job as a cancel: tool stopped, job `cancelled`
        signal.signal(sig, lambda signum, frame: cancel.set())
    try:
        run_job(argv[0], cancel, os.environ.get("TRIO_PROGRAM", ""))
    except LookupError as e:
        print(f"trio runner: {e.args[0]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
