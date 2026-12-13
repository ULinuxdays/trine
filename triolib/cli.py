"""The `trio` command: start a team run from a terminal, and inspect or control runs."""
import argparse
import os
import re
import signal
import sqlite3
import sys
from pathlib import Path

from . import __version__, paths
from .config import DEFAULTS, TOOLS, ConfigError, fmt_tokens, load_config, parse_tokens
from .context import worker_context
from .engine import run_mode
from .jobs import Jobs, TrioError, usage_line, usage_period
from .paths import StateError
from .store import ACTIVE

REPO = Path(__file__).resolve().parent.parent   # the folder holding the launcher
INTERRUPT_WAIT_SECONDS = 10
EXIT_DONE, EXIT_STOPPED, EXIT_ERROR, EXIT_UNRESOLVED, EXIT_INTERRUPTED = 0, 1, 2, 3, 130
CANNOT_CONTINUE = ("this run cannot be continued from the terminal: "
                   "start it again with a higher --cap")

_UNSHOWN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")   # control characters but \t and \n
_TERMINAL_FORMAT = re.compile("[\u2028-\u202e\u2066-\u2069]")


def shown(text, *, terminal=True) -> str:
    """Strip CR and mask controls except LF and tab. On terminals also mask
    Unicode line separators and bidirectional overrides, embeddings and isolates."""
    clean = _UNSHOWN.sub("?", str(text).replace("\r", ""))
    return _TERMINAL_FORMAT.sub("?", clean) if terminal else clean


def _stdout(text) -> str:
    return shown(text, terminal=sys.stdout.isatty())


def say(line) -> None:
    print(_stdout(line), flush=True)   # progress must reach a pipe as it happens


def _ceiling(tokens) -> str:
    return fmt_tokens(tokens) if tokens else "none"


def _refuse_workers(depth: int, max_depth: int) -> None:
    if depth >= max_depth:
        raise TrioError(f"this agent is a trio worker (depth {depth}); "
                        "workers cannot change runs or the installation")


def _jobs() -> Jobs:
    config = load_config()   # first, so a broken config leaves no stray store behind
    return Jobs(config=config, depth=worker_context()["depth"])


def _run_status(jobs: Jobs, run_id: str) -> dict:
    return jobs.status(run_id)["runs"][0]


# -- run


STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


def _ignore_stop_signals() -> None:
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)


def _interrupt(signum, frame):
    _ignore_stop_signals()   # first, so a second signal cannot cut the clean-up short
    raise KeyboardInterrupt


def _silence_stdout() -> None:
    _silence(sys.stdout)


def _complain(line) -> None:
    try:
        clean = shown(line, terminal=sys.stderr.isatty()).replace("\n", " ")
        print(clean, file=sys.stderr, flush=True)
    except OSError:
        _silence(sys.stderr)


def _silence(stream) -> None:
    """The reader went away: send what is still buffered to /dev/null so exit stays quiet."""
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):   # no file behind it: nothing to redirect
        return
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, fd)
    finally:
        os.close(devnull)


