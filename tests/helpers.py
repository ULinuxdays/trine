import os
import shutil
import tempfile
import unittest
from pathlib import Path

from outside_runner import leave_runner

leave_runner()   # before any test: under a trio runner the tests restart outside it

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"
FAKES = ROOT / "fakes"

_ENV_KEYS = ("TRIO_HOME", "TRIO_CONFIG", "FAKE_LOG",
             "TRIO_DEPTH", "TRIO_RUN", "TRIO_JOB", "TRIO_CALLER")


def plant_decoys(folder):
    """Modules in `folder` that break anything importing them from there."""
    (folder / "string.py").write_text("raise ImportError('decoy string.py imported')\n")
    (folder / "triolib").mkdir()
    (folder / "triolib" / "__init__.py").write_text("raise ImportError('decoy triolib imported')\n")


def damage_database(db):
    """Fill every page of a closed sqlite file but the first with garbage: the file still
    opens (its schema is on the first page), and reading any table then fails."""
    raw = bytearray(db.read_bytes())
    page = int.from_bytes(raw[16:18], "big")
    raw[page:] = b"garbage!" * ((len(raw) - page) // 8)
    db.write_bytes(bytes(raw))


class TrioTestCase(unittest.TestCase):
    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        self.addCleanup(self._restore_env)
        self.tmp = Path(tempfile.mkdtemp(prefix="trio-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for k in ("TRIO_DEPTH", "TRIO_RUN", "TRIO_JOB", "TRIO_CALLER"):
            os.environ.pop(k, None)
        self.home = self.tmp / "home"
        self.config_file = self.tmp / "config.toml"
        self.fake_log = self.tmp / "fake.log"
        os.environ["TRIO_HOME"] = str(self.home)
        os.environ["TRIO_CONFIG"] = str(self.config_file)
        os.environ["FAKE_LOG"] = str(self.fake_log)

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def write_config(self, extra_toml: str = "", top_toml: str = "") -> None:
        # Top-level keys must precede tables: top_toml and poll_seconds go first.
        top = top_toml.rstrip("\n") + "\n" if top_toml else ""
        if "poll_seconds" not in top:
            top += "poll_seconds = 0.05\n"
        text = (
            top
            + f'[tools.claude]\nbin = "{FAKES / "claude"}"\n'
            f'[tools.codex]\nbin = "{FAKES / "codex"}"\n'
            f'[tools.antigravity]\nbin = "{FAKES / "agy"}"\n'
            + extra_toml
        )
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text(text)
