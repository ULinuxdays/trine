import contextlib
import io
import json
import time

from helpers import TrioTestCase
from lookalike import LookAlikes
from triolib import __version__
from triolib.config import load_config
from triolib.jobs import Jobs
from triolib.mcp_server import _HANDLERS, PROTOCOLS, RESULT_LIMIT, TOOLS, handle, serve
from triolib.store import Store

WORKER_REFUSAL = "this agent is a trio worker (depth 1); workers cannot start jobs or teams"
NAMES = {"team_start", "delegate", "wait", "reply", "board_post", "board_read", "status",
         "cancel"}


class McpTestCase(TrioTestCase):
    def setUp(self):
        super().setUp()
        self.write_config(top_toml="wait_seconds = 0.2")
        self.store = Store()
        self.addCleanup(self.store.close)
        self.spawn = LookAlikes(self)
        self.jobs = self.make()
        self.ctx = {"depth": 0, "run": None, "job": None, "caller": "codex"}

    def make(self, depth=0):
        return Jobs(store=self.store, config=load_config(), spawn=self.spawn, depth=depth)

    def request(self, method, params=None, msg_id=1, jobs=None, ctx=None):
        msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            msg["params"] = params
        return handle(msg, jobs or self.jobs, ctx or self.ctx)

    def call(self, name, args=None, jobs=None, ctx=None):
        reply = self.request("tools/call", {"name": name, "arguments": args or {}},
                             jobs=jobs, ctx=ctx)
        result = reply["result"]
        self.assertEqual([c["type"] for c in result["content"]], ["text"])
        return result["isError"], result["content"][0]["text"]

    def ok(self, name, args=None, **kw):
        is_error, text = self.call(name, args, **kw)
        self.assertFalse(is_error, text)
        return text

    def refused(self, name, args=None, **kw):
        is_error, text = self.call(name, args, **kw)
        self.assertTrue(is_error, text)
        return text

    def run_and_job(self):
        self.ok("team_start", {"mode": "lead"})
        return json.loads(self.ok("delegate", {"run": "r1", "tool": "claude", "task": "do x"}))


