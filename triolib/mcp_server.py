"""The stdio MCP server (`trio mcp`): newline-delimited JSON-RPC 2.0, eight tools over Jobs.

Every message comes from an AI agent and is untrusted. A worker (depth at or above
max_depth) gets no tools at all. Otherwise all policy lives in Jobs; this
module only checks arguments against each tool's inputSchema, calls Jobs and the store,
and turns the results into text.
"""
import json
import math
import os
import sqlite3
import sys

from . import __version__
from .config import DEFAULTS, TIERS, ConfigError, canonical_tool, load_config, parse_tokens, skills_for
from .context import runner_ancestors, worker_context
from .jobs import MAX_BRIEF_BYTES, Jobs, TrioError, usage_line
from .paths import StateError, config_path
from .runner import NOTES_MARKER, answer_without_notes, claimed_depth, short_error
from .store import ACTIVE, MAX_ID, board_text
from .team import role_sheet, seats

# Capability probes (Codex sends resources/list): answered with nothing to offer, at any depth.
EMPTY_LISTS = {"resources/list": {"resources": []},
               "resources/templates/list": {"resourceTemplates": []},
               "prompts/list": {"prompts": []}}
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
RESULT_LIMIT = 12000
BOARD_LIMIT = 4000
BOARD_IN_WAIT = 5
BOARD_READ_LIMIT = 50
MAX_WAIT_JOBS = 20

PARSE_ERROR, INVALID_REQUEST, NO_METHOD, INVALID_PARAMS, INTERNAL = (
    -32700, -32600, -32601, -32602, -32603)


class ArgError(Exception):
    pass


# -- the tool table

def _name(desc):
    return {"type": "string", "minLength": 1, "description": desc}


def _text(desc, **extra):
    return {"type": "string", "description": desc, **extra}


def _number(desc, **extra):
    return {"type": "number", "minimum": 0, "description": desc, **extra}


def _tool(name, description, required=(), **properties):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": list(required), "additionalProperties": False}}


def _seconds(n) -> str:
    return str(int(n)) if float(n).is_integer() else str(n)


_RUN_OPT = "Run id such as r1; defaults to the run this agent is working in."

TOOLS = [
    _tool("team_start",
          "Start a trio team run and get the role sheet that says what to do next.", ["mode"],
          mode=_name("Team mode from the config, such as lead, council, relay or pair."),
          spend=_text("Spend level that sets tiers, limits and the token ceiling: "
                      "low, medium, high or max.", minLength=1, default="low"),
          task=_text(f"The overall task, at most {MAX_BRIEF_BYTES} UTF-8 bytes."),
          cap={"type": ["integer", "string"],
               "description": "Token ceiling for the run, such as 500000 or \"500k\"; "
                              "0 means none."},
          manager=_name("Tool that manages the run: claude, codex or antigravity."),
          workers={"type": "array", "items": {"type": "string", "minLength": 1},
                   "description": "Worker tools, such as [\"codex\", \"antigravity\"]."},
          cwd=_name("Working folder for the run's jobs; defaults to this server's folder.")),
    _tool("delegate", "Hand a job to another tool in a run; returns its job id at once.",
          ["run", "tool", "task"],
          run=_name("Run id such as r1, from team_start."),
          tool=_name("Tool to do the job: claude, codex or antigravity."),
          task=_text("Everything the tool needs to know to do the job.", minLength=1),
          role={"type": "string", "enum": ["worker", "checker", "manager"], "default": "worker",
                "description": "worker does the work; checker reviews it read-only; manager "
                               "plans or merges read-only at the manager's tier."},
          tier={"type": "string", "enum": list(TIERS),
                "description": "Effort tier; lowered to the run's limit for the role."},
          read_only={"type": "boolean",
                     "description": "True to forbid a worker from changing files."},
          board={"type": "boolean", "default": True,
                 "description": "Set false to hide the run's board from this job, for example "
                                "for independent first answers in council mode."}),
    _tool("wait", "Wait for jobs to finish and get their answers and the newest board messages. "
                  f"Returns after at most {_seconds(DEFAULTS['wait_seconds'])} seconds even if "
                  "jobs are still running: call it again until no job is queued or running.",
          ["jobs"],
          jobs={"type": "array", "items": {"type": "string", "minLength": 1},
                "minItems": 1, "maxItems": MAX_WAIT_JOBS,
                "description": "Job ids to wait for, such as [\"j1\", \"j2\"]."},
          seconds=_number("Most seconds to wait; capped at the configured wait time.")),
    _tool("reply", "Send a follow-up message to a finished job's session as a new job.",
          ["job", "message"],
          job=_name("Job id such as j1 whose session to continue."),
          message=_text("The follow-up, such as fixes to make or questions to answer.", minLength=1)),
    _tool("board_post", "Post a short message on the run's shared board.", ["body"],
          body=_text("The message, at most 4000 characters.", maxLength=BOARD_LIMIT),
          run=_name(_RUN_OPT),
          to=_text("A tool on this team. Omit for everyone.")),
    _tool("board_read", "Read the newest 50 matching messages, oldest first. "
          "Older messages cannot be read through this tool.",
          run=_name(_RUN_OPT),
          since=_number("Only messages with an id above this number.", maximum=MAX_ID)),
    _tool("status", "Show runs, their jobs and token usage; the newest five runs if no run "
                    "is given or known.",
          run=_name(_RUN_OPT)),
    _tool("cancel", "Cancel a job that is queued or running.", ["job"],
          job=_name("Job id such as j1.")),
]
_SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOLS}


