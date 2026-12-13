"""Prompt instructions and checks for tools that return JSON as text."""
import json
import re

FORMAT_NOTE = ("Your final message must be one JSON object that matches this JSON Schema. "
               "Give only the object: no code fence and no other text.\n{schema}")


def format_note(schema: dict) -> str:
    return FORMAT_NOTE.format(schema=json.dumps(schema, separators=(",", ":")))


def _candidates(text):
    yield text.strip()
    fence = re.search(r"```\w*[ \t]*\r?\n", text)
    if fence:
        end = text.find("```", fence.end())
        if end >= 0:
            yield text[fence.end():end]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        yield text[start:end + 1]


def _invalid_constant(name):
    raise ValueError(name)   # NaN and Infinity are not JSON


def extract_object(text: str) -> "dict | None":
    for candidate in _candidates(text):
        try:
            value = json.loads(candidate, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            return value
    return None


_TYPES = {
    "object": (dict, "an object", "objects"),
    "array": (list, "a list", "lists"),
    "string": (str, "a string", "strings"),
    "boolean": (bool, "a boolean", "booleans"),
    "integer": (int, "an integer", "integers"),
    "number": ((int, float), "a number", "numbers"),
    "null": (type(None), "null", "null"),
}


def _too_deep(value, depth=0):
    if depth > 50:
        return True
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return False
    return any(_too_deep(child, depth + 1) for child in children)


def _equal(a, b):
    """JSON equality, including the distinction between true and 1 inside containers."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _check(value, schema, subject="", plural=False):
    if not isinstance(schema, dict):
        return None
    names = schema.get("type")
    if isinstance(names, str):
        names = [names]
    if isinstance(names, list) and names and all(
            isinstance(name, str) and name in _TYPES for name in names):
        if not any(isinstance(value, _TYPES[name][0]) and
                   (name == "boolean" or not isinstance(value, bool)) for name in names):
            expected = " or ".join(_TYPES[name][2 if plural else 1] for name in names)
            return f"{subject}must be {expected}"
    allowed = schema.get("enum")
    if isinstance(allowed, list) and not any(_equal(value, option) for option in allowed):
        verb = "are" if plural else "is"
        return f"{subject}{verb} not one of the allowed values"
    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list) and all(isinstance(k, str) for k in required):
            for key in required:
                if key not in value:
                    return f"missing {json.dumps(key)}"
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            properties = {}
        for key, subschema in properties.items():
            if isinstance(key, str) and key in value:
                problem = _check(value[key], subschema, json.dumps(key) + " ")
                if problem:
                    return problem
        extra = schema.get("additionalProperties")
        for key in value:
            if key in properties:
                continue
            if extra is False:
                return "an unexpected key"
            if isinstance(extra, dict):
                problem = _check(value[key], extra, "an additional property ")
                if problem:
                    return problem
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for item in value:
            problem = _check(item, schema["items"], subject + "items ", plural=True)
            if problem:
                return problem
    return None


def format_problem(value, schema) -> "str | None":
    """Only schema names, JSON-escaped, may enter a diagnostic sent back to the tool."""
    if _too_deep(value) or _too_deep(schema):
        return "nested too deeply"
    problem = _check(value, schema)
    return problem[:200] if problem else None
