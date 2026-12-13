"""Stand-in for the claude, codex and antigravity CLIs in tests.

Run as `fake_tool.py <tool> <args...>`. Driven entirely by the environment:
FAKE_FIXTURE replays a recorded file; otherwise a reply is synthesized from
FAKE_REPLIES in the tool's own event shapes. FAKE_DELAY, FAKE_EXIT,
FAKE_STDERR and FAKE_MCP_LIST tune the call; management commands (mcp, auth,
login, usage, --version) honour FAKE_EXIT and FAKE_STDERR too. Codex gives each new
`exec` its own session and reports a session's running total on `exec resume`, as the real
one does (kept in a file beside FAKE_LOG). FAKE_GRANDCHILD=<seconds> first
starts a detached child (own session) that inherits stdout and sleeps that long.
FAKE_CLEAN_ENV removes the job marker from that child.
FAKE_STUBBORN_CHILD=<seconds> starts a child in the tool's own process group that ignores
SIGTERM and sleeps that long; FAKE_LINGER=<seconds> sleeps after the last line before
exiting. Every call is logged to FAKE_LOG.
FAKE_DENY=<action> makes antigravity's first call play a refused tool call (an empty answer with
denied_actions, exit 0, the headless notice on stderr) and answer normally on a call that carries
--conversation; FAKE_DENY=always:<action> refuses every call; a FAKE_DENY that starts with
'"' is a JSON string, decoded first. A refused call exits 0 whatever
FAKE_EXIT says (FAKE_STDERR is still written), so FAKE_EXIT reaches only the calls that answer.
"""
import fcntl
import io
from pathlib import Path
import json
import os
import select
import subprocess
import sys
import time

MANAGEMENT = ("mcp", "auth", "login", "usage", "--version")
DEFAULT_REPLY = {"text": "ok", "structured": None, "fresh": 100, "output": 10}


def log_call(tool, args):
    path = os.environ.get("FAKE_LOG")
    if not path:
        return
    entry = {"tool": tool, "argv": args, "cwd": os.getcwd(),
             "env": {k: v for k, v in os.environ.items() if k.startswith("TRIO_")
                     or k == "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"},
             "pythonpath": os.environ.get("PYTHONPATH")}
    with open(path, "a") as f:
        f.write(json.dumps(entry) + "\n")


def prompt_of(tool, args):
    if tool == "codex":
        return args[-1] if args else ""
    if "-p" in args and args.index("-p") + 1 < len(args):
        return args[args.index("-p") + 1]
    return ""


def pick_reply(prompt):
    replies = json.loads(os.environ.get("FAKE_REPLIES") or "[]")
    entry = next((e for e in replies if e.get("match", "") in prompt), {})
    reply = {**DEFAULT_REPLY, **entry}
    if "text" not in entry and reply["structured"] is not None:
        reply["text"] = json.dumps(reply["structured"])
    return reply


def claude_events(reply, sid):
    usage = {"input_tokens": reply["fresh"], "output_tokens": reply["output"]}
    result = {"type": "result", "subtype": "success", "is_error": False,
              "result": reply["text"], "session_id": sid, "usage": usage}
    if reply["structured"] is not None:
        result["structured_output"] = reply["structured"]
    return [
        {"type": "system", "subtype": "init", "session_id": sid},
        {"type": "assistant", "session_id": sid,
         "message": {"id": "msg_fake_1", "role": "assistant", "usage": usage,
                     "content": [{"type": "text", "text": reply["text"]}]}},
        result,
    ]


def codex_events(reply, sid, total=None):
    # codex has no separate structured field: the final message is the JSON; its usage is
    # the session's running total (`total`), as the real one reports on `exec resume`
    fresh, output = total or (reply["fresh"], reply["output"])
    return [
        {"type": "thread.started", "thread_id": sid},
        {"type": "turn.started"},
        {"type": "item.completed",
         "item": {"id": "item_0", "type": "agent_message", "text": reply["text"]}},
        {"type": "turn.completed",
         "usage": {"input_tokens": fresh, "cached_input_tokens": 0, "output_tokens": output}},
    ]