# -- argument checking, driven by the schemas above

_TYPES = {
    "string": ("a string", lambda v: isinstance(v, str)),
    "integer": ("an integer", lambda v: isinstance(v, int) and not isinstance(v, bool)),
    "number": ("a number", lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
               and (isinstance(v, int) or math.isfinite(v))),
    "boolean": ("true or false", lambda v: isinstance(v, bool)),
    "array": ("a list", lambda v: isinstance(v, list)),
}


def _check(name, value, schema):
    def bad(what):
        raise ArgError(f"argument '{name}' must be {what}")

    types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    if not any(_TYPES[t][1](value) for t in types):
        bad(" or ".join(_TYPES[t][0] for t in types))
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            bad("valid text")
        if len(value) < schema.get("minLength", 0):
            bad("a non-empty string")
        if len(value) > schema.get("maxLength", len(value)):
            bad(f"at most {schema['maxLength']} characters")
    if "enum" in schema and value not in schema["enum"]:
        bad("one of " + ", ".join(schema["enum"]))
    if "minimum" in schema and value < schema["minimum"]:
        bad(f"{schema['minimum']} or more")
    if "maximum" in schema and value > schema["maximum"]:
        bad(f"{schema['maximum']} or less")
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            bad(f"a list of {schema.get('minItems', 0)} to {schema['maxItems']} items"
                if "maxItems" in schema else "a non-empty list")
        for item in value:
            _check(name, item, schema["items"])


def check_args(tool: str, args) -> dict:
    """Validate `args` against the tool's inputSchema; return them with defaults filled in."""
    if not isinstance(args, dict):
        raise ArgError("arguments must be an object")
    schema = _SCHEMAS[tool]
    for name in args:
        if name not in schema["properties"]:
            raise ArgError(f"unknown argument '{name}' for {tool}; "
                           f"use {', '.join(schema['properties'])}")
    missing = [f"'{name}'" for name in schema["required"] if name not in args]
    if missing:
        raise ArgError(f"missing required argument{'s' if len(missing) > 1 else ''} "
                       f"{', '.join(missing)} for {tool}")
    out = {}
    for name, prop in schema["properties"].items():
        if name in args:
            _check(name, args[name], prop)
            out[name] = args[name]
        elif "default" in prop:
            out[name] = prop["default"]
    return out


# -- the tools

