"""Clean text for command output."""
import re

_UNSHOWN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")   # control characters but \t and \n
_TERMINAL_FORMAT = re.compile("[\u2028-\u202e\u2066-\u2069]")


def shown(text, *, terminal=True) -> str:
    """Strip CR and mask controls except LF and tab. On terminals also mask
    Unicode line separators and bidirectional overrides, embeddings and isolates."""
    clean = _UNSHOWN.sub("?", str(text).replace("\r", ""))
    return _TERMINAL_FORMAT.sub("?", clean) if terminal else clean
