"""All that is particular to Claude: its permissions, its way of ACP and its container."""

import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any

from botbattery.acp_worker import Timings
from botbattery.config import Config, ConfigError
from botbattery.containers import ConfigFolder, ContainerWorker, _ContainerSession
from botbattery.permissions import SUBMIT_NAME, SUBMIT_SERVER
from botbattery.project import Project
from botbattery.worker import Dialect, Handlers, LiveCounts, Worker, WorkerError, WorkerSpec

SUBMIT_TOOL = f"mcp__{SUBMIT_SERVER}__{SUBMIT_NAME}"
TOKEN_RISK = "the worker can read its own token"
_TOKEN_SOURCE = "BOTBATTERY_WORKER_TOKEN"  # in the harness's environment
_TOKEN_NAME = "CLAUDE_CODE_OAUTH_TOKEN"  # in the worker's
_CONFIG_FOLDER = "botbattery-claude"  # below the clone's `.git`
LOG_PARTS = (".git", _CONFIG_FOLDER, "projects")
# The names of the four live counts, in the order of `Usage`.
_LIVE_COUNTS = (
    "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
)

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


# Claude's way of ACP.


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _session_fields(model: str) -> dict[str, Any]:
    return {"claudeCode": {
        "options": worker_options() | {"model": model},
        "emitRawSDKMessages": [{"type": "stream_event"}],  # for live token counts
    }}


def _tool_name(call: dict[str, Any]) -> str | None:
    """Return the tool of a permission request, or None if it is not clear which."""
    call = _dict(call)
    meta = _dict(_dict(call.get("_meta")).get("claudeCode"))
    # The main agent names the tool in `name`, subagents in `_meta`.
    names = [name for name in (call.get("name"), meta.get("toolName")) if name is not None]
    if not names or not all(isinstance(name, str) and name == names[0] for name in names):
        return None
    return names[0]


def _live_counts(params: dict[str, Any]) -> LiveCounts | None:
    """Read the token counts of a streamed model message; the rest repeats `session/update`."""
    outer = _dict(_dict(params).get("message"))
    event = _dict(outer.get("event"))
    kind = event.get("type")
    if outer.get("type") != "stream_event" or kind not in ("message_start", "message_delta"):
        return None
    parent = outer.get("parent_tool_use_id")
    message_id = None
    if kind == "message_start":
        start = _dict(event.get("message"))
        message_id, usage = start.get("id"), _dict(start.get("usage"))
    else:
        usage = _dict(event.get("usage"))
    values = (usage.get(name) for name in _LIVE_COUNTS)
    return LiveCounts(
        agent=parent if isinstance(parent, str) else None,
        starts=kind == "message_start",
        message_id=message_id if isinstance(message_id, str) else None,
        counts=tuple(value if type(value) is int else None for value in values),
    )


DIALECT = Dialect(
    session_fields=_session_fields,
    tool_name=_tool_name,
    live_method="_claude/sdkMessage",
    live_counts=_live_counts,
)


class ClaudeContainerWorker(ContainerWorker):
    """Run Claude Code in a container, with the worker token."""

    def __init__(
        self,
        image: str,
        *,
        accept_token_risk: str | None = None,
        volume: str = "botbattery",
        docker: str = "docker",
        mountinfo: Path = Path("/proc/self/mountinfo"),
        log_folder: Path | None = None,
        timings: Timings = Timings(),
    ) -> None:
        """``accept_token_risk`` must be `TOKEN_RISK`, from the project's settings."""
        super().__init__(
            image, ["claude-agent-acp"], dialect=DIALECT,
            config=ConfigFolder(
                _CONFIG_FOLDER, "CLAUDE_CONFIG_DIR",
                {"settings.json": json.dumps(worker_settings_file())},
            ),
            volume=volume, docker=docker, mountinfo=mountinfo, log_folder=log_folder,
            timings=timings,
        )
        self.accept_token_risk = accept_token_risk

    def secrets(self) -> list[str]:
        """Return the token, to give to the `Recorder` as a secret. Raises WorkerError."""
        if self.accept_token_risk != TOKEN_RISK:
            raise WorkerError(
                "a Claude worker needs the accepted risk in .harness/project.toml, "
                f"exactly this text: {TOKEN_RISK!r}"
            )
        value = os.environ.get(_TOKEN_SOURCE, "").strip()
        if not value or not all("!" <= char <= "~" for char in value):
            raise WorkerError(
                f"set {_TOKEN_SOURCE} to the worker's token: printable ASCII without spaces"
            )
        return [value]

    def start(self, spec: WorkerSpec, handlers: Handlers) -> _ContainerSession:
        """Start Claude Code. Raises WorkerError, first of all without the accepted risk."""
        [token] = self.secrets()
        return self._start(spec, handlers, {_TOKEN_NAME: token})


def claude_worker(config: Config, project: Project, data: Path) -> Worker:
    """Return the worker of the kind `claude`, if the project accepts its risk."""
    if project.accept_token_risk != TOKEN_RISK:
        raise ConfigError(
            "no Claude worker without the accepted risk (question Q-5 in "
            "docs/vision/phase1-decisions.md): the worker can read its own token and, with "
            f'an open network, send it away. To accept, set accept_token_risk = "{TOKEN_RISK}" '
            "in .harness/project.toml and commit it"
        )
    return ClaudeContainerWorker(
        config.image, accept_token_risk=project.accept_token_risk,
        log_folder=data / "runs",
    )
