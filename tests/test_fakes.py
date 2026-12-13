import json
import os
import re
import subprocess

from fake_env import FAKE_ENV, isolate_fake_env
from helpers import FAKES, FIXTURES, TrioTestCase
from triolib.adapters import JobSpec, ParseState, get_adapter
from triolib.usage import Usage

BINS = {"claude": "claude", "codex": "codex", "antigravity": "agy"}


class FakeToolTests(TrioTestCase):
    def setUp(self):
        super().setUp()
        isolate_fake_env(self)

    def call(self, tool, prompt, **env):
        cmd = get_adapter(tool).command(str(FAKES / BINS[tool]),
                                        JobSpec(prompt=prompt, tier="low", read_only=False))
        return subprocess.run(cmd, env={**os.environ, **env}, cwd=self.tmp,
                              capture_output=True, text=True, timeout=10)

    def parse(self, tool, stdout):
        adapter, state = get_adapter(tool), ParseState()
        for line in stdout.splitlines():
            adapter.feed(state, line)
        return state

    def log(self):
        return [json.loads(x) for x in self.fake_log.read_text().splitlines()]

    def test_default_reply_parses_for_every_tool(self):
        for tool in BINS:
            with self.subTest(tool=tool):
                out = self.call(tool, "hello")
                self.assertEqual(out.returncode, 0)
                s = self.parse(tool, out.stdout)
                self.assertEqual(s.text, "ok")
                self.assertEqual(s.usage, Usage(100, 0, 10))
                self.assertEqual(s.session_id, f"fake-{tool}-1")
                self.assertTrue(s.finished)
                self.assertIsNone(s.error)

    def test_codex_resume_reports_the_running_total(self):
        first = self.parse("codex", self.call("codex", "one").stdout)
        other = self.parse("codex", self.call("codex", "two").stdout)
        self.assertNotEqual(first.session_id, other.session_id)
        spec = JobSpec(prompt="again", tier="low", read_only=False, session_id=first.session_id)
        cmd = get_adapter("codex").command(str(FAKES / "codex"), spec)
        out = subprocess.run(cmd, env=dict(os.environ), cwd=self.tmp, capture_output=True,
                             text=True, timeout=10)
        resumed = self.parse("codex", out.stdout)
        self.assertEqual((resumed.session_id, resumed.usage),
                         (first.session_id, Usage(200, 0, 20)))
        self.assertEqual(other.usage, Usage(100, 0, 10))

    def test_every_knob_is_cleared_between_tests(self):
        source = (FAKES / "fake_tool.py").read_text()
        knobs = set(re.findall(r"FAKE_[A-Z_]+", source)) - {"FAKE_LOG"}
        self.assertEqual(set(FAKE_ENV), knobs)

    def test_matching_reply_with_structured_output(self):
        replies = json.dumps([
            {"match": "nope", "text": "wrong"},
            {"match": "check", "text": '{"ok": true}', "structured": {"ok": True},
             "fresh": 7, "output": 3}])
        for tool in BINS:
            with self.subTest(tool=tool):
                out = self.call(tool, "please check this", FAKE_REPLIES=replies)
                s = self.parse(tool, out.stdout)
                self.assertEqual(s.text, '{"ok": true}')
                self.assertEqual(s.structured, {"ok": True})
                self.assertEqual(s.usage, Usage(7, 0, 3))

    def test_claude_reports_usage_before_result(self):
        out = self.call("claude", "hi")
        s = self.parse("claude", "\n".join(out.stdout.splitlines()[:-1]))
        self.assertFalse(s.finished)
        self.assertGreater(s.usage.counted(), 0)

    def test_call_log(self):
        self.call("codex", "do it", TRIO_RUN="r1", TRIO_JOB="j2", OTHER="x")
        [entry] = self.log()
        self.assertEqual(entry["tool"], "codex")
        self.assertEqual(entry["argv"][-1], "do it")
        self.assertEqual(entry["cwd"], str(self.tmp))
        self.assertEqual(entry["env"]["TRIO_RUN"], "r1")
        self.assertEqual(entry["env"]["TRIO_JOB"], "j2")
        self.assertEqual(entry["env"]["TRIO_HOME"], str(self.home))
        self.assertNotIn("OTHER", entry["env"])

    def test_fixture_exit_and_stderr(self):
        fixture = FIXTURES / "claude-write.jsonl"
        out = self.call("claude", "x", FAKE_FIXTURE=str(fixture), FAKE_EXIT="3",
                        FAKE_STDERR="not signed in")
        self.assertEqual(out.stdout, fixture.read_text())
        self.assertEqual(out.returncode, 3)
        self.assertIn("not signed in", out.stderr)

    def agy(self, *extra, **env):
        cmd = [str(FAKES / "agy"), "-p", "look", "--output-format", "stream-json", *extra]
        return subprocess.run(cmd, env={**os.environ, **env}, cwd=self.tmp,
                              capture_output=True, text=True, timeout=10)

    def assert_refused(self, out, action="command"):
        self.assertEqual(out.returncode, 0)
        self.assertIn(f'the "{action}" permission', out.stderr)
        s = self.parse("antigravity", out.stdout)
        self.assertEqual((s.denied, s.text, s.error), ([action], "", None))
        self.assertTrue(s.finished)
        self.assertEqual(s.usage, Usage(100, 0, 10))
        self.assertEqual(s.session_id, "fake-antigravity-1")
        result = json.loads(out.stdout.splitlines()[-1])["result"]
        self.assertEqual((result["status"], result["response"]), ("SUCCESS", ""))

    def assert_answered(self, out):
        self.assertEqual(out.returncode, 0)
        s = self.parse("antigravity", out.stdout)
        self.assertEqual((s.denied, s.text), ([], "ok"))

    def test_refused_once(self):
        self.assert_refused(self.agy(FAKE_DENY="command"))
        self.assert_answered(self.agy("--conversation", "fake-antigravity-1", FAKE_DENY="command"))

    def test_refused_turn_exits_zero_whatever_fake_exit_says(self):
        self.assert_refused(self.agy(FAKE_DENY="command", FAKE_EXIT="3"))
        out = self.agy("--conversation", "x", FAKE_DENY="command", FAKE_EXIT="3")
        self.assertEqual(out.returncode, 3)

    def test_refused_always(self):
        self.assert_refused(self.agy(FAKE_DENY="always:mcp"), "mcp")
        self.assert_refused(self.agy("--conversation", "x", FAKE_DENY="always:mcp"), "mcp")

    def mcp(self, tool, *args, **env):
        return subprocess.run([str(FAKES / BINS[tool]), "mcp", *args], capture_output=True,
                              text=True, timeout=10, env={**os.environ, **env}).stdout

    def test_mcp_list_prints_the_registered_command_in_the_tools_format(self):
        launcher = "/home/u/trio/trio"
        claude = json.dumps({"type": "stdio", "command": launcher, "args": ["mcp"],
                             "env": {"TRIO_CALLER": "claude"}})
        self.mcp("claude", "add-json", "--scope", "user", "trio", claude)
        self.mcp("codex", "add", "trio", "--env", "TRIO_CALLER=codex", "--", launcher, "mcp")
        self.mcp("antigravity", "add", "--env", "TRIO_CALLER=antigravity", "trio", launcher, "mcp")
        listed = {t: self.mcp(t, "list", FAKE_MCP_LIST="1") for t in BINS}
        self.assertEqual(listed["claude"], f"trio: {launcher} mcp - ✓ Connected\n")
        self.assertEqual(listed["codex"],
                         f"trio  {launcher}  mcp   TRIO_CALLER=*****  -    enabled  Unsupported\n")
        self.assertEqual(listed["antigravity"], f"trio  stdio  enabled  {launcher} mcp\n")
        for tool in BINS:
            self.mcp(tool, "remove", "trio")
        self.assertEqual([self.mcp(t, "list", FAKE_MCP_LIST="1") for t in BINS], ["", "", ""])
        self.assertEqual(self.mcp("codex", "list"), "")

    def test_management_commands(self):
        self.fake_log.unlink(missing_ok=True)
        for args in (["mcp", "list"], ["--version"], ["auth"], ["login"], ["usage"]):
            out = subprocess.run([str(FAKES / "agy")] + args, capture_output=True, text=True,
                                 env={**os.environ, "FAKE_MCP_LIST": "1"}, timeout=10)
            self.assertEqual((out.returncode, out.stdout), (0, "trio\n"))
        out = subprocess.run([str(FAKES / "codex"), "mcp", "list"], capture_output=True,
                             text=True, timeout=10)
        self.assertEqual((out.returncode, out.stdout), (0, ""))
        self.assertEqual([e["tool"] for e in self.log()], ["antigravity"] * 5 + ["codex"])
