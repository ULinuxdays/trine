import contextlib
import datetime
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from helpers import TrioTestCase, damage_database
from lookalike import LookAlikes, fake_runner
from triolib import __version__
from triolib.config import DEFAULTS, load_config
from triolib.jobs import Jobs
from triolib.mcp_server import _HANDLERS, PROTOCOLS, RESULT_LIMIT, TOOLS, handle, serve
from triolib.store import Store
from triolib.usage import Usage

WORKER_REFUSAL = ("this agent is a trio worker (depth 1); trio's tools are not available to "
                  "workers. Put anything your teammates need under \"NOTES FOR TEAMMATES:\" at "
                  "the end of your answer.")
REPO = Path(__file__).resolve().parent.parent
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

    def test_capability_probes_get_empty_lists(self):
        want = {"resources/list": {"resources": []},
                "resources/templates/list": {"resourceTemplates": []},
                "prompts/list": {"prompts": []}}
        worker = self.make(depth=1)
        for method, result in want.items():
            self.assertEqual(self.request(method)["result"], result, method)
            self.assertEqual(self.request(method, jobs=worker, ctx={**self.ctx, "depth": 1})
                             ["result"], result, method)
        self.assertEqual(self.request("resources/read")["error"]["code"], -32601)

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

    def test_board_read_describes_unreachable_messages(self):
        [read] = [t for t in TOOLS if t["name"] == "board_read"]
        self.assertIn("Older messages cannot be read through this tool", read["description"])

    def test_spend_names_the_levels(self):
        [start] = [t for t in TOOLS if t["name"] == "team_start"]
        self.assertIn("low, medium, high or max", start["inputSchema"]["properties"]["spend"]
                      ["description"])

    def test_wait_says_it_returns_early(self):
        [wait] = [t for t in TOOLS if t["name"] == "wait"]
        self.assertIn(f"Returns after at most {DEFAULTS['wait_seconds']} seconds even if jobs "
                      "are still running: call it again until no job is queued or running.",
                      wait["description"])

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
    def test_deleted_folder(self):
        with mock.patch("os.getcwd", side_effect=FileNotFoundError):
            failed, text = self.call("team_start", {"mode": "pair"})
        self.assertTrue(failed)
        self.assertIn("specify an absolute working folder", text)

    def test_team_start(self):
        text = self.ok("team_start", {"mode": "lead"})
        for word in ("r1", "claude", "antigravity"):
            self.assertIn(word, text)
        run = self.store.get_run("r1")
        self.assertEqual(run["manager"], "codex")   # the caller manages
        self.assertEqual(run["spend"], "low")

    def test_the_role_sheet_says_whether_jobs_get_skills(self):
        self.assertIn("subagents per job: none\nskills in jobs: off\n",
                      self.ok("team_start", {"mode": "lead"}))
        self.assertIn("skills in jobs: on\n",
                      self.ok("team_start", {"mode": "lead", "spend": "high"}))

    def test_team_task_byte_limit(self):
        task = "€" * 40000
        reason = self.refused("team_start", {"mode": "lead", "task": task + "x"})
        self.assertEqual(len(reason.splitlines()), 1)
        self.assertIn("120000", reason)
        self.assertFalse(self.store.list_runs())
        self.ok("team_start", {"mode": "lead", "task": task})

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

    def test_delegate_as_manager(self):
        self.run_and_job()
        job = json.loads(self.ok("delegate", {"run": "r1", "tool": "claude", "task": "plan it",
                                              "role": "manager"}))
        self.assertEqual((job["role"], job["tier"]), ("manager", "medium"))
        self.assertIs(self.store.get_job(job["job"])["read_only"], True)
        self.store.update_job("j1", status="done")
        job = json.loads(self.ok("delegate", {"run": "r1", "tool": "codex", "task": "merge",
                                              "role": "manager", "tier": "max"}))
        self.assertEqual(job["tier"], "medium")

    def test_delegate_board_flag(self):
        self.ok("team_start", {"mode": "council"})
        self.store.post("r1", "user", "earlier answer")
        self.ok("delegate", {"run": "r1", "tool": "codex", "task": "q", "board": False})
        self.ok("delegate", {"run": "r1", "tool": "claude", "task": "q"})
        hidden, shown = (self.store.get_job(j)["prompt"] for j in ("j1", "j2"))
        self.assertIn("(not shown for this job)", hidden)
        self.assertNotIn("earlier answer", hidden)
        self.assertIn("[user] earlier answer", shown)
        text = self.refused("delegate", {"run": "r1", "tool": "codex", "task": "q",
                                         "board": "no"})
        self.assertIn("'board'", text)

    def test_delegate_refusals(self):
        self.ok("team_start", {"mode": "lead"})
        text = self.refused("delegate", {"run": "r1", "tool": "codex"})
        self.assertIn("task", text)
        self.assertIn("one of worker, checker, manager",
                      self.refused("delegate", {"run": "r1", "tool": "codex", "task": "x",
                                                "role": "boss"}))
        self.assertIn("r9", self.refused("delegate", {"run": "r9", "tool": "codex",
                                                      "task": "x"}))
        self.assertIn("gpt", self.refused("delegate", {"run": "r1", "tool": "gpt",
                                                       "task": "x"}))

    def test_wait_bounds_structured_and_old_errors(self):
        self.run_and_job()
        self.store.update_job("j1", status="failed", result="answer",
                              structured={"a": "x" * RESULT_LIMIT}, error="e" * 20000)
        job = json.loads(self.ok("wait", {"jobs": ["j1"]}))["jobs"][0]
        self.assertNotIn("structured", job)
        self.assertIn("structured", job["note"])
        self.assertIn("JSON is in the raw output file whose path trio log j1 prints",
                      job["note"])
        self.assertEqual(job["text"], "answer")
        self.assertLessEqual(len(job["error"]), 500)
        self.assertIn("truncated", job["error"])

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

    def test_wait_returns_answers_without_their_notes(self):
        self.run_and_job()
        self.store.update_job("j1", status="done",
                              result="Four\n\nNOTES FOR TEAMMATES:\nNone.")
        out = json.loads(self.ok("wait", {"jobs": ["j1"]}))
        self.assertEqual(out["jobs"][0]["text"], "Four")
        self.assertIn("NOTES FOR TEAMMATES:", self.store.get_job("j1")["result"])

    def test_wait_leaves_out_text_when_only_notes_remain(self):
        self.run_and_job()
        self.store.update_job("j1", status="done", result="NOTES FOR TEAMMATES:\nuse port 9")
        out = json.loads(self.ok("wait", {"jobs": ["j1"]}))
        self.assertNotIn("text", out["jobs"][0])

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


