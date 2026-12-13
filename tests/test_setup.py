import json
import os
import re
import subprocess
from pathlib import Path

from fake_env import isolate_fake_env
from helpers import FAKES, TrioTestCase
from triolib import mcp_server, setup as setup_mod
from triolib.config import DEFAULT_CONFIG_TOML, DEFAULTS, fmt_tokens
from triolib.runner import NOTES_MARKER
from triolib.setup import doctor, register_commands, setup, skill_dirs, \
    unregister_commands
from triolib.team import RECIPES

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "skill" / "SKILL.md"
TOOL_ORDER = ("claude", "codex", "antigravity")


class SetupTestCase(TrioTestCase):
    """Every test runs with a temporary home and config, and a PATH holding only the
    fakes, so a default `bin = "claude"` can never reach the real tool."""

    def setUp(self):
        super().setUp()
        isolate_fake_env(self)
        saved_path = os.environ.get("PATH")
        self.addCleanup(os.environ.__setitem__, "PATH", saved_path)
        os.environ["PATH"] = str(FAKES)
        self.user_home = self.tmp / "user"
        self.user_home.mkdir()
        self.lines = []

    def out(self, line=""):
        self.lines.append(str(line))

    def setup(self, **kw):
        self.lines = []
        return setup(REPO, self.user_home, out=self.out, **kw)

    def doctor(self):
        self.lines = []
        return doctor(self.user_home, out=self.out)

    def calls(self):
        if not self.fake_log.exists():
            return []
        return [(e["tool"], e["argv"]) for e in map(json.loads,
                                                     self.fake_log.read_text().splitlines())]

    def write_bins(self, **over):
        """A config whose bins are the fakes, except the tools named in `over`."""
        bins = {"claude": FAKES / "claude", "codex": FAKES / "codex",
                "antigravity": FAKES / "agy", **over}
        self.config_file.write_text("".join(f'[tools.{t}]\nbin = "{b}"\n'
                                            for t, b in bins.items()))

    def script(self, name, body):
        path = self.tmp / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return path

    def link(self):
        return self.user_home / ".local" / "bin" / "trio"

    def skill_files(self):
        return [d / "SKILL.md" for d in skill_dirs(self.user_home).values()]

    def unreadable_config(self):
        """A config inside a folder nobody may search; its mode is put back afterwards."""
        if os.geteuid() == 0:
            self.skipTest("root can read anything")
        folder = self.tmp / "locked"
        folder.mkdir()
        (folder / "config.toml").write_text("")
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        os.environ["TRIO_CONFIG"] = str(folder / "config.toml")
        return folder / "config.toml"


class CommandTests(SetupTestCase):
    def test_shared_output_cleaning(self):
        from triolib import cli
        self.assertIs(cli.shown, setup_mod.shown)
        self.assertEqual(setup_mod._clean_line(" a\r\nb\t\x1b\u202ec "), "a b\t?\u202ec")

    CONFIG = {"tools": {"claude": {"bin": "/b/claude"}, "codex": {"bin": "/b/codex"},
                        "antigravity": {"bin": "/b/agy"}}}

    def test_register_commands(self):
        t = "/x/trio/trio"
        self.assertEqual(register_commands(Path("/x/trio"), self.CONFIG), [
            ["/b/claude", "mcp", "add-json", "--scope", "user", "trio",
             json.dumps({"type": "stdio", "command": t, "args": ["mcp"],
                         "env": {"TRIO_CALLER": "claude"}})],
            ["/b/codex", "mcp", "add", "trio", "--env", "TRIO_CALLER=codex", "--",
             t, "mcp"],
            ["/b/agy", "mcp", "add", "--env", "TRIO_CALLER=antigravity", "trio",
             t, "mcp"],
        ])

    def test_unregister_commands(self):
        self.assertEqual(unregister_commands(self.CONFIG), [
            ["/b/claude", "mcp", "remove", "--scope", "user", "trio"],
            ["/b/codex", "mcp", "remove", "trio"],
            ["/b/agy", "mcp", "remove", "trio"],
        ])

    def test_skill_dirs(self):
        h = Path("/h")
        self.assertEqual(skill_dirs(h), {
            "claude": h / ".claude" / "skills" / "trio",
            "codex": h / ".codex" / "skills" / "trio",
            "antigravity": h / ".gemini" / "config" / "skills" / "trio",
        })

    def test_module_never_finds_home_itself(self):
        source = Path(setup_mod.__file__).read_text()
        self.assertNotIn("Path.home", source)
        self.assertNotIn("expanduser", source)
        self.assertNotIn("~", source)