def cmd_run(jobs: Jobs, args) -> int:
    task = args.task.strip()
    if not task:
        raise TrioError("the task is empty; say what the team should do")
    cap = None if args.cap is None else parse_tokens(args.cap)
    workers = [w.strip() for w in args.workers.split(",") if w.strip()] if args.workers else None

    saved, run = {}, None
    # Read before any handler is installed: under `nohup` SIGHUP arrives ignored, and stays so.
    stops = tuple(sig for sig in STOP_SIGNALS
                  if not (sig == signal.SIGHUP and signal.getsignal(sig) is signal.SIG_IGN))
    try:
        for sig in stops:
            saved[sig] = signal.signal(sig, _interrupt)
        # Hold stop signals until the run exists, so one cannot leave it behind unstopped.
        signal.pthread_sigmask(signal.SIG_BLOCK, stops)
        try:
            run = jobs.start_run(args.mode, args.spend, cwd=args.cwd, task=task,
                                 manager=args.manager, workers=workers, cap=cap)
        finally:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, stops)
        say(f"run {run['id']} · {run['mode']} · {run['spend']} · "
            f"ceiling {_ceiling(run['ceiling'])}")
        result = run_mode(jobs, run, task, out=say)
        if result["status"] == "done":
            jobs.finish_run(run["id"])
        else:
            jobs.stop_run(run["id"])
        if result["summary"]:
            say(result["summary"])
        usage = usage_line(_run_status(jobs, run["id"]))
        if result["status"] == "done" and result.get("unresolved"):
            say(f"done, unresolved · {usage}")
            return EXIT_UNRESOLVED
        if result["status"] == "done":
            say(f"done · {usage}")
            return EXIT_DONE
        reason = result["reason"]
        if result.get("budget"):
            reason += f"; {CANNOT_CONTINUE}"
        say(f"stopped: {reason} · {usage}")
        return EXIT_STOPPED
    except KeyboardInterrupt:
        _ignore_stop_signals()
        if run is None:
            return EXIT_INTERRUPTED
        _stop_interrupted(jobs, run["id"])
        return EXIT_INTERRUPTED
    except OSError as e:
        _ignore_stop_signals()
        if run is not None:
            _stop_and_wait(jobs, run["id"])
        if isinstance(e, BrokenPipeError):
            _silence_stdout()
            return EXIT_STOPPED
        raise
    except BaseException:   # never leave jobs spending behind an unexpected error
        _ignore_stop_signals()
        if run is not None:
            jobs.store.rollback_open_transaction()
            jobs.stop_run(run["id"])
        raise
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def _stop_and_wait(jobs: Jobs, run_id: str) -> None:
    """Stop a run wherever it was cut off, then give its jobs a moment to end."""
    jobs.store.rollback_open_transaction()   # the cut may have landed mid-transaction
    active = [j["id"] for j in jobs.store.list_jobs(run_id) if j["status"] in ACTIVE]
    jobs.stop_run(run_id)
    if active:
        jobs.wait(active, timeout=INTERRUPT_WAIT_SECONDS)


def _stop_interrupted(jobs: Jobs, run_id: str) -> None:
    _stop_and_wait(jobs, run_id)
    _say_quietly(f"stopped: interrupted · {usage_line(_run_status(jobs, run_id))}")


def _say_quietly(line: str) -> None:
    try:
        say(line)
    except OSError:   # a closed pipe, or a terminal that is gone (EIO)
        _silence_stdout()


# -- inspect and control


def cmd_status(jobs: Jobs, args) -> int:
    runs = jobs.status(args.run)["runs"]
    if not runs:
        print("no runs yet")
    for run in runs:
        print(_stdout(f"run {run['id']} · {run['mode']} · {run['spend']} · {run['status']} · "
                      f"ceiling {_ceiling(run['ceiling'])}"))
        for job in run["jobs"]:
            print(_stdout(f"{job['id']} {job['tool']} {job['role']}@{job['tier']} {job['status']} "
                          f"{fmt_tokens(job['counted'])}"))
        print(usage_line(run))
    return EXIT_DONE


def cmd_log(jobs: Jobs, args) -> int:
    job = jobs.wait([args.job], timeout=0)[0]
    if job["status"] != "done" or not job["result"]:
        error = f": {job['error']}" if job["error"] else ""
        print(_stdout(f"job {job['id']} {job['status']}{error}").replace("\n", " "))
    if job["result"]:
        print(_stdout(job["result"]))
    print(f"raw output: {paths.log_path(job['id'])}")
    return EXIT_DONE


