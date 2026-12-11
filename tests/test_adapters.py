import json
import unittest
from pathlib import Path

from helpers import FIXTURES
from triolib.adapters import JobSpec, ParseState, get_adapter
from triolib.usage import Usage

SCHEMA = {"type": "object", "properties": {"filename": {"type": "string"}}}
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
    def test_claude_stream(self):
        s = parse("claude", "claude-stream")
        self.assertEqual(s.text, "ok")
        self.assertEqual(s.session_id, "bd7a1ed1-058c-4562-b67e-0f5251380d3c")
        self.assertEqual(s.usage, Usage(17493, 11890, 113))
        self.assertTrue(s.finished)
        self.assertIsNone(s.error)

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
                       schema_file="/tmp/s.json", model="M")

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
            "--output-schema", "/tmp/s.json", "check"])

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
        for extra in ({}, {"session_id": "S", "schema": SCHEMA, "schema_file": "f"}):
            self.assertEqual(c.command("bin", JobSpec("p", "low", False, **extra)),
                             c.command("bin", JobSpec("p", "low", False, skills=False, **extra)))
        self.assertIs(JobSpec("p", "low", False).skills, True)

    def test_dash_prompt_and_forbidden_strings(self):
        for tool in ("claude", "codex", "antigravity"):
            a = get_adapter(tool)
            for spec in (JobSpec("-rf", "max", False), JobSpec("-rf", "low", True,
                         session_id="S", schema=SCHEMA, schema_file="f", model="m"),
                         JobSpec("-rf", "low", True, skills=False)):
                cmd = a.command("bin", spec)
                self.assertIn("\n-rf", cmd)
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