class SetupTests(SetupTestCase):
    def expected_calls(self, config):
        cmds = unregister_commands(config) + register_commands(REPO, config)
        tools = list(TOOL_ORDER) * 2
        return [(tool, cmd[1:]) for tool, cmd in zip(tools, cmds)]

    def test_fresh_setup_with_default_config(self):
        # No config file: setup writes the defaults, whose bins resolve to the fakes.
        self.assertFalse(self.config_file.exists())
        self.assertEqual(self.setup(), 0, self.lines)
        self.assertEqual(self.config_file.read_text(), DEFAULT_CONFIG_TOML)
        self.assertEqual(self.calls(), self.expected_calls(DEFAULTS))
        for f in self.skill_files():
            self.assertEqual(f.read_text(), SKILL.read_text())
        self.assertTrue(self.link().is_symlink())
        self.assertEqual(Path(os.readlink(self.link())), REPO / "trio")
        self.assertTrue(all(line.startswith("✓ ") for line in self.lines if "✗" in line
                            or "✓" in line))
        self.assertFalse(any("✗" in line for line in self.lines))
        self.assertTrue(any(str(self.config_file) in line for line in self.lines))
        self.assertTrue(any(str(self.link()) in line for line in self.lines))

    def test_setup_with_fake_bins(self):
        self.write_config()
        self.assertEqual(self.setup(), 0, self.lines)
        from triolib.config import load_config
        self.assertEqual(self.calls(), self.expected_calls(load_config()))

    def test_config_never_overwritten(self):
        self.assertEqual(self.setup(), 0, self.lines)
        self.write_config(top_toml="job_share = 0.5")
        edited = self.config_file.read_text()
        self.assertEqual(self.setup(), 0, self.lines)
        self.assertEqual(self.config_file.read_text(), edited)

    def test_link_to_this_repo_is_replaced(self):
        self.write_config()
        self.link().parent.mkdir(parents=True)
        self.link().symlink_to(REPO / "skill" / ".." / "trio")
        self.assertEqual(self.setup(), 0, self.lines)
        self.assertEqual(Path(os.readlink(self.link())), REPO / "trio")
        self.assertIn(f"✓ link: {self.link()} → {REPO / 'trio'}", self.lines)

    def test_link_elsewhere_is_left_alone(self):
        self.write_config()
        self.link().parent.mkdir(parents=True)
        for target in (self.tmp / "other-trio", self.tmp / "gone"):
            if target.name == "other-trio":
                target.write_text("#!/bin/sh\n")
            self.link().unlink(missing_ok=True)
            self.link().symlink_to(target)
            self.assertEqual(self.setup(), 1, self.lines)
            self.assertEqual(Path(os.readlink(self.link())), target)
            self.assertIn(f"✗ link: {self.link()} points to {target}, not this repo's trio; "
                          "left alone; remove it yourself if it is stale", self.lines)
            for f in self.skill_files():
                self.assertTrue(f.exists())

    def test_file_at_link_path_is_left(self):
        self.write_config()
        self.link().parent.mkdir(parents=True)
        self.link().write_text("mine")
        self.assertEqual(self.setup(), 1)
        self.assertEqual(self.link().read_text(), "mine")
        self.assertIn(f"✗ link: {self.link()} exists and is not a link; remove it yourself",
                      self.lines)
        for f in self.skill_files():
            self.assertTrue(f.exists())

    def test_missing_bin_skips_that_tool(self):
        self.write_bins(codex="/nonexistent/codex")
        self.assertEqual(self.setup(), 1)
        self.assertIn("✗ codex: /nonexistent/codex not found; skipped", self.lines)
        self.assertEqual({tool for tool, _ in self.calls()}, {"claude", "antigravity"})
        dirs = skill_dirs(self.user_home)
        self.assertFalse(dirs["codex"].exists())
        self.assertTrue((dirs["claude"] / "SKILL.md").exists())
        self.assertTrue((dirs["antigravity"] / "SKILL.md").exists())
        self.assertTrue(self.link().is_symlink())

    def test_failing_register_reports_stderr(self):
        self.write_config()
        os.environ.update(FAKE_EXIT="1", FAKE_STDERR="not signed in")
        self.assertEqual(self.setup(), 1)
        for tool in TOOL_ORDER:
            self.assertIn(f"✗ {tool}: not signed in", self.lines)
        self.assertEqual(len(self.calls()), 6)   # unregister failures are ignored

    def test_failing_register_without_stderr(self):
        self.write_bins(codex="/bin/false")
        self.assertEqual(self.setup(), 1)
        self.assertIn("✗ codex: exit code 1", self.lines)
        self.assertFalse(any(line.startswith("✗ claude") for line in self.lines))

    def test_failed_registration_copies_no_skill(self):
        self.write_bins(codex="/bin/false")
        self.assertEqual(self.setup(), 1)
        self.assertIn("✗ codex: exit code 1", self.lines)
        self.assertIn("✗ codex: skill not copied (registration failed)", self.lines)
        dirs = skill_dirs(self.user_home)
        self.assertFalse((dirs["codex"] / "SKILL.md").exists())
        for tool in ("claude", "antigravity"):
            self.assertTrue((dirs[tool] / "SKILL.md").is_file(), tool)
            self.assertFalse(any(line.startswith(f"✗ {tool}") for line in self.lines), tool)

    def test_hung_command_times_out(self):
        slow = self.tmp / "slow"
        slow.write_text("#!/bin/sh\nexec /usr/bin/sleep 10\n")
        slow.chmod(0o755)
        self.write_bins(codex=slow)
        saved = setup_mod.TIMEOUT
        self.addCleanup(setattr, setup_mod, "TIMEOUT", saved)
        setup_mod.TIMEOUT = 0.5
        self.assertEqual(self.setup(), 1)
        self.assertIn("✗ codex: timed out after 0.5 seconds", self.lines)

    def test_non_utf8_output_is_one_line(self):
        self.write_bins(codex=self.script("odd", "printf 'bad \\377\\n' >&2\nexit 1\n"))
        self.assertEqual(self.setup(), 1)
        self.assertIn("✗ codex: bad \ufffd", self.lines)

    def test_linked_skill_folder_is_left_alone(self):
        self.write_config()
        dev = self.tmp / "dev-skill"
        dev.mkdir()
        (dev / "SKILL.md").write_text("dev copy")
        folder = skill_dirs(self.user_home)["codex"]
        folder.parent.mkdir(parents=True)
        folder.symlink_to(dev)
        self.assertEqual(self.setup(), 1)
        self.assertEqual((dev / "SKILL.md").read_text(), "dev copy")
        self.assertIn(f"✗ codex: skill folder {folder} is a link; left alone", self.lines)
        self.assertTrue((skill_dirs(self.user_home)["claude"] / "SKILL.md").exists())
        self.assertFalse(any("None" in line for line in self.lines))

    def test_linked_skill_file_is_left_alone(self):
        self.write_config()
        target = self.tmp / "elsewhere.md"
        target.write_text("not trio's")
        skill = skill_dirs(self.user_home)["codex"] / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.symlink_to(target)
        self.assertEqual(self.setup(), 1)
        self.assertEqual(target.read_text(), "not trio's")
        self.assertTrue(skill.is_symlink())
        self.assertIn(f"✗ codex: skill file {skill} is a link; left alone", self.lines)
        self.assertTrue((skill_dirs(self.user_home)["claude"] / "SKILL.md").exists())

    def test_dangling_skill_file_link_is_not_written_through(self):
        self.write_config()
        target = self.tmp / "nowhere.md"
        skill = skill_dirs(self.user_home)["codex"] / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.symlink_to(target)
        self.assertEqual(self.setup(), 1)
        self.assertFalse(target.exists())
        self.assertTrue(skill.is_symlink())
        self.assertIn(f"✗ codex: skill file {skill} is a link; left alone", self.lines)

    def test_config_link_to_a_file_is_kept(self):
        real = self.tmp / "real.toml"
        self.write_config()
        self.config_file.rename(real)
        self.config_file.symlink_to(real)
        before = real.read_text()
        self.assertEqual(self.setup(), 0, self.lines)
        self.assertTrue(self.config_file.is_symlink())
        self.assertEqual(real.read_text(), before)

    def test_dangling_config_link_is_not_written_through(self):
        target = self.tmp / "elsewhere" / "config.toml"
        self.config_file.symlink_to(target)
        self.assertEqual(self.setup(), 1)
        self.assertEqual(self.lines[-1],
                         f"✗ config: {self.config_file} is a dangling link; fix or remove it")
        self.assertFalse(target.exists())
        self.assertFalse(target.parent.exists())
        self.assertEqual(self.calls(), [])

    def test_error_without_message_is_described(self):
        self.assertEqual(setup_mod._why(OSError()), "OSError")
        self.assertEqual(setup_mod._why(OSError(2, "No such file")), "No such file")
        self.assertEqual(setup_mod._why(OSError("same file")), "same file")

    def test_broken_config_stops_setup(self):
        self.config_file.write_text("not toml [")
        self.assertEqual(self.setup(), 1)
        self.assertTrue(self.lines[-1].startswith("✗ config: "))
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.link().is_symlink())


    def test_unreadable_config_folder_stops_setup(self):
        path = self.unreadable_config()
        self.assertEqual(self.setup(), 1)
        self.assertEqual(self.lines, [f"✗ config: cannot read {path} (Permission denied)"])
        self.assertNotIn("Traceback", "\n".join(self.lines))
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.link().is_symlink())
        self.assertEqual(list(self.user_home.iterdir()), [])