class CancelNoteTests(McpTestCase):
    def test_cancel_of_a_running_job_says_it_ends_soon(self):
        self.run_and_job()
        self.store.update_job("j1", status="running")
        out = json.loads(self.ok("cancel", {"job": "j1"}))
        self.assertEqual(out, {"job": "j1", "status": "running",
                               "note": "cancel requested; the job ends within a few seconds"})


class BadInputTests(McpTestCase):
    def test_blank_text(self):
        self.run_and_job()
        self.store.update_job("j1", status="done", session_id="s1")
        for text in ("", "   "):
            for name, field, args in (("delegate", "task", {"run": "r1", "tool": "claude"}),
                                      ("reply", "message", {"job": "j1"})):
                with self.subTest(name=name, text=text):
                    error = self.refused(name, {**args, field: text})
                    self.assertIn(field, error)
                    self.assertEqual(len(error.splitlines()), 1)
        self.assertEqual(len(self.store.list_jobs("r1")), 1)

    def test_huge_wait(self):
        self.assertEqual(self.refused("wait", {"jobs": ["j9"], "seconds": 10**400}),
                         "no such job j9")


    def test_ids_with_digits_that_are_not_ascii(self):
        self.run_and_job()
        self.assertEqual(self.refused("status", {"run": "r²"}), "no such run r²")
        self.assertEqual(self.refused("cancel", {"job": "j²"}), "no such job j²")
        self.assertEqual(self.refused("wait", {"jobs": ["j\u0661"]}), "no such job j\u0661")

    def test_padded_ids_answer_like_ids_that_do_not_exist(self):
        self.run_and_job()
        self.store.update_job("j1", status="done", session_id="s1")
        for run_id in ("r01", "r001"):
            self.assertEqual(self.refused("delegate", {"run": run_id, "tool": "codex",
                                                       "task": "t"}), f"no such run {run_id}")
            self.assertEqual(self.refused("status", {"run": run_id}), f"no such run {run_id}")
            self.assertEqual(self.refused("board_post", {"run": run_id, "body": "a"}),
                             f"no such run {run_id}")
            self.assertEqual(self.refused("board_read", {"run": run_id}), f"no such run {run_id}")
            in_run = dict(self.ctx, run=run_id)   # the run named by the agent's environment
            self.assertEqual(self.refused("board_post", {"body": "a"}, ctx=in_run),
                             f"no such run {run_id}")
            self.assertEqual(self.refused("status", {}, ctx=in_run), f"no such run {run_id}")
        for job_id in ("j01", "j001"):
            self.assertEqual(self.refused("cancel", {"job": job_id}), f"no such job {job_id}")
            self.assertEqual(self.refused("wait", {"jobs": [job_id]}), f"no such job {job_id}")
            self.assertEqual(self.refused("reply", {"job": job_id, "message": "m"}),
                             f"no such job {job_id}")
        self.assertEqual([j["id"] for j in self.store.list_jobs("r1")], ["j1"])
        self.assertEqual(self.store.messages("r1"), [])

    def test_board_uses_the_stored_run_id(self):
        self.ok("team_start", {"mode": "lead"})
        get_run = self.store.get_run
        self.store.get_run = lambda run_id: get_run("r1" if run_id == "run-one" else run_id)
        self.ok("board_post", {"run": "run-one", "body": "a"})
        self.assertEqual([m["body"] for m in self.store.messages("r1")], ["a"])
        read = json.loads(self.ok("board_read", {"run": "run-one"}))
        self.assertEqual([m["body"] for m in read["messages"]], ["a"])

    def test_team_start_needs_an_existing_folder(self):
        missing = self.tmp / "missing"
        self.assertEqual(self.refused("team_start", {"mode": "lead", "cwd": str(missing)}),
                         f"no such folder {missing}")
        self.assertEqual(self.store.list_runs(), [])

    def test_bad_token_counts(self):
        for cap in ("inf", "nan", "0.4"):
            self.assertIn("bad token count", self.refused("team_start", {"mode": "lead", "cap": cap}))