def _compact(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _job_summary(job: dict) -> dict:
    out = {"job": job["id"], **{k: job[k] for k in ("tool", "role", "tier", "cap")}}
    if job.get("note"):
        out["note"] = job["note"]
    return out


def _run_for(jobs, ctx, args) -> dict:
    run_id = args.get("run") or ctx.get("run")
    if not run_id:
        raise ArgError("a run is needed: pass 'run', such as r1")
    run = jobs.store.get_run(run_id)
    if run is None:
        raise TrioError(f"no such run {run_id}")
    return run


def _board(messages: list) -> list:
    return [{"id": m["id"], "sender": m["sender"], "to": m["recipient"], "body": board_text(m["body"])}
            for m in messages]


def team_start(jobs, ctx, a):
    if len(a.get("task", "").encode()) > MAX_BRIEF_BYTES:
        raise ArgError(f"task must be at most {MAX_BRIEF_BYTES} UTF-8 bytes")
    cap = parse_tokens(a["cap"]) if "cap" in a else None
    run = jobs.start_run(a["mode"], a["spend"], cwd=a.get("cwd"), task=a.get("task", ""),
                         caller=ctx.get("caller"), manager=a.get("manager"),
                         workers=a.get("workers"), cap=cap)
    return role_sheet(run, skills_for(jobs.config, run["spend"]))


def delegate(jobs, ctx, a):
    job = jobs.start(a["run"], a["tool"], a["task"], role=a["role"], tier=a.get("tier"),
                     read_only=a.get("read_only"), board=a["board"])
    return _compact(_job_summary(job))


def wait(jobs, ctx, a):
    limit = jobs.config["wait_seconds"]
    done = jobs.wait(a["jobs"], timeout=min(a.get("seconds", limit), limit))
    entries = []
    for job in done:
        entry = {"job": job["id"], "tool": job["tool"], "status": job["status"],
                 "tier": job["tier"], "used": jobs.counted(job)}
        text = answer_without_notes(job["result"] or "")
        if text.strip():
            if len(text) > RESULT_LIMIT:
                text = text[:RESULT_LIMIT] + f"… (truncated; full answer: trio log {job['id']})"
            entry["text"] = text
        if job["structured"] is not None:
            if len(_compact(job["structured"])) > RESULT_LIMIT:
                entry["note"] = ("structured answer omitted (too long). The JSON is in the "
                                 f"raw output file whose path trio log {job['id']} prints.")
            else:
                entry["structured"] = job["structured"]
        if job["error"]:
            entry["error"] = short_error(job["error"])
        entries.append(entry)
    board = jobs.store.messages(done[0]["run_id"], limit=BOARD_IN_WAIT)
    return _compact({"jobs": entries, "board": _board(board)})


def reply(jobs, ctx, a):
    return _compact(_job_summary(jobs.reply(a["job"], a["message"])))


def board_post(jobs, ctx, a):
    run = _run_for(jobs, ctx, a)
    recipient = None
    if "to" in a:
        error = "'to' must name a tool on this team or be omitted"
        try:
            recipient = canonical_tool(a["to"])
        except ConfigError:
            raise ArgError(error) from None
        if recipient not in seats(run["flow"], run["manager"], run["workers"]):
            raise ArgError(error)
    own = jobs.store.get_job(ctx["job"]) if ctx.get("job") else None
    sender = f"{own['tool']}:{own['id']}" if own else (ctx.get("caller") or "user")
    message_id = jobs.store.post(run["id"], sender, a["body"], recipient=recipient)
    if message_id is None:
        raise ArgError("body must contain a message")
    return f"posted #{message_id}"


def board_read(jobs, ctx, a):
    messages = jobs.store.messages(_run_for(jobs, ctx, a)["id"], since=a.get("since", 0),
                                   limit=BOARD_READ_LIMIT + 1)
    result = {"messages": _board(messages[-BOARD_READ_LIMIT:])}
    if len(messages) > BOARD_READ_LIMIT:
        result["truncated"] = True
    return _compact(result)


def status(jobs, ctx, a):
    data = jobs.status(a.get("run") or ctx.get("run"))
    lines = [f"{r['id']}: {usage_line(r)}" for r in data["runs"]]
    return "\n".join([_compact(data), *lines])


def cancel(jobs, ctx, a):
    job = jobs.cancel(a["job"])
    out = {"job": job["id"], "status": job["status"]}
    if job["status"] in ACTIVE:
        out["note"] = "cancel requested; the job ends within a few seconds"
    return _compact(out)


_HANDLERS = {f.__name__: f for f in (team_start, delegate, wait, reply, board_post,
                                     board_read, status, cancel)}


def _is_worker(jobs, ctx) -> bool:
    """The test Jobs uses; a server without a usable config assumes the default limit."""
    max_depth = DEFAULTS["max_depth"] if isinstance(jobs, _Unavailable) \
        else jobs.config["max_depth"]
    return ctx["depth"] >= max_depth


def call_tool(name: str, args, jobs, ctx) -> dict:
    try:
        if _is_worker(jobs, ctx):
            raise TrioError(f"this agent is a trio worker (depth {ctx['depth']}); trio's tools "
                            "are not available to workers. Put anything your teammates need "
                            f'under "{NOTES_MARKER}" at the end of your answer.')
        if name not in _HANDLERS:
            raise ArgError(f"unknown tool '{name}'; use {', '.join(_HANDLERS)}")
        text, is_error = _HANDLERS[name](jobs, ctx, check_args(name, args)), False
    except (TrioError, ConfigError, ArgError, StateError) as e:
        text, is_error = str(e), True
    except sqlite3.Error as e:
        text, is_error = f"the state database could not be used ({e})", True
    except Exception as e:   # an agent must never see a traceback; keep serving
        text, is_error = f"internal error: {type(e).__name__}: {e}", True
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


# -- the protocol

def _error(msg_id, code, message) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def handle(msg, jobs, ctx: dict) -> "dict | None":
    if not isinstance(msg, dict):
        return _error(None, INVALID_REQUEST, "a request must be a JSON object")
    method = msg.get("method")
    if "id" not in msg:
        return None   # a notification (or a stray response): never answered
    msg_id = msg["id"]
    if not isinstance(method, str):
        return _error(msg_id, INVALID_REQUEST, "a request needs a string 'method'")
    params = msg.get("params")
    if method == "initialize":
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        result = {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "trio", "version": __version__}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [] if _is_worker(jobs, ctx) else TOOLS}
    elif method in EMPTY_LISTS:
        result = EMPTY_LISTS[method]
    elif method == "tools/call":
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _error(msg_id, INVALID_PARAMS, "tools/call needs params with a string 'name'")
        result = call_tool(params["name"], params.get("arguments", {}), jobs, ctx)
    else:
        return _error(msg_id, NO_METHOD, f"unknown method {method!r}")
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"number out of range: {text}")
    return value


