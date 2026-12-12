import math
import tomllib
from pathlib import Path

from .paths import config_path

TOOLS = ("claude", "codex", "antigravity")
TIERS = ("low", "medium", "high", "xhigh", "max")
FLOWS = ("lead", "council", "relay", "pair")

DEFAULT_CONFIG_TOML = """\
default_manager = "claude"
job_share = 0.34
job_timeout_minutes = 30
wait_seconds = 45
poll_seconds = 0.5
max_depth = 1
# most tokens all runs together may use per day; 0 = no limit
day_ceiling = 0

[tools.claude]
bin = "claude"
[tools.codex]
bin = "codex"
[tools.antigravity]
bin = "agy"
# Optional model per tier, e.g.:  [tools.claude.models]  low = "sonnet"

[weights]
claude = 1.0
codex = 1.0
antigravity = 1.0

[spend.low]
manager = "medium"
worker = "low"
subagents = 0
skills = false
review_rounds = 1
parallel = 2
ceiling = 300000
[spend.medium]
manager = "high"
worker = "low"
subagents = 2
skills = false
review_rounds = 2
parallel = 2
ceiling = 1000000
[spend.high]
manager = "xhigh"
worker = "medium"
subagents = 4
skills = true
review_rounds = 3
parallel = 3
ceiling = 3000000
[spend.max]
manager = "max"
worker = "high"
subagents = -1
skills = true
review_rounds = 5
parallel = 3
ceiling = 0

[modes.lead]
flow = "lead"
[modes.council]
flow = "council"
[modes.relay]
flow = "relay"
[modes.pair]
flow = "pair"
# Custom mode: flow plus any of manager, workers, manager_tier, worker_tier
"""

DEFAULTS = tomllib.loads(DEFAULT_CONFIG_TOML)

_ALIASES = {"agy": "antigravity"}


class ConfigError(Exception):
    pass


def canonical_tool(name: str) -> str:
    key = str(name).strip().lower()
    key = _ALIASES.get(key, key)
    if key not in TOOLS:
        raise ConfigError(f"unknown tool {name!r}: use claude, codex or antigravity")
    return key


MAX_TOKENS = 2 ** 63 - 1   # the most the store can hold


def parse_tokens(value) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"bad token count {value!r}")
    bad = ConfigError(f"bad token count {value!r}: use e.g. 500k or 2M")
    if isinstance(value, int):
        if abs(value) > MAX_TOKENS:
            raise bad
        return value
    text = str(value).strip().lower()
    mult = {"k": 1000, "m": 1000000}.get(text[-1:], 1)
    body = text[:-1] if mult != 1 else text
    try:
        amount = float(body) * mult
    except ValueError:
        raise bad from None
    if not math.isfinite(amount) or abs(amount) > MAX_TOKENS:
        raise bad
    tokens = int(round(amount))
    if tokens == 0 and amount != 0:   # 0 means "no ceiling": never reach it by rounding
        raise ConfigError(f"bad token count {value!r}: less than 1 token; use 0 for no ceiling")
    return tokens


def fmt_tokens(n: int) -> str:
    if n < 1000:
        return str(n)
    if n < 999500:
        return f"{round(n / 1000)}k"
    return f"{n / 1000000:.1f}M"


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _validate(cfg: dict, fail) -> None:
    def positive(key, v):
        if not _is_num(v) or v <= 0:
            fail(key, "must be a number greater than 0")

    def tier(key, v):
        if v not in TIERS:
            fail(key, f"must be one of {', '.join(TIERS)}")

    def tool(key, v):
        try:
            canonical_tool(v)
        except ConfigError:
            fail(key, "use claude, codex or antigravity")

    def table(key, v):
        if not isinstance(v, dict):
            fail(key, "must be a table")
        return v

    tool("default_manager", cfg["default_manager"])
    for key in ("job_share", "job_timeout_minutes", "wait_seconds", "poll_seconds"):
        positive(key, cfg[key])
    if not _is_int(cfg["max_depth"]) or cfg["max_depth"] < 0:
        fail("max_depth", "must be a whole number, 0 or more")
    if not _is_int(cfg["day_ceiling"]) or cfg["day_ceiling"] < 0:
        fail("day_ceiling", "must be a whole number, 0 or more")

    for name, t in table("tools", cfg["tools"]).items():
        if name not in TOOLS:
            fail(f"tools.{name}", "use claude, codex or antigravity")
        if not isinstance(t, dict) or not isinstance(t.get("bin"), str) or not t["bin"]:
            fail(f"tools.{name}.bin", "must be a non-empty string")
        for tr, model in table(f"tools.{name}.models", t.get("models", {})).items():
            if tr not in TIERS or not isinstance(model, str):
                fail(f"tools.{name}.models.{tr}", "must map a tier to a model name")

    for name, w in table("weights", cfg["weights"]).items():
        if name not in TOOLS:
            fail(f"weights.{name}", "use claude, codex or antigravity")
        positive(f"weights.{name}", w)

    for level, s in table("spend", cfg["spend"]).items():
        if level not in TIERS:
            fail(f"spend.{level}", f"must be one of {', '.join(TIERS)}")
        table(f"spend.{level}", s)
        for key in ("manager", "worker"):
            tier(f"spend.{level}.{key}", s.get(key))
        if not _is_int(s.get("subagents")) or s["subagents"] < -1:
            fail(f"spend.{level}.subagents", "must be a whole number, -1 or more")
        if not isinstance(s.get("skills", True), bool):
            fail(f"spend.{level}.skills", "must be true or false")
        for key in ("review_rounds", "parallel"):
            if not _is_int(s.get(key)) or s[key] < (1 if key == "parallel" else 0):
                fail(f"spend.{level}.{key}", "must be a whole number")
        if not _is_int(s.get("ceiling")) or s["ceiling"] < 0:
            fail(f"spend.{level}.ceiling", "must be a whole number, 0 or more")

    for name, m in table("modes", cfg["modes"]).items():
        p = f"modes.{name}"
        if not isinstance(m, dict) or m.get("flow") not in FLOWS:
            fail(f"{p}.flow", f"must be one of {', '.join(FLOWS)}")
        if "manager" in m:
            tool(f"{p}.manager", m["manager"])
        if "workers" in m:
            ws = m["workers"]
            if not isinstance(ws, list):
                fail(f"{p}.workers", "must be a list of tools")
            for w in ws:
                tool(f"{p}.workers", w)
        for key in ("manager_tier", "worker_tier"):
            if key in m:
                tier(f"{p}.{key}", m[key])


def skills_for(config: dict, spend) -> bool:
    """Whether jobs at this spend level may use the tool's skills; true for an unknown level."""
    level = config["spend"].get(spend)
    return level.get("skills", True) if isinstance(level, dict) else True


def load_config(path: Path | None = None) -> dict:
    path = Path(path) if path else config_path()

    def fail(key, msg):
        raise ConfigError(f"{path}: {key}: {msg}")

    user = {}
    try:
        present = path.exists()
    except OSError as e:
        raise ConfigError(f"{path}: cannot read ({e.strerror or e})") from None
    if present:
        try:
            user = tomllib.loads(path.read_bytes().decode("utf-8"))
        except UnicodeDecodeError:
            raise ConfigError(f"{path}: not valid UTF-8") from None
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{path}: not valid TOML ({e})") from None
        except RecursionError:
            raise ConfigError(f"{path}: not valid TOML (nested too deeply)") from None
        except OSError as e:
            raise ConfigError(f"{path}: cannot read ({e.strerror})") from None
    cfg = _merge(DEFAULTS, user)
    _validate(cfg, fail)
    return cfg
