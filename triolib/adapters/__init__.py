from triolib.config import canonical_tool

from .agy import AgyAdapter
from .base import Adapter, JobSpec, ParseState
from .claude import ClaudeAdapter
from .codex import CodexAdapter

_ADAPTERS = {"claude": ClaudeAdapter, "codex": CodexAdapter, "antigravity": AgyAdapter}


def get_adapter(tool: str) -> Adapter:
    return _ADAPTERS[canonical_tool(tool)]()


__all__ = ["Adapter", "JobSpec", "ParseState", "get_adapter"]
