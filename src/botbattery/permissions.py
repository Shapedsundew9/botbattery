"""What the worker's tool calls may do, and the adapter settings that make Claude Code ask."""

import re
from pathlib import PurePosixPath
from typing import Any

SUBMIT_SERVER = "botbattery"  # name of the harness's MCP server
SUBMIT_NAME = "submit"
SUBMIT_TOOL = f"mcp__{SUBMIT_SERVER}__{SUBMIT_NAME}"

_PROTECTED = frozenset({".claude", ".git", ".mcp.json"})
_BRACES = re.compile(r"\{(\w+(?:,\w+)*)\}")  # a plain list of words
_CONFIG_WORDS = frozenset({"claude", "git", "mcp"})
_FILE_TOOLS = {
    "Read": ("file_path",),
    "Write": ("file_path", "content"),
    "Edit": ("file_path", "old_string", "new_string"),
}


def _inside(text: Any, root: PurePosixPath, *, root_itself: bool = False) -> bool:
    """Say if the text names a place below ``root`` that is not configuration."""
    if not isinstance(text, str) or not text or text != text.strip() or not text.isprintable():
        return False
    path = PurePosixPath(text)
    if text.startswith("~") or ".." in path.parts:
        return False
    if path.is_absolute():
        if not path.is_relative_to(root):
            return False
        path = path.relative_to(root)
    if not path.parts and not root_itself:
        return False
    return not _PROTECTED & {part.casefold() for part in path.parts}


def _pattern_inside(pattern: Any, root: PurePosixPath) -> bool:
    """The same for a file name pattern, which may also not escape or name by expansion."""
    if not _inside(pattern, root) or ".." in pattern or "\\" in pattern:
        return False
    if any(part.startswith(".") and set(part) & set("*?[]{}") for part in pattern.split("/")):
        return False
    for words in _BRACES.findall(pattern):
        if _CONFIG_WORDS & set(words.casefold().split(",")):
            return False
    return not set(_BRACES.sub("", pattern)) & set("{}")


def decide(
    tool_name: str, tool_input: Any, *, workspace_root: str, in_container: bool
) -> bool:
    """Say if a tool call is allowed. Everything not listed here is denied.

    The harness cannot resolve the links of a worker in a container, so this works on the
    text of a path alone and a link can lead it astray. The container and the judge are
    the boundary, not this function.
    """
    try:
        if not isinstance(tool_input, dict):
            return False
        if tool_name == SUBMIT_TOOL:
            return True
        if tool_name == "Bash":
            return in_container is True and isinstance(tool_input.get("command"), str)
        root = PurePosixPath(workspace_root)
        if tool_name in _FILE_TOOLS:
            if not all(isinstance(tool_input.get(key), str) for key in _FILE_TOOLS[tool_name]):
                return False
            return _inside(tool_input["file_path"], root)
        if tool_name not in ("Glob", "Grep") or not isinstance(tool_input.get("pattern"), str):
            return False
        if "path" in tool_input and not _inside(tool_input["path"], root, root_itself=True):
            return False
        if tool_name == "Glob":
            return _pattern_inside(tool_input["pattern"], root)
        # The pattern of Grep is a regular expression; its `glob` names files. Claude Code
        # may split it at spaces and at commas outside braces, so there may be only one.
        glob = tool_input.get("glob", "*")
        if not _pattern_inside(glob, root) or set(_BRACES.sub("", glob)) & set(", "):
            return False
        return True
    except Exception:  # whatever an odd input raises, the answer is no
        return False


def worker_settings_file() -> dict[str, Any]:
    """Return the content of the settings file of one run.

    The adapter reads it itself, so only here do the keys remove modes from its offer.
    """
    return {
        "permissions": {
            "disableAutoMode": "disable",
            "disableBypassPermissionsMode": "disable",
        }
    }


def worker_options() -> dict[str, Any]:
    """Return the adapter options of a worker session, as step 7 of spike 2 proved them."""
    return {
        "settingSources": [],
        "settings": {
            "permissions": {
                "ask": [
                    "Bash", "Write", "Edit", "NotebookEdit", "Monitor", "WebFetch",
                    "WebSearch", SUBMIT_TOOL,
                ],
                "deny": ["EnterPlanMode", "EnterWorktree", "ExitWorktree"],
                **worker_settings_file()["permissions"],
            }
        },
        "tools": ["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
    }