class RemoveTests(SetupTestCase):
    def setUp(self):
        super().setUp()
        self.write_config()
        self.assertEqual(self.setup(), 0, self.lines)
        self.fake_log.unlink()

    def test_remove(self):
        state = Path(os.environ["TRIO_HOME"])
        self.assertEqual(self.setup(remove=True), 0, self.lines)
        from triolib.config import load_config
        cmds = unregister_commands(load_config())
        self.assertEqual(self.calls(), [(t, c[1:]) for t, c in zip(TOOL_ORDER, cmds)])
        for d in skill_dirs(self.user_home).values():
            self.assertFalse(d.exists())
        self.assertFalse(self.link().is_symlink())
        self.assertTrue(self.config_file.exists())
        self.assertTrue(any(str(self.config_file) in line for line in self.lines))
        self.assertTrue(any(str(state) in line for line in self.lines))

    def test_remove_keeps_other_files_in_skill_folder(self):
        extra = skill_dirs(self.user_home)["codex"] / "notes.txt"
        extra.write_text("mine")
        self.assertEqual(self.setup(remove=True), 0, self.lines)
        self.assertTrue(extra.exists())
        self.assertFalse((extra.parent / "SKILL.md").exists())
        self.assertTrue(any(str(extra.parent) in line and "✓" not in line
                            for line in self.lines))

    def test_remove_leaves_a_file_at_link_path(self):
        self.link().unlink()
        self.link().write_text("mine")
        self.assertEqual(self.setup(remove=True), 1)
        self.assertEqual(self.link().read_text(), "mine")
        self.assertIn(f"✗ link: {self.link()} exists and is not a link; remove it yourself",
                      self.lines)

    def test_remove_leaves_a_link_elsewhere(self):
        other = self.tmp / "other-trio"
        other.write_text("#!/bin/sh\n")
        self.link().unlink()
        self.link().symlink_to(other)
        self.assertEqual(self.setup(remove=True), 1)
        self.assertEqual(Path(os.readlink(self.link())), other)
        self.assertIn(f"✗ link: {self.link()} points to {other}, not this repo's trio; "
                      "left alone; remove it yourself if it is stale", self.lines)

    def test_remove_ignores_not_registered_errors(self):
        for msg in ("No user-scoped MCP server found with name: trio",
                    "Error: No MCP server named 'trio' found.",
                    'error: MCP server "trio" not found',
                    "no such server",
                    "server trio is not registered",
                    "server trio does not exist"):
            with self.subTest(msg=msg):
                os.environ.update(FAKE_EXIT="1", FAKE_STDERR=msg)
                self.assertEqual(self.setup(remove=True), 0, self.lines)
                for tool in TOOL_ORDER:
                    self.assertTrue(any(line.startswith(f"✓ {tool}: asked ")
                                        for line in self.lines), (tool, msg, self.lines))

    def test_remove_checks_list_for_unfamiliar_error(self):
        for listing, code in (("other: /bin/trio mcp\ntrio-old  enabled", 0),
                              ("trio: /old/path", 1), ("  trio  enabled", 1)):
            with self.subTest(listing=listing):
                self.write_bins(codex=self.script("localized",
                    'if [ "$2" = list ]; then echo "' + listing + '"; exit 0; fi\n'
                    'echo "inconnu ' + 'x' * 500 + '" >&2; exit 1'))
                self.assertEqual(self.setup(remove=True), code)
                if code:
                    reason = next(x for x in self.lines if x.startswith("✗ codex: "))
                    self.assertLessEqual(len(reason) - len("✗ codex: "), 200)

    def test_remove_reports_failing_mcp_remove(self):
        os.environ.update(FAKE_EXIT="1", FAKE_STDERR="first line\nboom:\x1b[31m cannot write\x07 config\n  ")
        self.assertEqual(self.setup(remove=True), 1, self.lines)
        self.assertEqual([t for t, args in self.calls() if args == ["mcp", "list"]],
                         list(TOOL_ORDER))
        for tool in TOOL_ORDER:
            self.assertIn(f"✗ {tool}: boom:?[31m cannot write? config", self.lines)
            self.assertFalse(any(line.startswith(f"✓ {tool}: asked ") for line in self.lines))

    def test_remove_reports_empty_failure_and_tries_other_tools(self):
        self.write_bins(codex="/bin/false")
        self.assertEqual(self.setup(remove=True), 1, self.lines)
        self.assertIn("✗ codex: exit code 1", self.lines)
        self.assertEqual([t for t, _ in self.calls()], ["claude", "antigravity"])
        for tool in ("claude", "antigravity"):
            self.assertTrue(any(line.startswith(f"✓ {tool}: asked ") for line in self.lines))
        for d in skill_dirs(self.user_home).values():
            self.assertFalse(d.exists())
        self.assertFalse(self.link().is_symlink())

    def test_remove_reports_hung_list_and_tries_other_tools(self):
        marker = self.tmp / "listed"
        self.write_bins(codex=self.script("slow-list",
            f'if [ "$2" = list ]; then echo listed > "{marker}"; exec /usr/bin/sleep 10; fi\n'
            'echo "removal failed" >&2; exit 1\n'))
        self.addCleanup(setattr, setup_mod, "TIMEOUT", setup_mod.TIMEOUT)
        setup_mod.TIMEOUT = 0.5
        self.assertEqual(self.setup(remove=True), 1, self.lines)
        self.assertTrue(marker.exists())
        self.assertIn("✗ codex: removal failed", self.lines)
        self.assertEqual([t for t, _ in self.calls()], ["claude", "antigravity"])

    def test_remove_reports_hung_mcp_remove_and_tries_other_tools(self):
        slow = self.script("slow", "exec /usr/bin/sleep 10\n")
        self.write_bins(codex=slow)
        saved = setup_mod.TIMEOUT
        self.addCleanup(setattr, setup_mod, "TIMEOUT", saved)
        setup_mod.TIMEOUT = 0.5
        self.assertEqual(self.setup(remove=True), 1, self.lines)
        self.assertIn("✗ codex: timed out after 0.5 seconds", self.lines)
        self.assertEqual([t for t, _ in self.calls()], ["claude", "antigravity"])
        for tool in ("claude", "antigravity"):
            self.assertTrue(any(line.startswith(f"✓ {tool}: asked ") for line in self.lines))

    def test_remove_leaves_a_linked_skill_folder(self):
        folder = skill_dirs(self.user_home)["codex"]
        dev = self.tmp / "dev-skill"
        folder.rename(dev)
        folder.symlink_to(dev)
        self.assertEqual(self.setup(remove=True), 1)
        self.assertTrue(folder.is_symlink())
        self.assertTrue((dev / "SKILL.md").exists())
        self.assertIn(f"✗ codex: skill folder {folder} is a link; left alone", self.lines)
        self.assertFalse(skill_dirs(self.user_home)["claude"].exists())

    def test_remove_leaves_a_linked_skill_file(self):
        skill = skill_dirs(self.user_home)["codex"] / "SKILL.md"
        target = self.tmp / "elsewhere.md"
        target.write_text("not trio's")
        skill.unlink()
        skill.symlink_to(target)
        self.assertEqual(self.setup(remove=True), 1)
        self.assertTrue(skill.is_symlink())
        self.assertEqual(target.read_text(), "not trio's")
        self.assertIn(f"✗ codex: skill file {skill} is a link; left alone", self.lines)

    def test_remove_does_not_create_the_state_folder(self):
        self.assertFalse(self.home.exists())
        self.assertEqual(self.setup(remove=True), 0, self.lines)
        self.assertIn(f"Kept the state folder: {self.home}", self.lines)
        self.assertFalse(self.home.exists())

    def test_remove_twice(self):
        self.assertEqual(self.setup(remove=True), 0, self.lines)
        self.assertEqual(self.setup(remove=True), 0, self.lines)


