import json
import unittest
from pathlib import Path

from helpers import FIXTURES
from triolib.adapters import JobSpec, ParseState, get_adapter
from triolib.adapters.base import as_int, parse_line
from triolib.config import MAX_TOKENS
from triolib.usage import Usage

SCHEMA = {"type": "object", "properties": {"filename": {"type": "string"}}}
NOTE = ('Your final message must be one JSON object that matches this JSON Schema. '
        'Give only the object: no code fence and no other text.\n'
        '{"type":"object","properties":{"filename":{"type":"string"}}}')
FORBIDDEN = ("--dangerously-skip-permissions", "--dangerously-bypass-approvals-and-sandbox",
             "bypassPermissions", "danger-full-access")
AGY_NOTE = ("This job cannot run shell commands or use tools that need approval: one attempt "
            "ends the job with no answer. Read files instead, and say what you could not check.")


def lines(name):
    return (FIXTURES / f"{name}.jsonl").read_text().splitlines()


def parse(tool, name, upto=None):
    adapter, state = get_adapter(tool), ParseState()
    for line in lines(name)[:upto]:
        adapter.feed(state, line)
    return state


class FixtureTests(unittest.TestCase):
    def test_default_environment_is_read_only(self):
        with self.assertRaises(TypeError):
            get_adapter("codex").env["TEST"] = "value"

    def test_claude_live_text_after_error_and_init(self):
        state = feed("claude", {"type": "result", "is_error": True, "result": "boom"},
                     {"type": "system", "subtype": "init"},
                     {"type": "assistant", "message": {"content": [
                         {"type": "text", "text": "partial"}]}})
        self.assertEqual(state.text, "partial")

    def test_claude_empty_success_cannot_restore_error(self):
        state = feed("claude", {"type": "result", "is_error": True, "result": "boom"},
                     {"type": "system", "subtype": "init"}, {"type": "result", "result": ""})
        self.assertEqual(state.error, "boom")
        self.assertEqual(state.text, "")

    def test_claude_env_is_read_only(self):
        with self.assertRaises(TypeError):
            get_adapter("claude").env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"

    def test_claude_stream(self):
        s = parse("claude", "claude-stream")
        self.assertEqual(s.text, "ok")
        self.assertEqual(s.session_id, "bd7a1ed1-058c-4562-b67e-0f5251380d3c")
        self.assertEqual(s.usage, Usage(17493, 11890, 113))
        self.assertTrue(s.finished)
        self.assertIsNone(s.error)

    def test_fixtures_have_no_absolute_home_paths(self):
        for path in FIXTURES.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                self.assertFalse(b"/home/" in data or b"/Users/" in data, path.name)

    def test_claude_notification_result_followed_by_init(self):
        events = [json.loads(line) for line in lines("claude-j143")]
        keys = json.loads(lines("claude-stream")[0]).keys()
        for init in (events[2], events[4]):
            self.assertEqual(init.keys(), keys)
            self.assertEqual((init["cwd"], init["original_cwd"]), ("/work", "/work"))
        early = parse("claude", "claude-j143", upto=4)
        self.assertEqual((early.text, early.usage), ("", Usage()))
        self.assertFalse(parse("claude", "claude-j143", upto=5).finished)
        self.assertEqual(parse("claude", "claude-j143", upto=6).text, "partial")
        final = parse("claude", "claude-j143")
        self.assertTrue(final.finished)
        self.assertEqual((final.text, final.usage), ("done", Usage(20, 0, 8)))

    def test_claude_assistant_reopens_turn_and_keeps_meter(self):
        first = {"type": "result", "result": "progress", "structured_output": {"old": True},
                 "session_id": "a", "usage": {"input_tokens": 50}, "is_error": True}
        message = {"type": "assistant", "message": {"id": "m", "usage": {"input_tokens": 5},
                   "content": [{"type": "text", "text": "still working"}]}}
        state = feed("claude", first, message)
        self.assertFalse(state.finished)
        self.assertEqual(state.usage, Usage(55))
        self.assertEqual((state.text, state.error), ("still working", "progress"))
        last = {"type": "result", "session_id": "b", "result": "done",
                "usage": {"input_tokens": 20, "output_tokens": 10}}
        state = feed("claude", first, message, last, {"type": "result", "result": "",
                                                     "num_turns": 0, "session_id": "c"})
        self.assertEqual((state.text, state.session_id, state.structured), ("done", "b", None))
        self.assertEqual(state.usage, Usage(70, 0, 10))
        self.assertIsNone(state.error)

    def test_claude_banks_each_turn(self):
        first = {"type": "result", "result": "progress", "usage": {"output_tokens": 100}}
        last = {"type": "result", "result": "done", "usage": {"output_tokens": 80}}
        self.assertEqual(feed("claude", first, last).usage, Usage(output=180))

        live = {"type": "assistant", "message": {"id": "m", "usage": {
            "input_tokens": 15, "output_tokens": 10}}}
        empty = {"type": "result", "num_turns": 0, "result": "", "usage": {}}
        self.assertEqual(feed("claude", empty, live, last).usage, Usage(15, 0, 80))
        self.assertEqual(feed("claude", live, first, live, last).usage, Usage(30, 0, 180))

    def test_claude_denial_does_not_request_retry(self):
        refused = {"type": "result", "result": "", "permission_denials": [{"tool_name": "Bash"}]}
        self.assertEqual(feed("claude", refused).denied, [])
        self.assertEqual(feed("claude", refused, {"type": "result", "result": "ok"}).denied, [])

    def test_claude_write_and_live_usage(self):
        s = parse("claude", "claude-write")
        self.assertTrue(s.text.startswith("I created `probe.txt`"))
        self.assertEqual(s.usage, Usage(12616, 36222, 133))
        early = parse("claude", "claude-write", upto=-1)
        self.assertGreater(early.usage.counted(), 0)
        self.assertFalse(early.finished)
        self.assertTrue(early.text.startswith("I created `probe.txt`"))

    def test_claude_resume_schema(self):
        s = parse("claude", "claude-resume-schema")
        self.assertEqual(s.structured, {"filename": "probe.txt"})
        self.assertEqual(s.usage, Usage(25722, 25563, 169))

    def test_codex_exec(self):
        s = parse("codex", "codex-exec")
        self.assertEqual(s.text, "ok")
        self.assertEqual(s.session_id, "01a265b1-fc60-72b2-b6bf-e6b096ea7d81")
        self.assertEqual(s.usage, Usage(3313, 11392, 5))
        self.assertTrue(s.finished)

    def test_codex_write(self):
        s = parse("codex", "codex-write")
        self.assertEqual(s.text, "Created `probe.txt` containing exactly `hi`.")
        self.assertEqual(s.usage, Usage(2162, 24576, 67))
        self.assertIsNone(s.structured)

    def test_codex_resume_schema(self):
        s = parse("codex", "codex-resume-schema")
        self.assertEqual(s.structured, {"filename": "probe.txt"})
        self.assertEqual(s.usage, Usage(16602, 24576, 83))

    def test_agy_stream(self):
        s = parse("agy", "agy-stream")
        self.assertEqual(s.text, "ok")
        self.assertEqual(s.session_id, "c0c6e540-d0b1-40d3-abf5-63529f1f9690")
        self.assertEqual(s.usage, Usage(9978, 0, 159))
        self.assertTrue(s.finished)

    def test_agy_write_and_partial_text(self):
        s = parse("agy", "agy-write")
        self.assertTrue(s.text.startswith("Created [probe.txt]"))
        self.assertEqual(s.usage, Usage(12334, 7730, 223))
        early = parse("agy", "agy-write", upto=-1)
        self.assertFalse(early.finished)
        self.assertTrue(early.text.startswith("Created [probe.txt]"))
        self.assertGreater(early.usage.counted(), 0)

    def test_agy_resume_schema(self):
        s = parse("agy", "agy-resume-schema")
        self.assertEqual(s.structured, {"filename": "probe.txt"})
        self.assertEqual(s.usage, Usage(11956, 7672, 179))