def cmd_stop(jobs: Jobs, args) -> int:
    _refuse_workers(jobs.depth, jobs.config["max_depth"])
    target = args.target
    if target.startswith("r"):
        print(f"run {jobs.stop_run(target)['id']} stopped")
    elif target.startswith("j"):
        job = jobs.cancel(target)
        if job["status"] in ACTIVE:
            print(f"job {job['id']}: cancel requested; it stops within a few seconds")
        else:
            print(f"job {job['id']} {job['status']}")
    else:
        raise TrioError(f"cannot stop {target!r}: give a run id such as r1 "
                        "or a job id such as j1")
    return EXIT_DONE


def cmd_cap(jobs: Jobs, args) -> int:
    _refuse_workers(jobs.depth, jobs.config["max_depth"])
    run = jobs.set_cap(args.run, parse_tokens(args.tokens))
    print(f"run {run['id']} · ceiling {_ceiling(run['ceiling'])}")
    return EXIT_DONE


def _usage_line(label: str, entry: dict) -> str:
    tools = " · ".join(f"{tool} {fmt_tokens(entry['tools'][tool])}"
                       for tool in TOOLS if tool in entry["tools"])
    jobs = f"{entry['jobs']} job" + ("" if entry["jobs"] == 1 else "s")
    line = f"{label}  {fmt_tokens(entry['counted'])}  {tools}  {jobs}"
    return line + (" ~estimated" if entry["estimated"] else "")


def check_days(args) -> None:
    """Refuse a bad --days before the store is opened."""
    bad = TrioError("--days must be a whole number of days, 1 or more")
    if not re.fullmatch(r"[0-9]{1,6}", args.days) or int(args.days) < 1:
        raise bad
    try:
        usage_period(int(args.days))
    except (OverflowError, ValueError, OSError):   # more days than there are dates
        raise bad from None


def cmd_usage(jobs: Jobs, args) -> int:
    days = int(args.days)
    rows = jobs.usage_by_day(days)
    if not rows:
        print(f"no jobs in the last {days} day" + ("" if days == 1 else "s"))
        _day_ceiling_line(jobs)
        return EXIT_DONE
    for row in rows:
        print(_usage_line(str(row["day"]), row))
    tools = {}
    for row in rows:
        for tool, counted in row["tools"].items():
            tools[tool] = tools.get(tool, 0) + counted
    total = {"tools": tools, "jobs": sum(r["jobs"] for r in rows),
             "counted": sum(r["counted"] for r in rows),
             "estimated": any(r["estimated"] for r in rows)}
    print(_usage_line("total".ljust(10), total))
    _day_ceiling_line(jobs)
    return EXIT_DONE


def _day_ceiling_line(jobs: Jobs) -> None:
    ceiling = jobs.config["day_ceiling"]
    if ceiling:
        print(f"day ceiling {fmt_tokens(ceiling)} · {fmt_tokens(jobs.used_today())} used today")


# -- commands that need no store


def cmd_mcp(args) -> int:
    from .mcp_server import serve
    serve()
    return EXIT_DONE


def cmd_setup(args) -> int:
    try:
        max_depth = load_config()["max_depth"]
    except ConfigError:   # setup may be what repairs the config
        max_depth = DEFAULTS["max_depth"]
    _refuse_workers(worker_context()["depth"], max_depth)
    from .setup import setup
    return setup(REPO, Path.home(), remove=args.remove, out=print)


def cmd_doctor(args) -> int:
    from .setup import doctor
    return doctor(Path.home(), out=print)


# -- parsing