class DoctorTests(SetupTestCase):
    def setUp(self):
        super().setUp()
        self.write_config()

    def ticks(self):
        return [line for line in self.lines if line.startswith("✓ ")]

    def crosses(self):
        return [line for line in self.lines if line.startswith("✗ ")]

    def test_relative_path_entries_are_ignored(self):
        self.write_bins(codex="codex")
        os.environ["PATH"] = os.path.relpath(FAKES)
        self.assertEqual(self.doctor(), 1)
        self.assertIn("✗ codex found: codex not found", self.lines)
        self.assertNotIn("codex", {tool for tool, _ in self.calls()})

    def test_doctor_does_not_create_the_state_folder(self):
        self.assertEqual(self.setup(), 0, self.lines)
        os.environ["FAKE_MCP_LIST"] = "1"
        self.assertFalse(self.home.exists())
        self.assertEqual(self.doctor(), 0, self.lines)
        self.assertIn(f"state: {self.home}", self.lines)
        self.assertFalse(self.home.exists())

    def test_all_good_after_setup(self):
        self.assertEqual(self.setup(), 0, self.lines)
        os.environ["FAKE_MCP_LIST"] = "1"
        self.fake_log.unlink()
        self.assertEqual(self.doctor(), 0, self.lines)
        self.assertEqual(len(self.ticks()), 16, self.lines)
        self.assertEqual(self.crosses(), [])
        checks = ["found", "version", "signed in", "trio registered", "skill installed"]
        expected = [f"✓ {tool} {check}" for tool in TOOL_ORDER for check in checks] + ["✓ link"]
        self.assertEqual([re.sub(r":.*", "", line) for line in self.ticks()], expected)
        self.assertEqual(self.calls(), [
            ("claude", ["--version"]), ("claude", ["auth", "status"]), ("claude", ["mcp", "list"]),
            ("codex", ["--version"]), ("codex", ["login", "status"]), ("codex", ["mcp", "list"]),
            ("antigravity", ["--version"]), ("antigravity", ["usage"]),
            ("antigravity", ["mcp", "list"])])
        self.assertIn(f"✓ link: {self.link()} → this repo", self.lines)
        info = [line for line in self.lines if line not in self.ticks()]
        self.assertTrue(any(str(self.config_file) in line for line in info))
        self.assertTrue(any(os.environ["TRIO_HOME"] in line for line in info))

    def register(self, tool, *words):
        """Register `words` as trio's command in the fake tool, as the tool's own `mcp add`."""
        t = str(FAKES / {"antigravity": "agy"}.get(tool, tool))
        launcher, *rest = words
        if tool == "claude":
            payload = json.dumps({"type": "stdio", "command": launcher, "args": rest})
            argv = ["add-json", "--scope", "user", "trio", payload]
        elif tool == "codex":
            argv = ["add", "trio", "--env", "TRIO_CALLER=codex", "--", launcher, *rest]
        else:
            argv = ["add", "--env", "TRIO_CALLER=antigravity", "trio", launcher, *rest]
        subprocess.run([t, "mcp", *argv], check=True, capture_output=True, timeout=10)

    def doctor_after_setup(self, state):
        """Doctor with every tool check passing and TRIO_HOME at `state`; checks that it
        creates nothing outside the fake tools' log."""
        self.assertEqual(self.setup(), 0, self.lines)
        os.environ.update(FAKE_MCP_LIST="1", TRIO_HOME=str(state))
        before = sorted(self.tmp.rglob("*"))
        code = self.doctor()
        self.assertEqual(sorted(self.tmp.rglob("*")), before)
        return code

    def locked(self, path, mode=0o500):
        if os.geteuid() == 0:
            self.skipTest("root can write anywhere")
        path.mkdir(parents=True)
        path.chmod(mode)
        self.addCleanup(path.chmod, 0o700)
        return path

    def assert_state_fails(self, state, line):
        self.assertEqual(self.doctor_after_setup(state), 1, self.lines)
        self.assertEqual(self.crosses(), [line])
        self.assertFalse(any(x.startswith("state: ") for x in self.lines), self.lines)

    def test_a_state_path_that_is_a_file(self):
        state = self.tmp / "state-file"
        state.write_text("not a folder")
        self.assert_state_fails(state, f"✗ state: {state} is not a folder")

    def test_a_state_folder_that_cannot_be_written_to(self):
        state = self.locked(self.tmp / "state")
        self.assert_state_fails(state, f"✗ state: {state} is not writable")

    def test_a_state_folder_that_cannot_be_created(self):
        parent = self.locked(self.tmp / "ro")
        for state in (parent / "state", parent / "a" / "b" / "state"):
            self.assert_state_fails(state, f"✗ state: {state} cannot be created "
                                           f"({parent} is not writable)")
            self.assertFalse(state.exists())

    def test_a_state_folder_under_an_unsearchable_one(self):
        parent = self.locked(self.tmp / "closed", 0)
        state = parent / "state"
        self.assert_state_fails(state, f"✗ state: {state} cannot be created "
                                       f"({parent} is not writable)")

    def test_a_usable_state_folder(self):
        state = self.tmp / "state"
        state.mkdir()
        self.assertEqual(self.doctor_after_setup(state), 0, self.lines)
        self.assertIn(f"state: {state}", self.lines)

    def test_a_missing_state_folder_under_a_writable_parent(self):
        state = self.tmp / "new" / "state"
        self.assertEqual(self.doctor_after_setup(state), 0, self.lines)
        self.assertIn(f"state: {state}", self.lines)
        self.assertFalse((self.tmp / "new").exists())

    def test_setup_registers_the_launcher_the_fakes_then_list(self):
        self.assertEqual(self.setup(), 0, self.lines)
        for tool in TOOL_ORDER:
            t = str(FAKES / {"antigravity": "agy"}.get(tool, tool))
            out = subprocess.run([t, "mcp", "list"], capture_output=True, text=True,
                                 env={**os.environ, "FAKE_MCP_LIST": "1"}, timeout=10).stdout
            self.assertIn(str(REPO / "trio"), out, tool)

    def test_stale_registrations_fail_the_check(self):
        launcher = str(REPO / "trio")
        for words in (("/usr/bin/python3", launcher, "mcp"),
                      ("/other/trio/trio", "mcp"),
                      ("python3.11", launcher, "mcp"),
                      ("/mnt/backup" + launcher, "mcp")):   # another checkout ending in ours
            self.assertEqual(self.setup(), 0, self.lines)
            for tool in TOOL_ORDER:
                self.register(tool, *words)
            os.environ["FAKE_MCP_LIST"] = "1"
            self.assertEqual(self.doctor(), 1, words)
            for tool in TOOL_ORDER:
                self.assertIn(f"✗ {tool} trio registered: registered with another command; "
                              "run trio setup", self.lines, (tool, words))
            self.assertEqual(len(self.crosses()), 3, self.lines)

    def test_current_registration_passes_in_each_format(self):
        for tool in TOOL_ORDER:
            self.register(tool, str(REPO / "trio"), "mcp")
        os.environ["FAKE_MCP_LIST"] = "1"
        self.assertEqual(self.doctor(), 1)   # skills are missing, registration is not
        self.assertEqual([line for line in self.crosses() if "registered" in line], [])
        self.assertEqual(len([x for x in self.ticks() if "trio registered" in x]), 3)

    def test_one_current_line_among_stale_ones_is_enough(self):
        os.environ["FAKE_MCP_LIST"] = f"trio: /other/trio/trio mcp - ok\ntrio: {REPO / 'trio'} mcp - ok"
        self.doctor()
        self.assertIn("✓ claude trio registered", [re.sub(r":.*", "", x) for x in self.lines])

    def test_not_listed_keeps_the_old_detail(self):
        os.environ["FAKE_MCP_LIST"] = "something else"
        self.doctor()
        self.assertIn("✗ claude trio registered: run trio setup", self.lines)

    def test_out_of_date_skill_copy(self):
        self.assertEqual(self.setup(), 0, self.lines)
        os.environ["FAKE_MCP_LIST"] = "1"
        stale = skill_dirs(self.user_home)["codex"] / "SKILL.md"
        stale.write_text(SKILL.read_text() + "old line\n")
        self.assertEqual(self.doctor(), 1)
        self.assertEqual(self.crosses(), [f"✗ codex skill installed: {stale} is out of date; "
                                          "run trio setup"])
        self.assertEqual(len(self.ticks()), 15)

    def test_missing_tool(self):
        self.assertEqual(self.setup(), 0, self.lines)
        self.write_bins(codex="/nonexistent")
        os.environ["FAKE_MCP_LIST"] = "1"
        self.fake_log.unlink()
        self.assertEqual(self.doctor(), 1)
        self.assertTrue(any(line.startswith("✗ codex found") for line in self.lines))
        self.assertEqual(len([x for x in self.crosses() if x.startswith("✗ codex ")]), 5)
        self.assertEqual(len(self.ticks()), 11)
        self.assertNotIn("codex", {tool for tool, _ in self.calls()})

    def test_before_setup(self):
        self.assertEqual(self.doctor(), 1)
        for tool in TOOL_ORDER:
            self.assertTrue(any(line.startswith(f"✗ {tool} trio registered")
                                for line in self.lines))
            self.assertTrue(any(line.startswith(f"✗ {tool} skill installed")
                                for line in self.lines))
        self.assertEqual(len(self.ticks()), 9)
        self.assertIn(f"✗ link: {self.link()} missing; run trio setup", self.lines)

    def test_failing_checks(self):
        os.environ.update(FAKE_EXIT="1", FAKE_STDERR="not signed in")
        self.assertEqual(self.doctor(), 1)
        self.assertEqual(len(self.crosses()), 13)   # all but found
        self.assertTrue(any(line.startswith("✗ claude signed in") and "not signed in" in line
                            for line in self.lines))

    def test_doctor_accepts_symlinked_launcher(self):
        repo = self.tmp / "checkout"
        repo.mkdir()
        (repo / "trio").symlink_to(REPO / "trio")
        (repo / "skill").symlink_to(REPO / "skill")
        self.addCleanup(setattr, setup_mod, "REPO", REPO)
        setup_mod.REPO = repo
        self.assertEqual(setup(repo, self.user_home, out=self.out), 0)
        os.environ["FAKE_MCP_LIST"] = "1"
        self.assertEqual(self.doctor(), 0, self.crosses())

    def test_doctor_fails_when_link_is_missing_or_wrong(self):
        self.assertEqual(self.setup(), 0, self.lines)
        os.environ["FAKE_MCP_LIST"] = "1"

        self.link().unlink()
        self.assertEqual(self.doctor(), 1, self.lines)
        self.assertEqual(self.crosses(), [f"✗ link: {self.link()} missing; run trio setup"])

        other = self.tmp / "other-trio"
        other.write_text("#!/bin/sh\n")
        self.link().symlink_to(other)
        self.assertEqual(self.doctor(), 1, self.lines)
        self.assertEqual(self.crosses(),
                         [f"✗ link: {self.link()} → {os.path.realpath(other)}, not this repo"])

        gone = self.tmp / "gone-trio"
        self.link().unlink()
        self.link().symlink_to(gone)
        self.assertEqual(self.doctor(), 1, self.lines)
        self.assertEqual(self.crosses(),
                         [f"✗ link: {self.link()} → {os.path.realpath(gone)}, not this repo"])

        self.link().unlink()
        self.link().write_text("not a link")
        self.assertEqual(self.doctor(), 1, self.lines)
        self.assertEqual(self.crosses(), [f"✗ link: {self.link()} is not a link"])

    def test_non_utf8_version(self):
        self.write_bins(codex=self.script("odd", "printf 'v1 \\377\\n'\n"))
        self.assertEqual(self.doctor(), 1)
        self.assertIn("✓ codex version: v1 \ufffd", self.lines)

    def test_unreadable_config_folder(self):
        path = self.unreadable_config()
        self.assertEqual(self.doctor(), 1)
        self.assertEqual(self.lines, [f"config: {path}",
                                      f"✗ config: {path}: cannot read (Permission denied)"])
        self.assertNotIn("Traceback", "\n".join(self.lines))
        self.assertEqual(self.calls(), [])

    def test_broken_config(self):
        self.config_file.write_text("not toml [")
        self.assertEqual(self.doctor(), 1)
        self.assertTrue(any(line.startswith("✗ config: ") for line in self.lines))
        self.assertEqual(self.calls(), [])