class RobustnessTests(unittest.TestCase):
    def test_junk_lines_change_nothing(self):
        for tool, name in (("claude", "claude-write"), ("codex", "codex-write"),
                           ("agy", "agy-write")):
            adapter, state = get_adapter(tool), ParseState()
            for line in lines(name)[:3]:
                adapter.feed(state, line)
            before = (state.session_id, state.text, state.structured, state.usage,
                      state.finished, state.error, json.dumps(state.scratch, default=str))
            for junk in ("not json", '{"type":"brand_new"}', "[1,2]", "", "42"):
                adapter.feed(state, junk)
            after = (state.session_id, state.text, state.structured, state.usage,
                     state.finished, state.error, json.dumps(state.scratch, default=str))
            self.assertEqual(before, after, tool)

    def test_errors(self):
        state = ParseState()
        get_adapter("claude").feed(state, json.dumps(
            {"type": "result", "is_error": True, "result": "bad", "usage": {}}))
        self.assertTrue(state.error)
        state = ParseState()
        get_adapter("codex").feed(state, '{"type":"turn.failed","error":{"message":"boom"}}')
        self.assertEqual(state.error, "boom")
        state = ParseState()
        get_adapter("agy").feed(state, json.dumps(
            {"event": "result", "result": {"status": "ERROR", "response": ""}}))
        self.assertTrue(state.error)


    def test_lone_surrogates_are_replaced_at_any_depth(self):
        depth = 900   # about as deep as the JSON parser goes
        line = '{"type":"result","result":"a\\ud83d","x":' + "[" * depth + '"\\udc00"' \
            + "]" * depth + "}"
        event = parse_line(line)
        self.assertEqual(event["result"], "a�")
        inner = event["x"]
        for _ in range(depth - 1):
            inner = inner[0]
        self.assertEqual(inner, ["�"])
        paired = parse_line('{"t":"\\ud83d\\ude00 \\\\ud83d"}')   # a pair, and escaped text
        self.assertEqual(paired, {"t": "\U0001F600 \\ud83d"})