def _parser(help_names: bool = False) -> argparse.ArgumentParser:
    """`help_names`: read the config so the help names its modes and levels."""
    p = argparse.ArgumentParser(prog="trio", description="Hand work between claude, codex "
                                "and antigravity under a spend dial.")
    p.add_argument("--version", action="version", version=f"trio {__version__}")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")
    config = DEFAULTS
    if help_names:
        try:
            config = load_config()
        except (ConfigError, OSError):   # the help must still print, with the built-in names
            pass
    # argparse %-formats help text: a `%` in a mode name must reach it doubled
    modes, levels = (", ".join(names).replace("%", "%%")
                     for names in (config["modes"], config["spend"]))

    run = sub.add_parser("run", help="run a team on a task until it is done")
    run.add_argument("--mode", default="lead", help=f"team mode: {modes} (default lead)")
    run.add_argument("--spend", default="low", help=f"spend level: {levels} (default low)")
    run.add_argument("--cap", help="token ceiling for the run, e.g. 500k or 2M")
    run.add_argument("--manager", help="tool that manages the team: claude, codex or antigravity")
    run.add_argument("--workers", help="comma-separated worker tools, e.g. codex,antigravity "
                     "(agy also works)")
    run.add_argument("--cwd", help="folder the tools work in (default: here)")
    run.add_argument("task", help="what the team should do")
    run.set_defaults(handler=cmd_run)

    status = sub.add_parser("status", help="show a run, or the newest five")
    status.add_argument("run", nargs="?")
    status.set_defaults(handler=cmd_status)

    log = sub.add_parser("log", help="show a job's answer")
    log.add_argument("job")
    log.set_defaults(handler=cmd_log)

    stop = sub.add_parser("stop", help="stop a run (r…) or cancel a job (j…)")
    stop.add_argument("target", metavar="RUN_OR_JOB")
    stop.set_defaults(handler=cmd_stop)

    cap = sub.add_parser("cap", help="set a run's token ceiling (0 for none)")
    cap.add_argument("run")
    cap.add_argument("tokens", help="e.g. 500k or 2M")
    cap.set_defaults(handler=cmd_cap)

    usage = sub.add_parser("usage", help="show tokens used per day")
    usage.add_argument("--days", default="7", help="how many days, today included (default 7)")
    usage.set_defaults(handler=cmd_usage, check=check_days)

    sub.add_parser("mcp", help="serve trio's tools over MCP on stdio") \
        .set_defaults(plain=cmd_mcp)
    setup = sub.add_parser("setup", help="install trio for the three tools")
    setup.add_argument("--remove", action="store_true", help="undo the installation")
    setup.set_defaults(plain=cmd_setup)
    sub.add_parser("doctor", help="check the installation").set_defaults(plain=cmd_doctor)
    return p


def _replace_unencodable(stream) -> None:
    """Show `?` for what the stream's encoding cannot encode, instead of raising."""
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="replace")


def _dispatch(argv) -> int:
    try:
        asked = sys.argv[1:] if argv is None else argv
        args = _parser(help_names=any(a in ("-h", "--help") for a in asked)).parse_args(argv)
    except SystemExit as e:   # usage errors and --help/--version
        return e.code if isinstance(e.code, int) else EXIT_ERROR
    if hasattr(args, "plain"):
        code = args.plain(args)
    else:
        if hasattr(args, "check"):   # arguments that need no store are checked first
            args.check(args)
        jobs = _jobs()
        try:
            code = args.handler(jobs, args)
        finally:
            jobs.store.close()
    return code


def main(argv: "list[str] | None" = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        _replace_unencodable(stream)
    try:
        code = _dispatch(argv)
        sys.stdout.flush()   # so a closed pipe shows up here, not as noise at exit
        return code
    except StateError as e:
        _complain(f"trio: {e}")
        return EXIT_STOPPED
    except (TrioError, ConfigError) as e:
        _complain(f"trio: {e}")
        return EXIT_ERROR
    except sqlite3.Error as e:   # a damaged database, or a lock held past the busy timeout
        _complain(f"trio: the state database could not be used ({e})")
        return EXIT_STOPPED
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except BrokenPipeError:   # e.g. `trio status | head -1`
        _silence_stdout()
        return EXIT_DONE
    except OSError as e:
        _silence_stdout()
        detail = str(e) if e.filename is not None else e.strerror or e
        _complain(f"trio: {detail}")
        return EXIT_STOPPED