class ProtocolTests(McpTestCase):
    def test_initialize(self):
        reply = self.request("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(reply["id"], 1)
        self.assertEqual(reply["jsonrpc"], "2.0")
        result = reply["result"]
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertEqual(result["capabilities"], {"tools": {}})
        self.assertEqual(result["serverInfo"], {"name": "trio", "version": __version__})
        self.assertEqual(__version__, "0.1.0")

    def test_initialize_unknown_version(self):
        reply = self.request("initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(PROTOCOLS[0], "2025-06-18")
        reply = self.request("initialize", {"protocolVersion": ["x"]})
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(self.request("initialize")["result"]["protocolVersion"], "2025-06-18")

    def test_tools_list(self):
        tools = self.request("tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, NAMES)
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_notification_gets_no_reply(self):
        self.assertIsNone(handle({"jsonrpc": "2.0", "method": "notifications/initialized"},
                                 self.jobs, self.ctx))
        self.assertIsNone(handle({"jsonrpc": "2.0", "method": "nope"}, self.jobs, self.ctx))

    def test_unknown_method(self):
        reply = handle({"jsonrpc": "2.0", "id": 1, "method": "nope"}, self.jobs, self.ctx)
        self.assertEqual(reply["error"]["code"], -32601)
        self.assertEqual(reply["id"], 1)

    def test_ping(self):
        self.assertEqual(self.request("ping")["result"], {})

    def test_bad_request_shapes(self):
        for msg in ([1, 2], "x", 3, None):
            reply = handle(msg, self.jobs, self.ctx)
            self.assertEqual(reply["error"]["code"], -32600)
            self.assertIsNone(reply["id"])
        for msg in ({"id": 4}, {"id": 4, "method": 7}):
            reply = handle(msg, self.jobs, self.ctx)
            self.assertEqual((reply["error"]["code"], reply["id"]), (-32600, 4))

    def test_bad_tools_call_params(self):
        for params in ([], "x", {"arguments": {}}, {"name": 3}):
            reply = self.request("tools/call", params)
            self.assertEqual(reply["error"]["code"], -32602, params)
        self.assertEqual(self.request("tools/call")["error"]["code"], -32602)

    def test_arguments_must_be_an_object(self):
        reply = self.request("tools/call", {"name": "status", "arguments": [1]})
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("arguments", reply["result"]["content"][0]["text"])

    def test_unknown_tool(self):
        text = self.refused("nope")
        self.assertIn("nope", text)


class SchemaTests(McpTestCase):
    def test_every_schema_is_strict_and_described(self):
        for tool in TOOLS:
            schema = tool["inputSchema"]
            self.assertIs(schema["additionalProperties"], False, tool["name"])
            self.assertTrue(tool["description"].strip())
            self.assertLessEqual(set(schema["required"]), set(schema["properties"]))
            for name, prop in schema["properties"].items():
                self.assertTrue(prop["description"].strip(), (tool["name"], name))

    def test_every_tool_has_a_handler(self):
        self.assertEqual(set(_HANDLERS), {t["name"] for t in TOOLS})

    def test_required_lists(self):
        required = {t["name"]: set(t["inputSchema"]["required"]) for t in TOOLS}
        self.assertEqual(required, {
            "team_start": {"mode"}, "delegate": {"run", "tool", "task"}, "wait": {"jobs"},
            "reply": {"job", "message"}, "board_post": {"body"}, "board_read": set(),
            "status": set(), "cancel": {"job"}})

    def test_every_required_argument_is_enforced(self):
        for tool in TOOLS:
            for name in tool["inputSchema"]["required"]:
                text = self.refused(tool["name"], {})
                self.assertIn(name, text)

    def test_unknown_argument_refused(self):
        for tool in TOOLS:
            text = self.refused(tool["name"], {"bogus": 1})
            self.assertIn("bogus", text)

    def test_wrong_types_are_refused_by_name(self):
        cases = [
            ("team_start", {"mode": ""}, "mode"),
            ("team_start", {"mode": 3}, "mode"),
            ("team_start", {"mode": "lead", "cap": 1.5}, "cap"),
            ("team_start", {"mode": "lead", "cap": True}, "cap"),
            ("team_start", {"mode": "lead", "workers": "codex"}, "workers"),
            ("team_start", {"mode": "lead", "workers": [3]}, "workers"),
            ("delegate", {"run": "r1", "tool": "", "task": "x"}, "tool"),
            ("delegate", {"run": "r1", "tool": "codex", "task": "x", "read_only": 1},
             "read_only"),
            ("delegate", {"run": "r1", "tool": "codex", "task": "x", "tier": "huge"}, "tier"),
            ("wait", {"jobs": []}, "jobs"),
            ("wait", {"jobs": "j1"}, "jobs"),
            ("wait", {"jobs": [""]}, "jobs"),
            ("wait", {"jobs": ["j1"] * 21}, "jobs"),
            ("wait", {"jobs": ["j1"], "seconds": -1}, "seconds"),
            ("wait", {"jobs": ["j1"], "seconds": "5"}, "seconds"),
            ("board_read", {"run": "r1", "since": -1}, "since"),
            ("board_read", {"run": "r1", "since": False}, "since"),
            ("cancel", {"job": None}, "job"),
        ]
        for name, args, arg in cases:
            text = self.refused(name, args)
            self.assertIn(f"'{arg}'", text, (name, args))


class TeamStartTests(McpTestCase):
    def test_team_start(self):
        text = self.ok("team_start", {"mode": "lead"})
        for word in ("r1", "claude", "antigravity"):
            self.assertIn(word, text)
        run = self.store.get_run("r1")
        self.assertEqual(run["manager"], "codex")   # the caller manages
        self.assertEqual(run["spend"], "low")

    def test_team_start_options(self):
        self.ok("team_start", {"mode": "pair", "spend": "medium", "task": "t", "cap": "500k",
                               "manager": "claude", "workers": ["agy"],
                               "cwd": str(self.tmp)})
        run = self.store.get_run("r1")
        self.assertEqual((run["ceiling"], run["manager"], run["cwd"], run["task"]),
                         (500000, "claude", str(self.tmp), "t"))
        self.assertEqual(run["workers"], ["antigravity", "antigravity"])

    def test_bad_mode_and_cap(self):
        self.assertIn("nope", self.refused("team_start", {"mode": "nope"}))
        self.assertIn("lots", self.refused("team_start", {"mode": "lead", "cap": "lots"}))


class DelegateWaitTests(McpTestCase):
    def test_delegate(self):
        job = self.run_and_job()
        self.assertEqual(job, {"job": "j1", "tool": "claude", "role": "worker", "tier": "low",
                               "cap": 102000})
        job = json.loads(self.ok("delegate", {"run": "r1", "tool": "agy", "task": "y",
                                              "role": "checker", "tier": "max",
                                              "read_only": True}))
        self.assertEqual((job["role"], job["tool"], job["tier"]),
                         ("checker", "antigravity", "medium"))
        self.assertIn("medium", job["note"])

    def test_delegate_refusals(self):
        self.ok("team_start", {"mode": "lead"})
        text = self.refused("delegate", {"run": "r1", "tool": "codex"})
        self.assertIn("task", text)
        self.refused("delegate", {"run": "r1", "tool": "codex", "task": "x", "role": "manager"})
        self.assertIn("r9", self.refused("delegate", {"run": "r9", "tool": "codex",
                                                      "task": "x"}))
        self.assertIn("gpt", self.refused("delegate", {"run": "r1", "tool": "gpt",
                                                       "task": "x"}))

    def test_wait_truncates_long_answers(self):
        self.run_and_job()
        self.store.update_job("j1", status="done", result="x" * 13000)
        self.store.post("r1", "user", "hello")
        out = json.loads(self.ok("wait", {"jobs": ["j1"]}))
        job = out["jobs"][0]
        self.assertLessEqual(len(job["text"]), RESULT_LIMIT + 80)
        self.assertTrue(job["text"].endswith("trio log j1)"))
        self.assertEqual((job["job"], job["tool"], job["status"], job["tier"], job["used"]),
                         ("j1", "claude", "done", "low", 0))
        self.assertNotIn("structured", job)
        self.assertNotIn("error", job)
        self.assertEqual(out["board"], [{"id": 1, "sender": "user", "to": None,
                                         "body": "hello"}])

    def test_wait_short_answer_structured_error_and_board(self):
        self.run_and_job()
        self.store.update_job("j1", status="failed", result="short", structured={"a": 1},
                              error="boom")
        for i in range(7):
            self.store.post("r1", "user", f"m{i}")
        out = json.loads(self.ok("wait", {"jobs": ["j1"], "seconds": 0}))
        job = out["jobs"][0]
        self.assertEqual((job["text"], job["structured"], job["error"]),
                         ("short", {"a": 1}, "boom"))
        self.assertEqual([m["body"] for m in out["board"]], ["m2", "m3", "m4", "m5", "m6"])

    def test_wait_is_capped_at_wait_seconds(self):
        self.run_and_job()   # a look-alike runner keeps it queued and alive
        began = time.monotonic()
        out = json.loads(self.ok("wait", {"jobs": ["j1"], "seconds": 9999}))
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(out["jobs"][0]["status"], "queued")
        self.assertNotIn("text", out["jobs"][0])

    def test_wait_unknown_job(self):
        self.assertIn("j9", self.refused("wait", {"jobs": ["j9"]}))

    def test_reply_and_cancel(self):
        self.run_and_job()
        self.store.update_job("j1", status="done", session_id="s1")
        job = json.loads(self.ok("reply", {"job": "j1", "message": "more"}))
        self.assertEqual((job["job"], job["tool"], job["role"]), ("j2", "claude", "worker"))
        out = json.loads(self.ok("cancel", {"job": "j1"}))
        self.assertEqual(out, {"job": "j1", "status": "done"})
        self.assertIn("still", self.refused("reply", {"job": "j1", "message": "again"}))


class WorkerTests(McpTestCase):
    def test_worker_cannot_delegate_but_can_post(self):
        self.run_and_job()
        self.store.update_job("j1", tool="codex")
        ctx = {"depth": 1, "run": "r1", "job": "j1", "caller": "claude"}
        worker = self.make(depth=1)
        text = self.refused("delegate", {"run": "r1", "tool": "claude", "task": "x"},
                            jobs=worker, ctx=ctx)
        self.assertEqual(text, WORKER_REFUSAL)
        self.assertEqual(self.ok("board_post", {"body": "hi"}, jobs=worker, ctx=ctx),
                         "posted #1")
        self.assertEqual(self.store.messages("r1")[0]["sender"], "codex:j1")
        out = json.loads(self.ok("board_read", {}, jobs=worker, ctx=ctx))
        self.assertEqual(out["messages"][0]["body"], "hi")
        self.assertIn("r1: used", self.ok("status", {}, jobs=worker, ctx=ctx))

    def test_worker_cannot_start_teams_or_reply(self):
        self.run_and_job()
        self.store.update_job("j1", status="done", session_id="s1")
        ctx = {"depth": 1, "run": "r1", "job": "j1", "caller": "claude"}
        worker = self.make(depth=1)
        self.assertEqual(self.refused("team_start", {"mode": "lead"}, jobs=worker, ctx=ctx),
                         WORKER_REFUSAL)
        self.assertEqual(self.refused("reply", {"job": "j1", "message": "m"}, jobs=worker,
                                      ctx=ctx), WORKER_REFUSAL)


class WorkerConfinementTests(McpTestCase):
    """A worker's server may touch only the worker's own run."""
    OTHER = "this agent is a trio worker in run r1; it cannot use run r2"

    def setUp(self):
        super().setUp()
        self.run_and_job()                     # r1, j1 (the worker's own job)
        self.ok("team_start", {"mode": "pair"})
        self.ok("delegate", {"run": "r2", "tool": "codex", "task": "other"})   # j2 in r2
        self.store.post("r2", "user", "r2 note")
        self.worker = self.make(depth=1)
        self.ctx1 = {"depth": 1, "run": "r1", "job": "j1", "caller": "claude"}

    def as_worker(self, name, args, ctx=None):
        return self.call(name, args, jobs=self.worker, ctx=ctx or self.ctx1)

    def test_other_run_is_refused(self):
        for name, args in [("board_post", {"run": "r2", "body": "planted"}),
                           ("board_read", {"run": "r2"}),
                           ("status", {"run": "r2"}),
                           ("wait", {"jobs": ["j1", "j2"], "seconds": 0})]:
            self.assertEqual(self.as_worker(name, args), (True, self.OTHER), name)
        self.assertEqual([m["body"] for m in self.store.messages("r2")], ["r2 note"])

    def test_cancel_is_refused(self):
        for job in ("j1", "j2"):
            self.assertEqual(self.as_worker("cancel", {"job": job}), (
                True, "this agent is a trio worker (depth 1); workers cannot cancel jobs"))
            self.assertEqual(self.store.get_job(job)["status"], "queued")

    def test_own_run_still_works(self):
        for run in ({"run": "r1"}, {}):
            self.assertFalse(self.as_worker("board_post", dict(run, body="ok"))[0])
            self.assertFalse(self.as_worker("board_read", run)[0])
            self.assertFalse(self.as_worker("status", run)[0])
        self.store.update_job("j1", status="done")
        self.assertFalse(self.as_worker("wait", {"jobs": ["j1"], "seconds": 0})[0])

    def test_unknown_own_run_is_refused(self):
        ctx = dict(self.ctx1, run=None)
        for name, args in [("board_post", {"run": "r1", "body": "x"}), ("board_read", {}),
                           ("status", {}), ("wait", {"jobs": ["j1"], "seconds": 0}),
                           ("cancel", {"job": "j1"})]:
            self.assertEqual(self.as_worker(name, args, ctx=ctx),
                             (True, "this agent is a trio worker but its run is unknown"), name)

    def test_depth_zero_is_not_confined(self):
        ctx = dict(self.ctx, run="r1")
        for name, args in [("board_post", {"run": "r2", "body": "fine"}),
                           ("board_read", {"run": "r2"}), ("status", {"run": "r2"}),
                           ("wait", {"jobs": ["j1", "j2"], "seconds": 0}),
                           ("cancel", {"job": "j2"})]:
            is_error, text = self.call(name, args, ctx=ctx)
            self.assertFalse(is_error, (name, text))
        self.assertEqual(self.store.get_job("j2")["status"], "cancelled")


class BoardTests(McpTestCase):
    def test_post_and_read(self):
        self.ok("team_start", {"mode": "lead"})
        self.assertEqual(self.ok("board_post", {"run": "r1", "body": "a", "to": "claude"}),
                         "posted #1")
        self.ok("board_post", {"run": "r1", "body": "ünï ✓"},
                ctx=dict(self.ctx, caller=None))
        out = self.ok("board_read", {"run": "r1"})
        self.assertIn("ünï ✓", out)
        self.assertNotIn(", ", out)
        self.assertEqual(json.loads(out)["messages"], [
            {"id": 1, "sender": "codex", "to": "claude", "body": "a"},
            {"id": 2, "sender": "user", "to": None, "body": "ünï ✓"}])
        since = json.loads(self.ok("board_read", {"run": "r1", "since": 1}))
        self.assertEqual([m["id"] for m in since["messages"]], [2])

    def test_board_needs_an_existing_run(self):
        self.assertIn("run", self.refused("board_post", {"body": "a"}))
        self.assertIn("run", self.refused("board_read", {}))
        self.assertIn("r9", self.refused("board_post", {"run": "r9", "body": "a"}))
        self.assertIn("r9", self.refused("board_read", {"run": "r9"}))

    def test_body_limit(self):
        self.ok("team_start", {"mode": "lead"})
        self.ok("board_post", {"run": "r1", "body": "x" * 4000})
        self.assertIn("body", self.refused("board_post", {"run": "r1", "body": "x" * 4001}))


class StatusTests(McpTestCase):
    def test_status(self):
        self.ok("team_start", {"mode": "lead"})
        self.ok("team_start", {"mode": "pair"})
        text = self.ok("status")
        lines = text.split("\n")
        self.assertEqual(lines[-2:], ["r2: used 0 of 300k", "r1: used 0 of 300k"])
        data = json.loads("\n".join(lines[:-2]))
        self.assertEqual([r["id"] for r in data["runs"]], ["r2", "r1"])
        one = self.ok("status", {"run": "r1"}).split("\n")
        self.assertEqual(one[-1], "r1: used 0 of 300k")
        self.assertIn("r9", self.refused("status", {"run": "r9"}))


class FailureTests(McpTestCase):
    def test_internal_error_does_not_escape(self):
        class Broken:
            def __getattr__(self, name):
                raise KeyError("gone")
        is_error, text = self.call("status", {}, jobs=Broken())
        self.assertTrue(is_error)
        self.assertEqual(text, "internal error: KeyError: 'gone'")


class ServeTests(McpTestCase):
    def serve(self, text):
        out = io.BytesIO()
        serve(io.BytesIO(text.encode("utf-8")), out)
        raw = out.getvalue().decode("ascii")
        self.assertTrue(raw.endswith("\n") or raw == "")
        return [json.loads(line) for line in raw.splitlines()]

    def init_line(self, msg_id=1):
        return json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": "initialize",
                           "params": {"protocolVersion": "2025-06-18"}}) + "\n"

    def test_parse_error_then_initialize(self):
        replies = self.serve("not json\n" + self.init_line())
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertIsNone(replies[0]["id"])
        self.assertEqual(replies[1]["result"]["serverInfo"]["name"], "trio")

    def test_blank_lines_notifications_and_bad_bytes(self):
        out = io.BytesIO()
        data = (b"\n  \n" + b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                + b"\xff\xfe\n" + b"[1]\n" + b'{"id":1,"x":NaN}\n' + self.init_line(2).encode())
        serve(io.BytesIO(data), out)
        replies = [json.loads(line) for line in out.getvalue().decode("ascii").splitlines()]
        self.assertEqual([r.get("error", {}).get("code") for r in replies],
                         [-32700, -32600, -32700, None])
        self.assertEqual(replies[-1]["id"], 2)

    def test_any_string_is_safe_to_write(self):
        def call(msg_id, name, args):
            return json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
                               "params": {"name": name, "arguments": args}}) + "\n"
        replies = self.serve(call(1, "\ud800x", {})
                             + call(2, "team_start", {"mode": "lead", "task": "\ud800"})
                             + call(3, "team_start", {"mode": "lead", "task": "✓"}))
        texts = [r["result"]["content"][0]["text"] for r in replies]
        self.assertEqual([r["result"]["isError"] for r in replies], [True, True, False])
        self.assertIn("\ud800x", texts[0])
        self.assertIn("'task'", texts[1])
        self.assertIn("trio run r1", texts[2])

    def test_broken_config_is_reported_not_raised(self):
        self.config_file.write_text("wait_seconds = -1\n")
        call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "status", "arguments": {}}}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            replies = self.serve(self.init_line() + json.dumps(call) + "\n")
        self.assertIn("wait_seconds", err.getvalue())
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "trio")
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertIn("wait_seconds", replies[1]["result"]["content"][0]["text"])
