import stat
import unittest

from helpers import TrioTestCase
from triolib.config import (ConfigError, canonical_tool, fmt_tokens,
                            load_config, parse_tokens, tier_min)
from triolib import paths


class ConfigTests(TrioTestCase):
    def cfg(self, text):
        self.config_file.write_text(text)
        return load_config()

    def assertBad(self, text, *needles):
        self.config_file.write_text(text)
        with self.assertRaises(ConfigError) as cm:
            load_config()
        msg = str(cm.exception)
        self.assertIn(str(self.config_file), msg)
        for n in needles:
            self.assertIn(n, msg)

    def test_defaults_without_file(self):
        self.assertEqual(load_config()["spend"]["low"], {
            "manager": "medium", "worker": "low", "subagents": 0,
            "review_rounds": 1, "parallel": 2, "ceiling": 300000})

    def test_partial_override_deep_merges(self):
        c = self.cfg("[spend.low]\nceiling = 5\n")
        self.assertEqual(c["spend"]["low"]["ceiling"], 5)
        self.assertEqual(c["spend"]["low"]["worker"], "low")
        self.assertEqual(c["spend"]["high"]["ceiling"], 3000000)

    def test_canonical_tool(self):
        self.assertEqual(canonical_tool("agy"), "antigravity")
        self.assertEqual(canonical_tool("Antigravity"), "antigravity")
        self.assertEqual(canonical_tool("codex"), "codex")
        with self.assertRaises(ConfigError) as cm:
            canonical_tool("gpt")
        self.assertIn("use claude, codex or antigravity", str(cm.exception))

    def test_tier_min(self):
        self.assertEqual(tier_min("high", "low"), "low")
        self.assertEqual(tier_min("medium", "max"), "medium")

    def test_parse_tokens(self):
        self.assertEqual(parse_tokens("500k"), 500000)
        self.assertEqual(parse_tokens("2M"), 2000000)
        self.assertEqual(parse_tokens(1200), 1200)

    def test_parse_tokens_refuses_what_is_not_a_count(self):
        for value in ("inf", "-inf", "nan", "infk", "1e999", "1e999k", "1e30", "9" * 400):
            with self.assertRaises(ConfigError, msg=value) as cm:
                parse_tokens(value)
            self.assertEqual(str(cm.exception), f"bad token count {value!r}: use e.g. 500k or 2M")

    def test_parse_tokens_refuses_an_amount_that_rounds_to_zero(self):
        for value in ("0.4", "0.0004k"):
            with self.assertRaises(ConfigError, msg=value) as cm:
                parse_tokens(value)
            self.assertEqual(str(cm.exception),
                             f"bad token count {value!r}: less than 1 token; use 0 for no ceiling")
        self.assertEqual(parse_tokens("0"), 0)
        self.assertEqual(parse_tokens("0.6"), 1)

    def test_config_that_is_not_utf8(self):
        self.config_file.write_bytes(b"default_manager = \"cl\xffaude\"\n")
        with self.assertRaises(ConfigError) as cm:
            load_config()
        self.assertEqual(str(cm.exception), f"{self.config_file}: not valid UTF-8")

    def test_fmt_tokens(self):
        self.assertEqual(fmt_tokens(850), "850")
        self.assertEqual(fmt_tokens(151234), "151k")
        self.assertEqual(fmt_tokens(1300000), "1.3M")

    def test_broken_toml(self):
        self.assertBad("x = [")

    def test_bad_tier(self):
        self.assertBad('[spend.low]\nworker = "lo"\n', "spend.low.worker")

    def test_bad_flow(self):
        self.assertBad('[modes.mine]\nflow = "swarm"\n', "modes.mine.flow")

    def test_bad_mode_manager(self):
        self.assertBad('[modes.mine]\nflow = "lead"\nmanager = "gpt"\n',
                       "modes.mine.manager")

    def test_bad_job_share(self):
        self.assertBad("job_share = 0\n", "job_share")

    def test_wrong_type_tables(self):
        cases = [
            ("tools = 5\n", "tools"),
            ("weights = 5\n", "weights"),
            ("spend = 5\n", "spend"),
            ("[spend]\nlow = 5\n", "spend.low"),
            ('[tools.claude]\nmodels = "x"\n', "tools.claude.models"),
            ("modes = 5\n", "modes"),
            ("[modes]\nmine = 5\n", "modes.mine"),
        ]
        for text, key in cases:
            with self.subTest(text=text):
                self.assertBad(text, key)

    def test_write_config_uses_fakes(self):
        self.write_config()
        c = load_config()
        self.assertTrue(c["tools"]["claude"]["bin"].endswith("fakes/claude"))
        self.assertEqual(c["poll_seconds"], 0.05)


class PathTests(TrioTestCase):
    def test_paths(self):
        self.assertEqual(paths.state_dir(), self.home)
        self.assertTrue(self.home.is_dir())
        self.assertEqual(paths.config_path(), self.config_file)
        self.assertEqual(paths.db_path(), self.home / "trio.db")
        self.assertEqual(paths.log_path("j1"), self.home / "logs" / "j1.log")
        self.assertTrue((self.home / "logs").is_dir())
        self.assertEqual(paths.err_path("j1").name, "j1.err")
        self.assertEqual(paths.schema_path("j1").name, "j1.schema.json")

    def test_new_state_and_logs_folders_are_private(self):
        paths.log_path("j1")
        for folder in (self.home, self.home / "logs"):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700, folder)

    def test_existing_folders_keep_their_mode(self):
        (self.home / "logs").mkdir(parents=True)
        for folder in (self.home, self.home / "logs"):
            folder.chmod(0o755)
        paths.log_path("j1")
        for folder in (self.home, self.home / "logs"):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o755, folder)


if __name__ == "__main__":
    unittest.main()