class SkillTests(SetupTestCase):
    def setUp(self):
        super().setUp()
        self.text = SKILL.read_text()

    def table_rows(self):
        return [[c.strip() for c in line.strip().strip("|").split("|")]
                for line in self.text.splitlines() if line.startswith("|")]

    def test_frontmatter(self):
        self.assertTrue(self.text.startswith("---\nname: trio\n"))
        front = self.text.split("---\n")[1]
        self.assertRegex(front, r"(?m)^description: .*\S")

    def test_short(self):
        self.assertLess(len(self.text.splitlines()), 140)

    def test_names_modes_and_marker(self):
        for name in [t["name"] for t in mcp_server.TOOLS] + list(RECIPES):
            self.assertIn(name, self.text)
        self.assertIn(NOTES_MARKER, self.text)

    def test_tool_table_matches_server(self):
        names = [row[0].strip("`") for row in self.table_rows()
                 if len(row) == 2 and row[0].startswith("`")]
        self.assertEqual(names, [t["name"] for t in mcp_server.TOOLS])

    def test_tool_table_lists_every_argument(self):
        rows = {row[0].strip("`"): row[1] for row in self.table_rows()
                if len(row) == 2 and row[0].startswith("`")}
        for tool in mcp_server.TOOLS:
            schema = tool["inputSchema"]
            listed = rows[tool["name"]].split("(", 1)[1].split(")", 1)[0]
            required, _, optional = listed.partition("optional")
            self.assertEqual(re.findall(r"`(\w+)`", required), schema["required"], tool["name"])
            self.assertEqual(re.findall(r"`(\w+)`", optional),
                             [a for a in schema["properties"] if a not in schema["required"]],
                             tool["name"])

    def test_rules(self):
        rules = " ".join(self.text.split("## Rules", 1)[1].split("##")[0].split())
        for line in (
                "A read-only job can still run commands only on codex (its sandbox). On claude "
                "and antigravity it can only read, so give a check that needs tests run to codex.",
                f"`wait` returns after at most {DEFAULTS['wait_seconds']} seconds even if jobs "
                "are still running: call it again until no job is queued or running.",
                "tell the user (`trio cap` raises it). Never raise it yourself."):
            self.assertIn(line, rules)

    def test_spend_table_matches_defaults(self):
        rows = {row[0].strip("`"): row for row in self.table_rows()}
        for level, s in DEFAULTS["spend"].items():
            n = s["subagents"]
            subagents = "any" if n < 0 else "none" if n == 0 else f"up to {n}"
            ceiling = fmt_tokens(s["ceiling"]) if s["ceiling"] else "none"
            expected = [level, s["manager"], s["worker"], subagents,
                        str(s["review_rounds"]), str(s["parallel"]), ceiling]
            self.assertEqual([c.strip("`") for c in rows[level]], expected)

    def test_board_read_describes_unreachable_messages(self):
        [row] = [r for r in self.table_rows() if r[0] == "`board_read`"]
        self.assertIn("Older messages cannot be read through this tool", row[1])

    def test_delegate_row_lists_board(self):
        [row] = [r for r in self.table_rows() if r[0] == "`delegate`"]
        optional = row[1].split("optional", 1)[1].split(")", 1)[0]
        self.assertIn("`board`", optional)

    def test_worker_section(self):
        section = self.text.split("## If you were briefed by trio", 1)[1]
        self.assertIn("not available to workers", section)
        self.assertNotIn("You may use", section)
        self.assertNotIn("board_post", section)
        self.assertNotIn("board_read", section)

    def test_recipes_match_team(self):
        for flow, recipe in RECIPES.items():
            for step in recipe.splitlines():
                self.assertIn(step[3:], self.text, f"{flow}: {step}")


