import difflib
import math
import re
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


WEEK_MINUTES = 7 * 24 * 60
WEEK_SECONDS = WEEK_MINUTES * 60
MAX_WEIGHT = 1000
MAX_COUNT = 100
MAX_DEPTH = 10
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
    def above0(key, v, high):
        if not _is_num(v) or not 0 < v <= high:
            fail(key, f"must be a number above 0 and at most {high}")

    def whole(key, v, low, high):
        if not _is_int(v) or not low <= v <= high:
            fail(key, f"must be a whole number from {low} to {high}")

    def tier(key, v):
        if v not in TIERS:
            fail(key, f"must be one of {', '.join(TIERS)}")

    def tool(key, v):
        try:
            canonical_tool(v)
        except ConfigError:
            fail(key, "use claude, codex or antigravity")

    def table(key, v, known=None, what="key"):
        if not isinstance(v, dict):
            fail(key, "must be a table")
        if known is not None:
            for name in v:
                if name not in known:
                    match = difflib.get_close_matches(name, known, n=1)
                    hint = f"did you mean {match[0]}?" if match else f"known: {', '.join(known)}"
                    fail(f"{key}.{name}" if key else name, f"unknown {what}; {hint}")
        return v

    table("", cfg, DEFAULTS)
    tool("default_manager", cfg["default_manager"])
    above0("job_share", cfg["job_share"], 1)
    above0("job_timeout_minutes", cfg["job_timeout_minutes"], WEEK_MINUTES)
    above0("wait_seconds", cfg["wait_seconds"], WEEK_SECONDS)
    above0("poll_seconds", cfg["poll_seconds"], 60)
    whole("max_depth", cfg["max_depth"], 1, MAX_DEPTH)
    whole("day_ceiling", cfg["day_ceiling"], 0, MAX_TOKENS)

    for name, t in table("tools", cfg["tools"], TOOLS, "tool").items():
        table(f"tools.{name}", t, ("bin", "models"))
        if not isinstance(t.get("bin"), str) or not t["bin"]:
            fail(f"tools.{name}.bin", "must be a non-empty string")
        models = table(f"tools.{name}.models", t.get("models", {}), TIERS, "tier")
        for tr, model in models.items():
            if not isinstance(model, str):
                fail(f"tools.{name}.models.{tr}", "must map a tier to a model name")

    for name, w in table("weights", cfg["weights"], TOOLS, "tool").items():
        above0(f"weights.{name}", w, MAX_WEIGHT)

    for level, s in table("spend", cfg["spend"], TIERS, "spend level").items():
        table(f"spend.{level}", s, DEFAULTS["spend"]["low"])
        for key in ("manager", "worker"):
            tier(f"spend.{level}.{key}", s.get(key))
        whole(f"spend.{level}.subagents", s.get("subagents"), -1, MAX_COUNT)
        if not isinstance(s.get("skills", True), bool):
            fail(f"spend.{level}.skills", "must be true or false")
        for key in ("review_rounds", "parallel"):
            whole(f"spend.{level}.{key}", s.get(key), 1, MAX_COUNT)
        whole(f"spend.{level}.ceiling", s.get("ceiling"), 0, MAX_TOKENS)

    for name, m in table("modes", cfg["modes"]).items():
        p = f"modes.{name}"
        table(p, m, ("flow", "manager", "workers", "manager_tier", "worker_tier"))
        if m.get("flow") not in FLOWS:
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
        key = key.replace("\n", "\\n").replace("\r", "\\r")
        key = re.sub(r"[\x00-\x1f\x7f-\x9f]", "?", key)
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
        except ValueError as e:   # TOMLDecodeError or an integer past Python’s digit limit
            raise ConfigError(f"{path}: not valid TOML ({e})") from None
        except RecursionError:
            raise ConfigError(f"{path}: not valid TOML (nested too deeply)") from None
        except OSError as e:
            raise ConfigError(f"{path}: cannot read ({e.strerror})") from None
    cfg = _merge(DEFAULTS, user)
    _validate(cfg, fail)
    return cfg