def _reject_constant(name):
    raise ValueError(f"{name} is not JSON")


def _parse(line: bytes):
    return json.loads(line.decode("utf-8"), parse_float=_finite,
                      parse_constant=_reject_constant)


class _Unavailable:
    """Stands in for Jobs when it cannot be built (a broken config): every use of it
    raises that error, so tool calls report it while the protocol keeps working."""

    def __init__(self, error):
        self._error = error

    def __getattr__(self, name):
        raise self._error


def _stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ConfigError(f"{path}: cannot read ({e.strerror or e})") from None
    return info.st_mtime_ns, info.st_size


class _ConfigWatch:
    def __init__(self, path, depth):
        self.path = path
        self.depth = depth
        self.jobs = None
        self.stamp = object()   # even a missing file needs an initial load
        self.warning = None
        self.refresh()

    def refresh(self):
        stamp = object()   # retry a failed stat even if the file later has the same stamp
        try:
            stamp = _stamp(self.path)
            if stamp == self.stamp:
                return
            config = load_config(self.path)
            if isinstance(self.jobs, Jobs):
                self.jobs.config = config
            else:
                self.jobs = Jobs(config=config, depth=self.depth)
            self.warning = None
        except (ConfigError, TrioError, StateError, OSError, sqlite3.Error) as e:
            if isinstance(self.jobs, Jobs):
                self.warning = f"warning: {e}; the last config that loaded is still in use"
            else:
                if self.jobs is None:
                    print(f"trio mcp: {e}", file=sys.stderr)
                self.jobs = _Unavailable(e)
                return   # retry on the next call even if the config is unchanged
        self.stamp = stamp


def serve(stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    try:
        ctx = worker_context()
    except (StateError, OSError, sqlite3.Error):   # the run of a job is read from the store
        depth = max(claimed_depth(os.environ), len(runner_ancestors()))
        ctx = {"depth": depth, "run": None, "job": None, "caller": None}
    watch = _ConfigWatch(config_path(), ctx["depth"])
    try:
        for line in stdin:
            if not line.strip():
                continue
            try:
                msg = _parse(line)
            except (ValueError, RecursionError):
                out = _error(None, PARSE_ERROR, "not valid JSON")
            else:
                try:
                    call = isinstance(msg, dict) and msg.get("method") == "tools/call"
                    if call:
                        watch.refresh()
                    out = handle(msg, watch.jobs, ctx)
                    if call and watch.warning and out and "result" in out:
                        out["result"]["content"].append({"type": "text", "text": watch.warning})
                except Exception as e:   # never a traceback on the protocol stream
                    print(f"trio mcp: {type(e).__name__}: {e}", file=sys.stderr)
                    msg_id = msg.get("id") if isinstance(msg, dict) else None
                    out = _error(msg_id, INTERNAL, "internal error")
            if out is not None:
                stdout.write(json.dumps(out, separators=(",", ":")).encode("ascii") + b"\n")
                stdout.flush()
    finally:
        if isinstance(watch.jobs, Jobs):
            watch.jobs.store.close()