def codex_session(args, reply):
    """(session id, running total) for this call, kept in a file beside FAKE_LOG.

    A new `exec` gets a session of its own; `exec resume <id>` adds to that session's total.
    """
    log = os.environ.get("FAKE_LOG")
    if not log:
        return "fake-codex-1", None
    with open(log + ".codex-sessions", "a+") as f:   # jobs may run side by side: lock it
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        sessions = json.loads(f.read() or "{}")
        if args[:2] == ["exec", "resume"] and len(args) > 2:
            sid = args[2]
        else:
            sid = f"fake-codex-{len(sessions) + 1}"
        fresh, output = sessions.get(sid, (0, 0))
        sessions[sid] = (fresh + reply["fresh"], output + reply["output"])
        f.seek(0)
        f.truncate()
        f.write(json.dumps(sessions))
    return sid, sessions[sid]


def antigravity_events(reply, sid):
    usage = {"input_tokens": reply["fresh"], "output_tokens": reply["output"],
             "cache_read_tokens": 0}
    step = {"conversation_id": sid, "step_index": 1, "step_type": "agent_response"}
    result = {"conversation_id": sid, "status": "SUCCESS", "response": reply["text"],
              "usage": usage}
    if reply["structured"] is not None:
        result["structured_output"] = reply["structured"]
    return [
        {"event": "init", "conversation_id": sid, "init": {"cwd": os.getcwd()}},
        {"event": "step_update",
         "step_update": {**step, "state": "ACTIVE", "text_delta": reply["text"]}},
        {"event": "step_update", "step_update": {**step, "state": "DONE", "usage": usage}},
        {"event": "result", "result": result},
    ]


def refused_events(reply, sid, action):
    events = antigravity_events(dict(reply, text="", structured=None), sid)
    del events[1]   # no answer text
    events[-1]["result"]["denied_actions"] = [{"action": action, "display_name": "Bash"}]
    return events


def refusal(tool, args):
    """The refused action when this call is to play a refusal, else None."""
    deny = os.environ.get("FAKE_DENY") or ""
    if deny.startswith('"'):   # a JSON string: an action name an environment cannot hold
        deny = json.loads(deny)
    if tool != "antigravity" or not deny:
        return None
    if deny.startswith("always:"):
        return deny[len("always:"):]
    return None if "--conversation" in args else deny


EVENTS = {"claude": claude_events, "codex": codex_events,
          "antigravity": antigravity_events}


def registered_file(tool):
    log = os.environ.get("FAKE_LOG")
    return f"{log}.mcp-{tool}" if log else None


def registration(tool, args):
    """The command line an `mcp add` / `add-json` call registers, as a list of words."""
    if args[0] == "add-json":
        spec = json.loads(args[-1])
        return [spec["command"], *spec.get("args", [])]
    rest = args[1:]
    if tool == "codex":
        return rest[rest.index("--") + 1:]
    while rest[0] == "--env":   # antigravity: add --env K=V <name> <command> <args...>
        rest = rest[2:]
    return rest[1:]


def listing(tool, words):
    """How the real tool's `mcp list` shows trio registered with `words`."""
    command = " ".join(words)
    if tool == "claude":
        return f"trio: {command} - ✓ Connected"
    if tool == "codex":
        return f"trio  {words[0]}  {' '.join(words[1:])}   TRIO_CALLER=*****  -    enabled  Unsupported"
    return f"trio  stdio  enabled  {command}"


def mcp(tool, args):
    """`mcp add` and `mcp remove` keep the registration beside FAKE_LOG; `mcp list` prints it
    when FAKE_MCP_LIST is set: that value itself when it is not "1"; "trio" when nothing was
    registered through the fake; nothing after a remove."""
    path = registered_file(tool)
    if args and args[0] in ("add", "add-json") and path:
        with open(path, "w") as f:
            json.dump(registration(tool, args), f)
    elif args and args[0] == "remove" and path:
        with open(path, "w") as f:
            json.dump(None, f)
    elif args and args[0] == "list" and os.environ.get("FAKE_MCP_LIST"):
        shown = os.environ["FAKE_MCP_LIST"]
        if shown != "1":
            print(shown)
        elif not path or not os.path.exists(path):
            print("trio")
        else:
            with open(path) as f:
                words = json.load(f)
            if words:
                print(listing(tool, words))