class UsageFigureTests(unittest.TestCase):
    """A token count is a whole number from 0 to MAX_TOKENS, whatever the stream says."""

    def test_an_integer_too_long_to_convert_is_never_made_up_in_a_structured_answer(self):
        big = "9" * 4301
        lines = {
            "claude": '{"type":"result","result":"the answer","structured_output":'
                      f'{{"n":{big},"m":{"7" * 400}}},"usage":{{"input_tokens":{big}}}}}',
            "agy": '{"event":"result","result":{"status":"SUCCESS","response":"the answer",'
                   f'"structured_output":{{"n":[{big}],"m":{"7" * 400}}}}}}}',
        }
        for tool, line in lines.items():
            state = ParseState()
            get_adapter(tool).feed(state, line)
            self.assertEqual((state.text, state.finished), ("the answer", True), tool)
            self.assertIsNone(state.structured, tool)   # it cannot be kept as it came
        state = ParseState()
        get_adapter("claude").feed(state, lines["claude"])
        self.assertEqual(state.usage, Usage(MAX_TOKENS, 0, 0))
        state = ParseState()   # one that converts is kept exactly
        get_adapter("claude").feed(state, '{"type":"result","result":"x","structured_output":'
                                          f'{{"m":{"7" * 400}}}}}')
        self.assertEqual(state.structured, {"m": int("7" * 400)})
        state = ParseState()   # Codex reads its structured answer from the text
        get_adapter("codex").feed(state, json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": f'{{"n": {big}}}'}}))
        self.assertIsNone(state.structured)

    def test_as_int(self):
        for value, wanted in ((5, 5), (0, 0), (-1, 0), (-10 ** 9, 0), (MAX_TOKENS, MAX_TOKENS),
                              (MAX_TOKENS + 1, MAX_TOKENS), (10 ** 400, MAX_TOKENS),
                              (-10 ** 400, 0), ("12", 0), (1.5, 0), (None, 0), (True, 0),
                              ([3], 0)):
            self.assertEqual(as_int(value), wanted, value)

    def test_each_adapter_bounds_its_counts(self):
        big, neg = 10 ** 400, -10 ** 9
        lines = {
            "claude": [{"type": "assistant", "message": {"id": "m1", "usage": {
                "input_tokens": big, "cache_creation_input_tokens": neg,
                "cache_read_input_tokens": neg, "output_tokens": neg}}}],
            "codex": [{"type": "turn.completed", "usage": {
                "input_tokens": big, "cached_input_tokens": neg, "output_tokens": neg}}],
            "agy": [{"event": "step_update", "step_update": {
                "step_type": "agent_response", "step_index": 1, "state": "DONE",
                "usage": {"input_tokens": big, "cache_read_tokens": neg,
                          "output_tokens": neg}}}],
        }
        for tool, events in lines.items():
            state = ParseState()
            for event in events:
                get_adapter(tool).feed(state, json.dumps(event))
            self.assertEqual(state.usage, Usage(MAX_TOKENS, 0, 0), tool)

    def claude_metered(self):
        state, adapter = ParseState(), get_adapter("claude")
        adapter.feed(state, json.dumps({"type": "assistant", "message": {
            "id": "m1", "usage": {"input_tokens": 90000, "cache_read_input_tokens": 300,
                                  "output_tokens": 5}}}))
        self.assertEqual(state.usage, Usage(90000, 300, 5))
        return state, adapter

    def test_an_empty_or_missing_final_usage_keeps_what_was_metered(self):
        for final in ({"usage": {}}, {}, {"usage": None}, {"usage": {"output_tokens": "x"}}):
            state, adapter = self.claude_metered()
            adapter.feed(state, json.dumps({"type": "result", "result": "ok", **final}))
            self.assertEqual(state.usage, Usage(90000, 300, 5), final)
            self.assertTrue(state.finished)

    def test_the_final_usage_raises_what_was_metered_but_never_lowers_it(self):
        state, adapter = self.claude_metered()
        adapter.feed(state, json.dumps({"type": "result", "result": "ok", "usage": {
            "input_tokens": 90100, "cache_read_input_tokens": 0, "output_tokens": 113}}))
        self.assertEqual(state.usage, Usage(90100, 300, 113))


class RefusalTests(unittest.TestCase):
    def result(self, **fields):
        state = ParseState()
        get_adapter("agy").feed(state, json.dumps(
            {"event": "result", "result": {"status": "SUCCESS", "response": "", **fields}}))
        return state

    def test_real_refusal(self):
        s = parse("agy", "agy-refused")
        self.assertEqual(s.denied, ["command"])
        self.assertEqual(s.text, "")
        self.assertTrue(s.finished)
        self.assertIsNone(s.error)
        self.assertEqual(s.session_id, "83806cc5-9dbd-453b-8e62-c76e50c67041")

    def test_not_refused_when_answered(self):
        denied = [{"action": "command", "display_name": "Bash"}]
        self.assertEqual(self.result(denied_actions=denied, response="ok").denied, [])
        self.assertEqual(self.result(denied_actions=denied, structured_output={"ok": True}).denied,
                         [])
        self.assertEqual(self.result(denied_actions=denied, response="  \n").denied, ["command"])
        self.assertEqual(ParseState().denied, [])

    def test_denied_action_shapes(self):
        for given, want in (("x", []), ([1, "a", {}], []),
                            ([{"display_name": "Bash"}], ["Bash"]),
                            ([{"action": "mcp"}, {"action": "mcp"}], ["mcp"]),
                            ([{"action": 5, "display_name": "Bash"}, {"action": "command"}],
                             ["Bash", "command"]),
                            ([{"action": None, "display_name": 3}], [])):
            with self.subTest(given=given):
                s = self.result(denied_actions=given)
                self.assertEqual(s.denied, want)
                self.assertIsNone(s.error)

    def test_no_result_shape_raises(self):
        result = lines("agy-refused")[-1]
        for mutated in mutations(json.loads(result)):
            try:
                get_adapter("agy").feed(ParseState(), json.dumps(mutated))
            except Exception as exc:
                self.fail(f"raised {exc!r} on {json.dumps(mutated)[:200]}")


BAD_VALUES = (None, 5, "s", [], [1], [[1]], {}, {"a": [1]}, True)
SPECIFIC = {
    "claude": ['{"type":"assistant","message":{"content":5}}',
               '{"type":"assistant","message":{"id":[1],"usage":{}}}',
               '{"type":"assistant","message":{"content":[1,null,"x",[2]]}}'],
    "codex": ['{"type":"item.completed","item":{"type":"agent_message","text":5}}'],
    "agy": ['{"event":"step_update","step_update":{"step_type":"agent_response","step_index":[1],"text_delta":5}}'],
}


def mutations(node):
    """Every copy of node with one nested value replaced by a bad value."""
    if isinstance(node, dict):
        for key in node:
            for bad in BAD_VALUES:
                yield {**node, key: bad}
            for sub in mutations(node[key]):
                yield {**node, key: sub}
    elif isinstance(node, list):
        for i in range(len(node)):
            for sub in mutations(node[i]):
                yield node[:i] + [sub] + node[i + 1:]


class MalformedLineTests(unittest.TestCase):
    TOOLS = (("claude", "claude-write"), ("codex", "codex-resume-schema"),
             ("agy", "agy-write"))

    def snapshot(self, s):
        return (s.session_id, s.text, s.structured, s.usage, s.finished, s.error)

    def test_specific_lines_leave_state_unchanged(self):
        for tool, name in self.TOOLS:
            adapter, state = get_adapter(tool), ParseState()
            before = self.snapshot(state)
            for line in SPECIFIC[tool] + ["[" * 100000 + "]" * 100000]:
                adapter.feed(state, line)
                self.assertEqual(before, self.snapshot(state), (tool, line[:80]))

    def test_no_line_shape_raises(self):
        for tool, name in self.TOOLS:
            adapter = get_adapter(tool)
            for line in lines(name):
                for mutated in mutations(json.loads(line)):
                    state = ParseState()
                    try:
                        adapter.feed(state, json.dumps(mutated))
                    except Exception as exc:
                        self.fail(f"{tool} raised {exc!r} on {json.dumps(mutated)[:200]}")


def feed(tool, *events):
    adapter, state = get_adapter(tool), ParseState()
    for event in events:
        adapter.feed(state, json.dumps(event))
    return state


SESSION_EVENTS = {
    "claude": lambda sid: [{"type": "system", "subtype": "init", "session_id": sid}],
    "codex": lambda sid: [{"type": "thread.started", "thread_id": sid}],
    "antigravity": lambda sid: [{"event": "init", "conversation_id": sid}],
}


class SessionIdTests(unittest.TestCase):
    def test_good_ids_are_kept(self):
        for tool, events in SESSION_EVENTS.items():
            for sid in ("bd7a1ed1-058c-4562-b67e-0f5251380d3c", "a", "x.y_z:9", "A" * 200):
                self.assertEqual(feed(tool, *events(sid)).session_id, sid, (tool, sid))

    def test_odd_ids_are_treated_as_none(self):
        for tool, events in SESSION_EVENTS.items():
            for sid in ("-rf", "--help", "a b", "", "a\nb", "_x", "A" * 201, "x/y", "é"):
                self.assertIsNone(feed(tool, *events(sid)).session_id, (tool, sid))

    def test_claude_result_session_is_checked_too(self):
        state = feed("claude", {"type": "result", "result": "ok", "session_id": "-x"})
        self.assertIsNone(state.session_id)


class CodexErrorTests(unittest.TestCase):
    ANSWER = {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}
    DONE = {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 1}}
    ERROR = {"type": "error", "message": "Reconnecting... 1/5"}

    def test_completed_turn_with_an_answer_clears_an_earlier_error(self):
        state = feed("codex", self.ERROR, self.ANSWER, self.DONE)
        self.assertIsNone(state.error)
        self.assertEqual(state.text, "done")

    def test_error_stands_without_an_answer(self):
        state = feed("codex", self.ERROR, self.DONE)
        self.assertEqual(state.error, "Reconnecting... 1/5")

    def test_error_after_the_turn_stands(self):
        state = feed("codex", self.ANSWER, self.DONE, self.ERROR)
        self.assertEqual(state.error, "Reconnecting... 1/5")


