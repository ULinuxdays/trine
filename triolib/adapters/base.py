import json
import re
import sys
from dataclasses import dataclass, field
from types import MappingProxyType

from triolib.config import MAX_TOKENS
from triolib.usage import Usage


@dataclass
class JobSpec:
    prompt: str
    tier: str
    read_only: bool
    session_id: "str | None" = None
    schema: "dict | None" = None
    schema_file: "str | None" = None
    model: "str | None" = None
    skills: bool = True   # False: start without the tool's skills and slash commands


@dataclass
class ParseState:
    session_id: "str | None" = None
    text: str = ""
    structured: "dict | None" = None
    usage: Usage = Usage()
    usage_reported: bool = False   # a usage event arrived, even one of all zeros
    finished: bool = False
    result_count: int = 0   # for tools that can finish more than once per process
    error: "str | None" = None
    denied: list = field(default_factory=list)   # refused actions, when they cost the answer
    scratch: dict = field(default_factory=dict, repr=False)  # adapter-private


class Adapter:
    name: str
    top_tier: str
    env = MappingProxyType({})
    cumulative: bool = False
    reports_at_end: bool = False   # usage only in the last event: none while it works
    read_only_commands: bool = False   # read-only mode can still run shell commands
    read_only_note: str = ""   # a rule line for this tool's read-only jobs

    def command(self, bin: str, spec: JobSpec) -> "list[str]":
        raise NotImplementedError

    def feed(self, state: ParseState, line: str) -> None:
        event = parse_line(line)
        if event is not None:
            self.handle(state, event)

    def handle(self, state: ParseState, event: dict) -> None:
        raise NotImplementedError


def parse_line(line: str) -> "dict | None":
    """The JSON object on this line, or None for anything else; its strings hold no lone
    surrogate."""
    try:
        event = json.loads(line, parse_int=_whole_number)
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict):
        return None
    return without_lone_surrogates(event) if _SURROGATE_ESCAPE.search(line) else event


class _TooLong:
    """Stands for a JSON integer too long for Python to convert, so the event is kept.
    Only as_int reads it (as a token figure past any bound); structured_answer refuses it."""
    __slots__ = ("negative",)

    def __init__(self, negative: bool):
        self.negative = negative

    def __repr__(self) -> str:
        return "<integer too long>"


def _whole_number(text: str) -> "int | _TooLong":
    limit = sys.get_int_max_str_digits()
    if limit and len(text.lstrip("-")) > limit:
        return _TooLong(text.startswith("-"))
    return int(text)


_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")   # the only way JSON text can make one


def _fixed(text: str) -> str:
    return _LONE_SURROGATE.sub("\ufffd", text)


def without_lone_surrogates(value):
    """`value` with every unpaired surrogate in its strings (keys too) replaced by U+FFFD.

    JSON turns an escape such as `"\\ud83d"` that is not half of a pair into a lone
    surrogate, which sqlite and any UTF-8 file refuse. Containers are cleaned in place,
    without recursion: the JSON may be nested as deep as the parser allows."""
    if isinstance(value, str):
        return _fixed(value)
    stack = [value] if isinstance(value, (dict, list)) else []
    while stack:
        node = stack.pop()
        items = list(node.items()) if isinstance(node, dict) else list(enumerate(node))
        if isinstance(node, dict):
            node.clear()
        for key, item in items:
            if isinstance(item, str):
                item = _fixed(item)
            elif isinstance(item, (dict, list)):
                stack.append(item)
            node[_fixed(key) if isinstance(key, str) else key] = item
    return value


def dash_safe(prompt: str) -> str:
    return "\n" + prompt if prompt.startswith("-") else prompt


def as_int(value) -> int:
    """A token count from a tool's stream: a whole number from 0 to MAX_TOKENS. Anything
    negative or not a whole number counts as 0, anything larger as MAX_TOKENS."""
    if isinstance(value, _TooLong):
        return 0 if value.negative else MAX_TOKENS
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return 0
    return min(value, MAX_TOKENS)


def structured_answer(value: dict) -> "dict | None":
    """A structured answer as it came, or None if it holds an integer too long to convert:
    that cannot be kept as it came, and no other number may stand in for it."""
    stack = [value]
    while stack:
        node = stack.pop()
        for item in node.values() if isinstance(node, dict) else node:
            if isinstance(item, _TooLong):
                return None
            if isinstance(item, (dict, list)):
                stack.append(item)
    return value


_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")


def checked_session_id(value) -> "str | None":
    """A session id from the tool's output, or None unless it is plainly one.

    It goes back onto a command line, so nothing that could read as an option or hold spaces.
    """
    return value if isinstance(value, str) and _SESSION_ID.fullmatch(value) else None