def delegate(task):
    """Play a tool calling its trio server, waiting until the delegated tool starts."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from triolib.mcp_server import serve

    args = {"run": os.environ["TRIO_RUN"], "tool": "codex", "task": task}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "delegate", "arguments": args}}
    output = io.BytesIO()
    serve(io.BytesIO(json.dumps(msg).encode()), output)
    result = json.loads(output.getvalue())["result"]
    if result["isError"]:
        raise RuntimeError(result)
    wait_for_file(os.environ["FAKE_LOG"] + ".children")


def wait_for_file(path):
    deadline = time.monotonic() + 10
    while not os.path.exists(path):
        if time.monotonic() >= deadline:
            raise TimeoutError(path)
        time.sleep(0.02)


def main(tool, args):
    log_call(tool, args)
    if os.environ.get("FAKE_STDERR"):
        sys.stderr.write(os.environ["FAKE_STDERR"] + "\n")
        sys.stderr.flush()

    if args and args[0] in MANAGEMENT:
        if args[0] == "mcp":
            mcp(tool, args[1:])
        elif os.environ.get("FAKE_MCP_LIST"):
            print("trio")
        return int(os.environ.get("FAKE_EXIT") or 0)

    fixture = os.environ.get("FAKE_FIXTURE")
    action = refusal(tool, args)
    if fixture:
        with open(fixture) as f:
            lines = f.read().splitlines()
    elif action:
        reply = pick_reply(prompt_of(tool, args))
        lines = [json.dumps(e) for e in refused_events(reply, f"fake-{tool}-1", action)]
        sys.stderr.write(f'jetski: no output produced — a tool required the "{action}" permission '
                         "that headless mode cannot prompt for, so it was auto-denied. "
                         "Alternatively, re-run with --dangerously-skip-permissions.\n")
        sys.stderr.flush()
    elif tool == "codex":
        reply = pick_reply(prompt_of(tool, args))
        lines = [json.dumps(e) for e in codex_events(reply, *codex_session(args, reply))]
    else:
        reply = pick_reply(prompt_of(tool, args))
        lines = [json.dumps(e) for e in EVENTS[tool](reply, f"fake-{tool}-1")]

    def record_child(child):
        # Zombies no longer have an environ. Keep their pids for test cleanup.
        if os.environ.get("FAKE_LOG"):
            with open(os.environ["FAKE_LOG"] + ".children", "a") as f:
                print(child.pid, file=f)

    if os.environ.get("FAKE_STUBBORN_CHILD"):
        child = subprocess.Popen(
            [sys.executable, "-c", "import signal, sys, time; "
             "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
             "print('ready', flush=True); time.sleep(float(sys.argv[1]))",
             os.environ["FAKE_STUBBORN_CHILD"], "fake-stubborn"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        record_child(child)
        with child.stdout as ready:
            if not select.select([ready], [], [], 5)[0] or not os.read(ready.fileno(), 6):
                raise RuntimeError("stubborn child did not install its signal handler")

    if os.environ.get("FAKE_GRANDCHILD"):
        env = os.environ.copy()
        if env.get("FAKE_CLEAN_ENV"):
            env.pop("TRIO_JOB", None)
            env.pop("TRIO_HOME", None)
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; time.sleep(float(sys.argv[1]))",
             os.environ["FAKE_GRANDCHILD"], "fake-grandchild"],
            stdin=subprocess.DEVNULL, start_new_session=True, env=env)
        record_child(child)

    if not fixture and reply.get("delegate"):
        delegate(reply["delegate"])
    if not fixture and reply.get("wait_for"):
        with open(os.environ["FAKE_LOG"] + ".children", "a") as f:
            print(os.getppid(), os.getpid(), sep="\n", file=f)
        wait_for_file(reply["wait_for"])

    delay = float(os.environ.get("FAKE_DELAY") or 0)
    for line in lines:
        if delay:
            time.sleep(delay)
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    time.sleep(float(os.environ.get("FAKE_LINGER") or 0))
    return 0 if action and not fixture else int(os.environ.get("FAKE_EXIT") or 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
