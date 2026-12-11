import json
import re
from dataclasses import dataclass, field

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
    finished: bool = False
    error: "str | None" = None
    denied: list = field(default_factory=list)   # refused actions, when they cost the answer
    scratch: dict = field(default_factory=dict, repr=False)  # adapter-private


class Adapter:
    name: str
    cumulative: bool = False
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
    """The JSON object on this line, or None for anything else."""
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def dash_safe(prompt: str) -> str:
    return "\n" + prompt if prompt.startswith("-") else prompt


def as_int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")


def checked_session_id(value) -> "str | None":
    """A session id from the tool's output, or None unless it is plainly one.

    It goes back onto a command line, so nothing that could read as an option or hold spaces.
    """
    return value if isinstance(value, str) and _SESSION_ID.fullmatch(value) else None