class ReadmeTests(SetupTestCase):
    def test_readme_config_and_job_limits(self):
        text = " ".join((REPO / "README.md").read_text().split())
        for sentence in (
                "trio rejects unknown config keys and names the offending key in the error line.",
                "A dead runner can leave a job `running` for up to about 15 seconds "
                "before trio marks it `failed`.",
                "Claude jobs run with background commands switched off."):
            with self.subTest(sentence=sentence):
                self.assertIn(sentence, text)

    def test_readme(self):
        text = (REPO / "README.md").read_text()
        self.assertLess(len(text.splitlines()), 115)
        for word in ("./trio setup", "trio doctor", "trio setup --remove", "trio run",
                     "trio status", "trio log", "trio stop", "trio cap"):
            self.assertIn(word, text)

    def test_readme_wrapping_and_leftovers(self):
        text = (REPO / "README.md").read_text()
        for line in text.splitlines():
            if not line.startswith("|"):
                self.assertLessEqual(len(line), 100, line)
        self.assertIn("When a job ends, trio also stops whatever the tool started that still "
                      "carries the job's marker in its environment. It misses processes started "
                      "with a cleaned environment.", " ".join(text.split()))

    def test_readme_names_the_antigravity_limit(self):
        text = (REPO / "README.md").read_text()
        limits = " ".join(text.split("## Known limits")[1].split("##")[0].split())
        self.assertIn(
            "- A read-only job (a checker, a council answer) can run commands only on Codex. "
            "Claude refuses them and carries on; Antigravity refuses what nobody is there to "
            "approve. trio tells the worker so, and if a call "
            "is refused anyway it asks once more for an answer. To allow a command, add a rule "
            "to Antigravity's own settings, for example `command(pytest)` under "
            "`permissions.allow`.", limits)

    def test_readme_skills_column_and_paragraph(self):
        text = (REPO / "README.md").read_text()
        rows = [[c.strip().strip("`") for c in line.strip().strip("|").split("|")]
                for line in text.splitlines() if line.startswith("| `")]
        header = next(line for line in text.splitlines() if line.startswith("| Spend"))
        cells = [c.strip() for c in header.strip("|").split("|")]
        self.assertEqual(cells[3:5], ["Worker subagents", "Skills in jobs"])
        got = {r[0]: r[4] for r in rows if r[0] in DEFAULTS["spend"]}
        self.assertEqual(got, {k: "on" if v["skills"] else "off"
                               for k, v in DEFAULTS["spend"].items()})
        self.assertIn(
            "The ceiling counts fresh input plus output tokens. Edit the levels in the config. "
            "With skills off, jobs on Claude and Antigravity start without your skills and "
            "slash commands, which about halves what a Claude job costs to start (roughly 14k "
            "to 7k tokens). Set `skills = true` under `[spend.<level>]` to give them back.",
            " ".join(text.split()))

    def test_readme_lines_of_this_wave(self):
        text = (REPO / "README.md").read_text()
        flat = " ".join(text.split())
        limits = " ".join(text.split("## Known limits")[1].split("##")[0].split())
        for line in (
                "It needs Linux, Python 3.11 or newer at `/usr/bin/python3` (standard library "
                "only), and the tools you put on a team, signed in.",
                "`trio run` exits 0 when done, 3 when done with review issues left unresolved, "
                "1 when stopped or failed, 2 when trio refuses the command (bad usage, an unknown run "
                "or tool, a missing program), 130 when interrupted.",
                "The first time, your tool may ask you to approve trio's tools; allow them. With "
                "nobody there to ask (a headless session), Claude Code needs `--allowedTools`, "
                "Codex needs `--approve-for-me`, and Antigravity needs allow rules in its own "
                "settings: it names the rule when it refuses, for example "
                "`mcp(trio/team_start)`."):
            self.assertIn(line, flat)
        self.assertIn("trio usage             # tokens trio's jobs used per day, last 7 days "
                      "(--days N)", text)
        self.assertIn(
            "- A Claude job costs about 18k tokens more when no job like it ran in the last "
            "hour or so: Claude Code writes its prompt cache then, and trio counts cache "
            "writes. A job with another answer format pays it separately, so a `lead` manager "
            "uses one format for its plan and its reviews.", limits)
        self.assertNotIn("The first Claude job after about an hour", text)
        spend = " ".join(text.split("## Spend levels")[1].split("\n## ")[0].split())
        self.assertTrue(spend.endswith(
            "Set `skills = true` under `[spend.<level>]` to give them back. Set `day_ceiling` in "
            "the config for all runs combined (default 0 for none). At the daily cap, jobs finish "
            "but no job or run starts until midnight. Codex reports usage only at turn end. A Codex "
            "job stopped before it has reported any usage counts as its cap or, if larger, its "
            "prompt's estimate."), spend)
        self.assertIn("trio cap r7 2M         # raise the ceiling of a run an agent is still "
                      "driving (0 for none)", text)
        for line in (
                "- A `trio run` that stops at its ceiling cannot be continued: start it again "
                "with a higher `--cap`. `trio cap` is for a run an agent inside a tool is still "
                "driving.",
                "- After all jobs finish, `trio status` shows a run driven inside a tool "
                "as `idle`, never `done`.",
                "- Workers are kept from starting teams by their environment and their place in "
                "the process tree; a worker that detaches itself from both is not caught."):
            self.assertIn(line, limits)


