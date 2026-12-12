import stat
import unittest

from helpers import TrioTestCase
from triolib.config import (ConfigError, canonical_tool, fmt_tokens,
                            load_config, parse_tokens, skills_for)
from triolib.config import DEFAULT_CONFIG_TOML, DEFAULTS, MAX_TOKENS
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
            "manager": "medium", "worker": "low", "subagents": 0, "skills": False,
            "review_rounds": 1, "parallel": 2, "ceiling": 300000})

    def test_day_ceiling_defaults_to_none(self):
        self.assertEqual(load_config()["day_ceiling"], 0)
        self.assertEqual(self.cfg('default_manager = "codex"\n')["day_ceiling"], 0)
        self.assertEqual(self.cfg("day_ceiling = 2000000\n")["day_ceiling"], 2000000)
        self.assertIn("\n# most tokens all runs together may use per day; 0 = no limit\n"
                      "day_ceiling = 0\n", DEFAULT_CONFIG_TOML)

    def test_day_ceiling_must_be_a_whole_number(self):
        for bad in ("-1", "1.5", '"2M"', "true", "[1]", "9223372036854775808"):
            self.config_file.write_text(f"day_ceiling = {bad}\n")
            with self.assertRaises(ConfigError, msg=bad) as cm:
                load_config()
            self.assertEqual(str(cm.exception),
                             f"{self.config_file}: day_ceiling: must be a whole number from 0 to {MAX_TOKENS}")

    def test_the_file_setup_writes_still_loads(self):
        self.assertEqual(self.cfg(DEFAULT_CONFIG_TOML), DEFAULTS)

    def test_numeric_limits(self):
        numbers = {"job_share": 1, "job_timeout_minutes": 10080, "wait_seconds": 604800,
                   "poll_seconds": 60, "weights.codex": 1000}
        integers = {"day_ceiling": (0, MAX_TOKENS), "max_depth": (1, 10),
                    "spend.low.ceiling": (0, MAX_TOKENS), "spend.low.parallel": (1, 100),
                    "spend.low.review_rounds": (1, 100), "spend.low.subagents": (-1, 100)}
        tops = dict(numbers)
        for key, high in numbers.items():
            self.check_range(key, [0, high + 1, "nan", "inf", "1e300", 10**400],
                             f"must be a number above 0 and at most {high}")
        for key, (low, high) in integers.items():
            self.check_range(key, [low - 1, high + 1, 2**63, "nan", "inf", "true", 1.5],
                             f"must be a whole number from {low} to {high}")
            tops[key] = high
        self.cfg("\n".join(f"{key} = {value}" for key, value in tops.items()))
        self.cfg("max_depth = 1\nspend.low.subagents = -1")

    def check_range(self, key, bad, message):
        for value in bad:
            with self.subTest(key=key, value=value):
                with self.assertRaises(ConfigError) as error:
                    self.cfg(f"{key} = {value}")
                self.assertEqual(str(error.exception), f"{self.config_file}: {key}: {message}")

    def test_skills_defaults(self):
        got = {k: v["skills"] for k, v in load_config()["spend"].items()}
        self.assertEqual(got, {"low": False, "medium": False, "high": True, "max": True})

    def test_a_level_override_without_skills_keeps_the_default(self):
        c = self.cfg("[spend.low]\nceiling = 5\n[spend.high]\nceiling = 5\n")
        self.assertEqual((c["spend"]["low"]["skills"], c["spend"]["high"]["skills"]),
                         (False, True))

    def test_a_custom_level_without_skills_gets_true(self):
        c = self.cfg('[spend.xhigh]\nmanager = "max"\nworker = "high"\nsubagents = 1\n'
                     'review_rounds = 1\nparallel = 1\nceiling = 5\n')
        self.assertIs(skills_for(c, "xhigh"), True)
        self.assertIs(skills_for(c, "gone"), True)
        self.assertIs(skills_for(c, "low"), False)

    def test_skills_must_be_a_boolean(self):
        for bad in ("1", '"yes"', "0", "[true]"):
            self.assertBad(f"[spend.low]\nskills = {bad}\n",
                           "spend.low.skills: must be true or false")

    def test_the_default_file_shows_skills_for_every_level(self):
        for level, want in (("low", "false"), ("medium", "false"), ("high", "true"),
                            ("max", "true")):
            block = DEFAULT_CONFIG_TOML.split(f"[spend.{level}]\n")[1].split("\n[")[0]
            lines = block.splitlines()
            self.assertEqual(lines[lines.index(next(x for x in lines
                                                    if x.startswith("subagents"))) + 1],
                             f"skills = {want}")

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

    def test_unused_helpers_are_gone(self):
        from triolib import config
        self.assertFalse(hasattr(config, "tier_min"))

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

    def test_integer_past_parser_limit(self):
        self.assertBad("day_ceiling = " + "9" * 5000)

    def test_broken_toml(self):
        self.assertBad("x = [")

    def test_a_config_nested_too_deeply_is_a_parse_error(self):
        for text in ("a = " + "[" * 2000 + "]" * 2000, "a = " + "{b = " * 2000 + "1" + "}" * 2000):
            self.config_file.write_text(text + "\n")
            with self.assertRaises(ConfigError) as cm:
                load_config()
            self.assertEqual(str(cm.exception),
                             f"{self.config_file}: not valid TOML (nested too deeply)")

    def test_unknown_names(self):
        for text, path, what, suggestion in (
                ("day_cieling = 5", "day_cieling", "key", "day_ceiling"),
                ("job_shar = 1", "job_shar", "key", "job_share"),
                ("[spend.hihg]", "spend.hihg", "spend level", "high"),
                ("[spend.low]\ncieling = 5", "spend.low.cieling", "key", "ceiling"),
                ("[modes.mine]\nworker = []", "modes.mine.worker", "key", "workers"),
                ('[tools.claude]\nbinary = "x"', "tools.claude.binary", "key", "bin"),
                ('[tools.claude.models]\nhihg = "opus"', "tools.claude.models.hihg", "tier", "high"),
                ("[tools.claud]", "tools.claud", "tool", "claude"),
                ("[weights]\ncodx = 1", "weights.codx", "tool", "codex"),
                ("[sped.low]", "sped", "key", "spend")):
            with self.subTest(text=text):
                with self.assertRaises(ConfigError) as error:
                    self.cfg(text)
                self.assertEqual(str(error.exception), f"{self.config_file}: {path}: "
                                 f"unknown {what}; did you mean {suggestion}?")

    def test_unknown_names_without_a_match(self):
        self.assertBad("zzz = 1", "zzz: unknown key; known: " + ", ".join(DEFAULTS))
        self.assertBad("[tools.gpt]", "tools.gpt: unknown tool; known: claude, codex, antigravity")
        self.assertBad('"bad\\nkey" = 1', r"bad\nkey: unknown key")

    def test_custom_mode_and_model_names(self):
        self.cfg('[modes.anything-goes]\nflow = "pair"\n[modes."50%"]\nflow = "lead"\n'
                 '[tools.claude.models]\nhigh = "custom-model"')
        self.assertBad("[tools.claude.models.high]\nname = 1", "tools.claude.models.high")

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
