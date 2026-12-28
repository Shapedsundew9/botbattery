"""The message of a coder: the fields that the contract declares, and their check.

All of a message is untrusted JSON. The harness checks its form, not whether it is true.
"""

import json
import math
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from botbattery.contract import MessageField

MAX_MESSAGE = 50_000  # characters of a message as JSON
PATTERN_SECONDS = 5.0  # for all patterns of one message together
_MAX_INTEGER = 2**53
_MAX_NAMED = 20  # unknown fields named in one violation
_MAX_NAME_SHOWN = 200
_TYPES = {"text": "string", "integer": "integer", "number": "number", "boolean": "boolean"}
# Run by a child of its own, which can be killed: a match cannot be stopped otherwise.
_MATCHER = """
import json, re, resource, sys

limit = 512 * 1024 * 1024
hard = resource.getrlimit(resource.RLIMIT_AS)[1]
if hard != resource.RLIM_INFINITY:
    limit = min(limit, hard)
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
for number, (_, pattern, text) in enumerate(json.load(sys.stdin)):
    try:
        matched = re.fullmatch(pattern, text) is not None
    except Exception:  # also of memory: this one stays undecided
        continue
    print(number, int(matched), flush=True)
"""


def _field_schema(field: MessageField) -> dict[str, Any]:
    description = field.description
    if field.pattern is not None:
        which = "Each whole text" if field.type == "texts" else "The whole text"
        description += f" {which} must match this Python regular expression: {field.pattern}"
    text = {"type": "string", "minLength": 1, "maxLength": field.max_length}
    if field.type == "texts":
        schema = {"type": "array", "items": text, "maxItems": field.max_items}
    elif field.type == "text":
        schema = text
    else:
        schema = {"type": _TYPES[field.type]}
    return schema | {"description": description}


def message_schema(fields: Mapping[str, MessageField]) -> dict[str, Any]:
    """Return the JSON schema of the message."""
    return {
        "type": "object",
        "properties": {name: _field_schema(field) for name, field in fields.items()},
        "required": [name for name, field in fields.items() if field.required],
        "additionalProperties": False,
    }


def _expected(field: MessageField) -> str:
    text = f"not blank, of at most {field.max_length} characters"
    return {
        "text": f"a text, {text}",
        "integer": "an integer of at most 2**53 in size",
        "number": "a finite number; an integer may be at most 2**53 in size",
        "boolean": "true or false",
        "texts": f"a list of at most {field.max_items} texts, each {text}",
    }[field.type]


def _is_text(value: Any, field: MessageField) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= field.max_length


def _type_violation(name: str, value: Any, field: MessageField) -> str | None:
    """Say what is wrong with the type or size of a value, without repeating it."""
    where = f"message.{name}"
    if field.type == "texts":
        if isinstance(value, list) and len(value) <= field.max_items:
            for number, item in enumerate(value, 1):
                if not _is_text(item, field):
                    return f"{where}: item {number} is wrong; expected {_expected(field)}"
            return None
    elif field.type == "text":
        if _is_text(value, field):
            return None
    elif field.type == "boolean":
        if type(value) is bool:
            return None
    # `type`, as a bool is an int to `isinstance`.
    elif type(value) is int and abs(value) <= _MAX_INTEGER:
        return None
    elif field.type == "number" and type(value) is float and math.isfinite(value):
        return None
    return f"{where} must be {_expected(field)}"


def _too_long(message: dict[str, Any]) -> bool:
    try:
        return len(json.dumps(message, ensure_ascii=False)) > MAX_MESSAGE
    except (ValueError, RecursionError):  # a huge integer or a very deep list
        return True


def _unknown_violation(names: Sequence[str]) -> str:
    shown = ", ".join(repr(name[:_MAX_NAME_SHOWN]) for name in names[:_MAX_NAMED])
    more = len(names) - _MAX_NAMED
    if more > 0:
        shown += f" and {more} more"
    return f"message has unknown fields, leave them out: {shown}"


def _pattern_violations(
    message: dict[str, Any], fields: Mapping[str, MessageField], names: Sequence[str]
) -> list[str]:
    """Match the texts of the fields ``names``, which have the right type."""
    items, places = [], []
    for name in names:
        field, value = fields[name], message[name]
        if field.pattern is None:
            continue
        texts = value if field.type == "texts" else [value]
        for number, text in enumerate(texts, 1):
            items.append((name, field.pattern, text))
            places.append(f": item {number}" if field.type == "texts" else "")
    if not items:
        return []
    matched = match_patterns(items, PATTERN_SECONDS)
    violations: dict[tuple[str, bool], str] = {}  # one of each kind for a field
    for index, ((name, pattern, _), place) in enumerate(zip(items, places)):
        result = matched.get(index)
        if result:
            continue
        if result is None:
            text = (
                f"message.{name}{place} took too long to check against its pattern: "
                "write it shorter or simpler"
            )
        else:
            text = (
                f"message.{name}{place} must match as a whole this Python regular "
                f"expression: {pattern}"
            )
        violations.setdefault((name, result is None), text)
    return list(violations.values())


def message_violations(
    message: Any, fields: Mapping[str, MessageField], *, done: bool
) -> list[str]:
    """Check the message of a call; None stands for a call without it.

    Required fields are asked for only if ``done``. An empty list means that it is right.
    """
    given = {} if message is None else message
    if not isinstance(given, dict):
        return ["message must be an object with the fields that its schema describes"]
    violations = [
        f"message.{name} is missing: give {_expected(field)}"
        for name, field in fields.items()
        if done and field.required and name not in given
    ]
    if unknown := sorted(name for name in given if name not in fields):
        violations.append(_unknown_violation(unknown))
    typed = []
    for name, field in fields.items():
        if name not in given:
            continue
        if violation := _type_violation(name, given[name], field):
            violations.append(violation)
        else:
            typed.append(name)
    if _too_long(given):
        violations.append(f"message is over {MAX_MESSAGE} characters as JSON: shorten it")
    else:
        violations += _pattern_violations(given, fields, typed)
    return violations


def match_patterns(items: Sequence[tuple[str, str, str]], seconds: float) -> dict[int, bool]:
    """Say for items (field, pattern, text) whether the whole text matches the pattern.

    The result is by the index of the item. What is not in it could not be decided within
    ``seconds`` and the memory of the child.
    """
    if not items:
        return {}
    child = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _MATCHER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={}, cwd="/",
    )
    with child:
        try:
            output, _ = child.communicate(json.dumps(list(items)).encode(), timeout=seconds)
        except subprocess.TimeoutExpired:
            child.kill()
            output, _ = child.communicate()  # what it printed so far counts
        finally:
            child.kill()  # does nothing to a child that has ended
    matched = {}
    for line in output.split(b"\n")[:-1]:  # the last part is no full line
        found = re.fullmatch(rb"([0-9]{1,9}) ([01])", line)
        if found and int(found[1]) < len(items):
            matched[int(found[1])] = found[2] == b"1"
    return matched