class DesignDocTests(SetupTestCase):
    def test_file_list_includes_cleanup_and_answer_format(self):
        text = (REPO / "docs" / "superpowers" / "specs" / "2026-12-11-trio-design.md").read_text()
        files = text.split("## Files to create")[1].split("```")[1]
        for name in ("leftovers", "answer_format"):
            self.assertRegex(files, rf"triolib/{name}\.py +\S")

    def test_real_tool_findings_are_wrapped(self):
        text = (REPO / "docs" / "superpowers" / "specs" / "2026-12-11-trio-design.md").read_text()
        section = text.split("### Real-tool findings", 1)[1].split("\n## ", 1)[0]
        long = [line for line in section.splitlines() if len(line) > 85]
        self.assertEqual(long, [])

    def test_lines_of_this_wave(self):
        text = (REPO / "docs" / "superpowers" / "specs" / "2026-12-11-trio-design.md").read_text()
        flat = " ".join(text.split())
        self.assertIn(
            "If the runner has just died, `cancel` can leave the job showing `running` for "
            "up to about 15 seconds before the next sweep marks it `failed`.", flat)
        self.assertNotIn("makes the second job refuse", flat)
        self.assertIn(
            "Each level also says whether jobs may use the tool's skills and slash commands "
            "(`skills`): off at `low` and `medium`, on at `high` and `max`.", flat)
        self.assertIn(
            "- **Start-up cost and skills:** a one-word headless Claude job cost 13.6k, 11.6k "
            "and 13.6k fresh tokens as trio first started it, and 6.5k, 6.5k, 6.6k and 6.4k "
            "with `--disable-slash-commands`; `--strict-mcp-config` on top made it no cheaper. "
            "On Antigravity the same option took 2.8k to 2.2k. So the `low` and `medium` "
            "levels start jobs without skills.", flat)
        for line in (
                "- Ceiling: `--cap 1` stops the first job over its cap with a clear message. From "
                "inside a tool, `trio cap <run> 100000` lets the manager go on; a `trio run` is "
                "started again with a higher `--cap`.",
                "- **Module path:** trio's command, MCP server and runner run in Python's isolated mode "
                "(`-I`) and add only trio's own folder to the module path, "
                "so nothing in the working folder or in `PYTHONPATH` can be imported by trio. "
                "The tools still get the person's own `PYTHONPATH`.",
                "A `trio run` that stops at its ceiling cannot be continued",
                "- A run driven from inside a tool is never marked done: `trio status` shows it "
                "`idle` once its jobs have finished.",
                "- **Managers without a person:** a headless Claude Code session drives trio when "
                "started with `--allowedTools` naming trio's tools, and a headless Codex session "
                "when started with `--approve-for-me` (its automatic review approved every trio "
                "call). A headless Antigravity session cannot: nobody is there to approve "
                "`mcp(trio/team_start)`, and the turn ends with no answer. In an interactive "
                "session each tool asks the person instead.",
                "- **Codex probes the server** with `resources/list` (its `list_mcp_resources` "
                "tool); trio answers with an empty list.",
                "- **Real runs with skills off** (`low`): `pair` 23k tokens (30k before) and "
                "`lead` 22k (43k before). A Claude job cost about 18k more when no job like it "
                "had run in the last hour or so (a `lead` run right after the change cost 58k): "
                "Claude Code writes its prompt cache then, and trio counts cache writes as fresh "
                "input; the plan and the reviews of a lead run used to have two answer formats "
                "and paid this twice.",
                "- A Claude job costs about 18k tokens more when no job like it ran in the last "
                "hour or so: Claude Code writes its prompt cache then, and trio counts cache "
                "writes. A job with another answer format pays it separately, so a `lead` manager "
                "uses one format for its plan and its reviews.",
                "- `day_ceiling` in the config sets a ceiling for all runs of a day together (0, "
                "the default, means none): once the day's total reaches it no run or job starts "
                "until midnight; jobs already running finish. It counts the jobs created since "
                "local midnight as `trio usage` does, and is checked when a run starts and when "
                "a job is admitted."):
            self.assertIn(line, flat)
        self.assertNotIn("The first Claude job after about an hour", flat)
        rules = " ".join(flat.split("**Ceiling rules**")[1].split("**What the meter counts**")[0]
                         .split())
        self.assertIn("- `day_ceiling` in the config", rules)