class WorkerTests(McpTestCase):
    """At worker depth the server offers no tools and refuses every call."""

    def setUp(self):
        super().setUp()
        self.run_and_job()                     # r1, j1 started at depth 0
        self.store.update_job("j1", session_id="s1")
        self.worker = self.make(depth=1)
        self.wctx = {"depth": 1, "run": "r1", "job": "j1", "caller": "claude"}

    def test_no_tools_listed(self):
        reply = self.request("tools/list", jobs=self.worker, ctx=self.wctx)
        self.assertEqual(reply["result"], {"tools": []})

    def test_every_call_is_refused(self):
        args = {"team_start": {"mode": "lead"},
                "delegate": {"run": "r1", "tool": "codex", "task": "x"},
                "wait": {"jobs": ["j1"], "seconds": 0},
                "reply": {"job": "j1", "message": "m"},
                "board_post": {"body": "planted"}, "board_read": {}, "status": {},
                "cancel": {"job": "j1"}, "nope": {"x": 1}}
        self.assertEqual(set(args) - {"nope"}, NAMES)
        for name, a in args.items():
            self.assertEqual(self.call(name, a, jobs=self.worker, ctx=self.wctx),
                             (True, WORKER_REFUSAL), name)
        self.assertEqual(self.store.messages("r1"), [])
        self.assertEqual([j["id"] for j in self.store.list_jobs("r1")], ["j1"])
        self.assertEqual(self.store.list_runs(5)[0]["id"], "r1")
        self.assertEqual(self.spawn.calls, ["j1"])
        self.assertEqual(self.store.get_job("j1")["status"], "queued")

    def test_initialize_and_ping_still_answer(self):
        reply = self.request("initialize", {"protocolVersion": "2025-06-18"},
                             jobs=self.worker, ctx=self.wctx)
        self.assertEqual(reply["result"]["serverInfo"]["name"], "trio")
        self.assertEqual(self.request("ping", jobs=self.worker, ctx=self.wctx)["result"], {})

    def test_depth_below_max_depth_has_the_tools(self):
        self.write_config(top_toml="wait_seconds = 0.2\nmax_depth = 2")
        deeper = self.make(depth=1)
        tools = self.request("tools/list", jobs=deeper, ctx=self.wctx)["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, NAMES)
        self.assertIn("trio run r2", self.ok("team_start", {"mode": "pair"}, jobs=deeper,
                                             ctx=self.wctx))

    def test_tool_descriptions_have_no_worker_wording(self):
        for tool in TOOLS:
            self.assertNotIn("worker can", tool["description"], tool["name"])
            self.assertNotIn("workers cannot", tool["description"], tool["name"])


class BoardTests(McpTestCase):
    def test_old_board_row_is_one_line_everywhere(self):
        self.ok("team_start", {"mode": "lead"})
        # Bypass post(), which cleans a new message before storing it.
        self.store.conn.execute(
            "INSERT INTO messages (run_id, sender, body, created) VALUES (?, ?, ?, ?)",
            ("r1", "user", "  a\r\nb\x1bc\x85d\u2028e  ", time.time()))
        self.ok("delegate", {"run": "r1", "tool": "claude", "task": "do x"})
        self.assertIn("[user] a b c d e", self.store.get_job("j1")["prompt"].splitlines())
        for name, args, key in (("board_read", {"run": "r1"}, "messages"),
                                ("wait", {"jobs": ["j1"], "seconds": 0}, "board")):
            with self.subTest(name=name):
                [message] = json.loads(self.ok(name, args))[key]
                self.assertEqual(message["body"], "a b c d e")

    def test_since_limit(self):
        self.ok("team_start", {"mode": "lead"})
        for value in (10**20, 1e300, 10**400):
            with self.subTest(value=value):
                text = self.refused("board_read", {"run": "r1", "since": value})
                self.assertEqual(text, "argument 'since' must be 9223372036854775807 or less")
        text = self.ok("board_read", {"run": "r1", "since": 2**63 - 1})
        self.assertEqual(json.loads(text)["messages"], [])


    def test_post_folds_controls_and_rejects_empty(self):
        self.ok("team_start", {"mode": "lead"})
        controls = "\x00\x07\x1b\r\n\t\x7f\x80\x9f\u2028\u2029"
        self.ok("board_post", {"run": "r1", "body": " a" + controls + "b   c "})
        self.assertIn("body", self.refused("board_post", {"run": "r1", "body": controls}))
        [msg] = self.store.messages("r1")
        self.assertEqual(msg["body"], "a b c")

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

    def test_recipient_alias_is_stored_as_the_team_tool(self):
        self.ok("team_start", {"mode": "lead", "workers": ["antigravity"]})
        for to in ("agy", " AGY "):
            self.ok("board_post", {"run": "r1", "body": "hi", "to": to})
        messages = json.loads(self.ok("board_read", {"run": "r1"}))["messages"]
        self.assertEqual([m["to"] for m in messages], ["antigravity", "antigravity"])

    def test_recipient_must_be_on_team(self):
        self.ok("team_start", {"mode": "lead", "workers": ["claude"]})
        for to in ("", "antigravity", "agy", "codex\nforged", "a" * 130000):
            with self.subTest(size=len(to)):
                error = self.refused("board_post", {"run": "r1", "body": "hi", "to": to})
                self.assertEqual(len(error.splitlines()), 1)
                self.assertLess(len(error), 200)
        self.assertFalse(self.store.messages("r1"))
        for to in ("claude", "codex"):
            self.ok("board_post", {"run": "r1", "body": "hi", "to": to})

    def test_board_read_limits_after_since(self):
        self.ok("team_start", {"mode": "lead"})
        for i in range(52):
            self.store.post("r1", "user", str(i))
        for since in (1, 2):
            out = json.loads(self.ok("board_read", {"run": "r1", "since": since}))
            self.assertEqual([m["id"] for m in out["messages"]], list(range(3, 53)))
            self.assertEqual(out.get("truncated", False), since == 1)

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

    def test_status_shortens_task_only_in_response(self):
        self.ok("team_start", {"mode": "lead", "task": "a" * 201})
        data = json.loads(self.ok("status").split("\n")[0])
        task = data["runs"][0]["task"]
        self.assertLessEqual(len(task), 200)
        self.assertIn("truncated", task)
        self.assertEqual(self.store.get_run("r1")["task"], "a" * 201)

    def test_status_shows_idle(self):
        self.ok("team_start", {"mode": "lead"})
        self.ok("team_start", {"mode": "lead"})
        self.ok("delegate", {"run": "r1", "tool": "claude", "task": "x", "role": "worker"})
        self.store.update_job("j1", status="running")
        shown = {r["id"]: r["status"]
                 for r in json.loads(self.ok("status").split("\n")[0])["runs"]}
        self.assertEqual(shown, {"r2": "idle", "r1": "active"})
        self.assertEqual(self.store.get_run("r2")["status"], "active")


class DayCeilingTests(McpTestCase):
    REFUSAL = ("today's ceiling is reached ({} of 500 tokens used today); it resets at "
               "midnight, or raise day_ceiling in the config")

    def setUp(self):
        super().setUp()
        self.write_config(top_toml="wait_seconds = 0.2\nday_ceiling = 500")
        self.jobs = self.make()
        # Every job counts as today's, whatever the wall clock does meanwhile.
        patcher = mock.patch("triolib.jobs.usage_period",
                             return_value=(datetime.date.max, 0.0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def spend(self, run_id, tokens):
        self.store.create_job(run_id=run_id, tool="codex", role="worker", tier="low",
                              status="done", usage=Usage(tokens, 0, 0))

    def test_team_start_is_refused(self):
        earlier = self.store.create_run(cwd=str(self.tmp), task="t")["id"]
        self.spend(earlier, 500)
        self.assertEqual(self.refused("team_start", {"mode": "lead"}), self.REFUSAL.format(500))
        self.assertEqual([r["id"] for r in self.store.list_runs()], [earlier])

    def test_delegate_and_reply_are_refused(self):
        job = self.run_and_job()
        self.store.update_job(job["job"], status="done", session_id="s1",
                              usage=Usage(499, 0, 0))
        self.ok("delegate", {"run": "r1", "tool": "codex", "task": "one under"})
        self.store.update_job("j2", status="done", session_id="s2", usage=Usage(1, 0, 0))
        self.assertEqual(self.refused("delegate", {"run": "r1", "tool": "codex", "task": "y"}),
                         self.REFUSAL.format(500))
        self.assertEqual(self.refused("reply", {"job": "j1", "message": "more"}),
                         self.REFUSAL.format(500))
        self.assertEqual(len(self.store.list_jobs("r1")), 2)


class ConfigReloadTests(McpTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("triolib.jobs.usage_period", return_value=(datetime.date.max, 0.0))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store.create_run(cwd=str(self.tmp), task="t")
        self.store.create_job(run_id="r1", tool="codex", role="worker", tier="low",
                              status="done", usage=Usage(500, 0, 0))

    def rewrite(self, text, same_time=False):
        stamp = self.config_file.stat().st_mtime_ns
        self.write_config(top_toml=text)
        if not same_time:
            stamp += 10**9
        os.utime(self.config_file, ns=(stamp, stamp))

    def session(self, *changes, name="team_start"):
        def requests():
            args = {"mode": "pair"} if name == "team_start" else {}
            for i, change in enumerate(changes):
                if change:
                    change()
                yield json.dumps({"id": i, "method": "tools/call",
                                  "params": {"name": name, "arguments": args}}).encode()

        out = io.BytesIO()
        with contextlib.redirect_stderr(io.StringIO()):
            serve(requests(), out)
        return [json.loads(line)["result"] for line in out.getvalue().splitlines()]

    def test_added_and_raised_ceiling(self):
        first, limited, raised = self.session(
            None, lambda: self.rewrite("day_ceiling = 500", same_time=True),
            lambda: self.rewrite("day_ceiling = 600"))
        self.assertFalse(first["isError"])
        self.assertTrue(limited["isError"])
        self.assertEqual(limited["content"][0]["text"], DayCeilingTests.REFUSAL.format(500))
        self.assertFalse(raised["isError"])

    def test_control_key_warning(self):
        result, = self.session(lambda: self.rewrite(r'"bad\u001b[31m\t\u007f\u009bkey" = 1'))
        self.assertIn("bad?[31m???key: unknown key", result["content"][-1]["text"])

    def test_bad_config_warns_until_fixed(self):
        self.rewrite("day_ceiling = 500")
        bad, still_bad, fixed = self.session(lambda: self.rewrite("wait_seconds = -1"),
                                             None, lambda: self.rewrite("day_ceiling = 600"))
        for result in (bad, still_bad):
            self.assertTrue(result["isError"])
            answer, warning = result["content"]
            self.assertEqual(answer["text"], DayCeilingTests.REFUSAL.format(500))
            self.assertEqual(warning, {"type": "text", "text": f"warning: {self.config_file}: "
                                      "wait_seconds: must be a number above 0 and at most 604800; "
                                      "the last config that loaded is still in use"})
        self.assertFalse(fixed["isError"])
        self.assertEqual(len(fixed["content"]), 1)

    def test_repaired_state_folder(self):
        blocked = self.tmp / "blocked"
        blocked.touch()
        with mock.patch.dict(os.environ, TRIO_HOME=str(blocked)):
            bad, fixed = self.session(None, blocked.unlink, name="status")
        self.assertTrue(bad["isError"])
        self.assertIn("state folder", bad["content"][0]["text"])
        self.assertFalse(fixed["isError"], fixed)
        self.assertTrue(blocked.is_dir())

    def test_initially_broken(self):
        self.rewrite("wait_seconds = -1")
        bad, fixed = self.session(None, lambda: self.rewrite(""))
        self.assertTrue(bad["isError"])
        self.assertFalse(fixed["isError"])

    def test_unchanged_config_read_once(self):
        with mock.patch("triolib.mcp_server.load_config", wraps=load_config) as load:
            self.session(None, None, name="status")
        load.assert_called_once()

    def test_temporary_stat_error_clears(self):
        info = self.config_file.stat()
        stamp = (info.st_mtime_ns, info.st_size)
        with mock.patch("triolib.mcp_server._stamp",
                        side_effect=[stamp, PermissionError("unreadable"), stamp]):
            bad, fixed = self.session(None, None, name="status")
        self.assertFalse(bad["isError"])
        self.assertIn("unreadable", bad["content"][1]["text"])
        self.assertEqual(len(fixed["content"]), 1)

    def test_deleted_config_uses_defaults(self):
        self.rewrite("weights.codex = 2")
        results = self.session(None, self.config_file.unlink, name="status")
        for result, used in zip(results, [1000, 500], strict=True):
            self.assertFalse(result["isError"])
            answer, = result["content"]
            self.assertEqual(json.loads(answer["text"].splitlines()[0])["runs"][0]["used"], used)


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

    def test_unusable_state_folder_is_reported_and_the_server_stays_up(self):
        state = self.tmp / "state-file"
        state.write_text("not a folder")
        os.environ["TRIO_HOME"] = str(state)
        call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "status", "arguments": {}}}
        with contextlib.redirect_stderr(io.StringIO()):
            replies = self.serve(json.dumps(call) + "\n" + self.init_line(4))
        self.assertTrue(replies[0]["result"]["isError"])
        text = replies[0]["result"]["content"][0]["text"]
        self.assertTrue(text.startswith(f"cannot use the state folder {state}: "), text)
        self.assertEqual(replies[1]["result"]["serverInfo"]["name"], "trio")

    def test_a_damaged_database_is_an_error_result_and_the_server_stays_up(self):
        self.store.create_run(cwd=str(self.tmp), task="t")
        self.store.close()
        damage_database(self.home / "trio.db")
        msgs = [{"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "status", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            replies = self.serve("".join(json.dumps(m) + "\n" for m in msgs))
        self.assertTrue(replies[0]["result"]["isError"])
        self.assertEqual(replies[0]["result"]["content"][0]["text"],
                         "the state database could not be used (database disk image is malformed)")
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]}, NAMES)
        self.assertEqual(err.getvalue(), "")

    def test_worker_with_an_unusable_state_folder_stays_up_and_refuses(self):
        state = self.tmp / "state-file"
        state.write_text("not a folder")
        os.environ.update(TRIO_HOME=str(state), TRIO_DEPTH="1", TRIO_JOB="j1")
        msgs = [json.loads(self.init_line(1)),
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "status", "arguments": {}}}]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            replies = self.serve("".join(json.dumps(m) + "\n" for m in msgs))
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "trio")
        self.assertEqual(replies[1]["result"], {"tools": []})
        self.assertEqual(replies[2]["result"]["content"][0]["text"], WORKER_REFUSAL)
        self.assertNotIn("Traceback", err.getvalue())

    def test_nested_worker_without_depth_gets_no_tools_even_if_run_lookup_fails(self):
        self.write_config(top_toml="max_depth = 2")
        inner = """from unittest import mock
import sys
from triolib.mcp_server import serve
request = sys.stdin.buffer.read()
serve([request])
with mock.patch("triolib.context._run_of", side_effect=OSError):
    serve([request])
"""
        outer = ("import os, subprocess, sys; "
                 "os.environ.pop('TRIO_DEPTH'); "
                 f"sys.exit(subprocess.run([sys.executable, '-c', {inner!r}]).returncode)")
        env = dict(os.environ, TRIO_DEPTH="1", PYTHONPATH=str(REPO))
        out = subprocess.run(fake_runner(self, outer), env=env,
                             input='{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n',
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        replies = [json.loads(line)["result"] for line in out.stdout.splitlines()]
        self.assertEqual(replies, [{"tools": []}, {"tools": []}])

    def test_worker_found_only_by_ancestry_with_an_unusable_state_folder(self):
        state = self.tmp / "state-file"
        state.write_text("not a folder")
        msgs = [{"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "status", "arguments": {}}}]
        inner = "from triolib.mcp_server import serve; serve()"
        outer = ("import subprocess, sys; "
                 f"sys.exit(subprocess.run([sys.executable, '-c', {inner!r}]).returncode)")
        env = {k: v for k, v in os.environ.items() if not k.startswith("TRIO_")}
        env.update(TRIO_HOME=str(state), PYTHONPATH=str(REPO))
        out = subprocess.run(fake_runner(self, outer), env=env,
                             input="".join(json.dumps(m) + "\n" for m in msgs),
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        replies = [json.loads(line) for line in out.stdout.splitlines()]
        self.assertEqual(replies[0]["result"], {"tools": []})
        self.assertEqual(replies[1]["result"]["content"][0]["text"], WORKER_REFUSAL)
        self.assertNotIn("Traceback", out.stderr)

    def test_broken_config_worker_uses_default_max_depth(self):
        self.config_file.write_text("wait_seconds = -1\n")
        os.environ["TRIO_DEPTH"] = "1"
        msgs = [{"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "status", "arguments": {}}}]
        with contextlib.redirect_stderr(io.StringIO()):
            replies = self.serve("".join(json.dumps(m) + "\n" for m in msgs))
        self.assertEqual(replies[0]["result"], {"tools": []})
        self.assertEqual(replies[1]["result"]["content"][0]["text"], WORKER_REFUSAL)