class CommandTests(unittest.TestCase):
    def doing(self, **kw):
        return JobSpec("do it", "high", False, **kw)

    def resumed(self):
        return JobSpec("check", "low", True, session_id="SID", schema=SCHEMA,
                       model="M")

    def test_claude(self):
        a = get_adapter("claude")
        self.assertEqual(a.command("claude", self.doing()), [
            "claude", "-p", "do it", "--output-format", "stream-json", "--verbose",
            "--effort", "high", "--permission-mode", "auto"])
        self.assertEqual(a.command("claude", self.resumed()), [
            "claude", "-p", "check", "--output-format", "stream-json", "--verbose",
            "--effort", "low", "--permission-mode", "plan", "--model", "M",
            "--resume", "SID", "--json-schema", json.dumps(SCHEMA)])

    def test_codex(self):
        a = get_adapter("codex")
        self.assertEqual(a.command("codex", self.doing()), [
            "codex", "exec", "--json", "--skip-git-repo-check", "-s", "workspace-write",
            "-c", 'approval_policy="never"', "-c", "model_reasoning_effort=high", "do it"])
        self.assertEqual(a.command("codex", self.resumed()), [
            "codex", "exec", "resume", "SID", "--json", "--skip-git-repo-check",
            "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"',
            "-c", "model_reasoning_effort=low", "-m", "M",
            "check\n\n" + NOTE])
        first = a.command("codex", self.doing(schema=SCHEMA))
        self.assertNotIn("--output-schema", first)
        self.assertEqual(first[-1], "do it\n\n" + NOTE)
        self.assertEqual(a.command("codex", self.doing(session_id="S"))[-1], "do it")

    def test_antigravity(self):
        a = get_adapter("antigravity")
        self.assertEqual(a.command("agy", self.doing()), [
            "agy", "-p", "do it", "--output-format", "stream-json",
            "--effort", "high", "--mode", "auto"])
        self.assertEqual(a.command("agy", self.resumed()), [
            "agy", "-p", "check", "--output-format", "stream-json", "--effort", "low",
            "--mode", "plan", "--model", "M", "--conversation", "SID",
            "--json-schema", json.dumps(SCHEMA)])

    def test_skills_off_adds_the_option_once(self):
        flag = "--disable-slash-commands"
        for tool in ("claude", "antigravity"):
            a = get_adapter(tool)
            for extra in ({}, {"session_id": "S", "schema": SCHEMA, "model": "m"}):
                on = a.command("bin", JobSpec("p", "low", False, **extra))
                off = a.command("bin", JobSpec("p", "low", False, skills=False, **extra))
                self.assertEqual(off.count(flag), 1, (tool, extra))
                self.assertNotIn(flag, on)
                self.assertEqual([w for w in off if w != flag], on)
        c = get_adapter("codex")
        for extra in ({}, {"session_id": "S", "schema": SCHEMA}):
            self.assertEqual(c.command("bin", JobSpec("p", "low", False, **extra)),
                             c.command("bin", JobSpec("p", "low", False, skills=False, **extra)))
        self.assertIs(JobSpec("p", "low", False).skills, True)

    def test_dash_prompt_and_forbidden_strings(self):
        for tool in ("claude", "codex", "antigravity"):
            a = get_adapter(tool)
            for spec in (JobSpec("-rf", "max", False), JobSpec("-rf", "low", True,
                         session_id="S", schema=SCHEMA, model="m"),
                         JobSpec("-rf", "low", True, skills=False)):
                cmd = a.command("bin", spec)
                suffix = "\n\n" + NOTE if tool == "codex" and spec.schema else ""
                self.assertIn("\n-rf" + suffix, cmd)
                self.assertNotIn("-rf", cmd)
                self.assertFalse([w for w in cmd for f in FORBIDDEN if f in w])

    def test_no_source_file_holds_a_forbidden_string(self):
        repo = Path(__file__).resolve().parent.parent
        files = sorted((repo / "triolib").rglob("*.py")) + [repo / "trio"]
        self.assertGreater(len(files), 10)
        for path in files:
            text = path.read_text()
            self.assertEqual([f for f in FORBIDDEN if f in text], [], path)

    def test_flags(self):
        self.assertEqual(get_adapter("antigravity").name, "antigravity")
        self.assertEqual(get_adapter("agy").name, "antigravity")
        self.assertTrue(get_adapter("codex").cumulative)
        self.assertFalse(get_adapter("claude").cumulative)
        self.assertFalse(get_adapter("antigravity").cumulative)
        for tool in ("claude", "codex", "antigravity"):
            self.assertEqual(get_adapter(tool).prompt_format, tool == "codex")
            self.assertFalse(hasattr(get_adapter(tool), "live_usage"), tool)

    def test_read_only_note(self):
        self.assertEqual(get_adapter("antigravity").read_only_note, AGY_NOTE)
        self.assertEqual(get_adapter("claude").read_only_note, "")
        self.assertEqual(get_adapter("codex").read_only_note, "")

    def test_read_only_commands(self):
        self.assertIs(get_adapter("codex").read_only_commands, True)
        self.assertIs(get_adapter("claude").read_only_commands, False)
        self.assertIs(get_adapter("antigravity").read_only_commands, False)


if __name__ == "__main__":
    unittest.main()
