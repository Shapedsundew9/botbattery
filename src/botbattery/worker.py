"""What the harness asks of a worker: start a session, prompt it, stop it."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from botbattery.contract import Limits, MessageField
from botbattery.quota import Reading
from botbattery.store import Role

if TYPE_CHECKING:  # both import modules that import this one
    from botbattery.config import Config
    from botbattery.project import Project


class WorkerError(Exception):
    """A worker could not be started, or a closed session was used."""


class StopReason(StrEnum):
    """Why a turn of the worker ended."""

    FINISHED = "finished"
    CANCELLED = "cancelled"
    TIME_LIMIT = "time_limit"
    TURN_LIMIT = "turn_limit"
    TOKEN_LIMIT = "token_limit"
    PLAN_LIMIT = "plan_limit"
    DIED = "died"
    PROTOCOL_ERROR = "protocol_error"
    FAILED = "failed"  # the worker itself failed; `TurnResult.text` says how


@dataclass(frozen=True)
class WorkerSpec:
    """What a worker is started for. ``cwd`` is the clone's path as the worker sees it."""

    run_id: str
    clone: Path
    cwd: str
    model: str
    limits: Limits
    role: Role = Role.CODER
    idle_seconds: int = 3600  # how long a session may be idle between its turns
    # The contract's fields of the coder's message.
    message: Mapping[str, MessageField] = field(default_factory=dict)
    # The script that is the worker, as a path from the repository root; its model is "".
    script: str | None = None


@dataclass(frozen=True)
class Usage:
    """Token counts of one turn, never negative."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @property
    def total(self) -> int:
        """All tokens of the turn."""
        return self.input + self.output + self.cache_read + self.cache_write


@dataclass(frozen=True)
class QuotaWindow:
    """One window of the plan's quota, as the worker reports it. None means unknown."""

    pool: str
    meter: str
    used_percent: float | None
    resets_at: datetime | None


@dataclass(frozen=True)
class LiveCounts:
    """What one streamed message says of the tokens of one model message."""

    agent: str | None  # which agent of the session; None: the main one
    starts: bool  # a new model message begins
    message_id: str | None  # of the message that begins
    # In the order of `Usage`; None: not said.
    counts: tuple[int | None, int | None, int | None, int | None]


def _plain_tool_name(call: dict[str, Any]) -> str | None:
    name = call.get("name") if isinstance(call, dict) else None
    return name if isinstance(name, str) else None


@dataclass(frozen=True)
class Dialect:
    """How one agent departs from plain ACP.

    All that the functions get is untrusted; each returns None for odd input, in place of
    raising.
    """

    # From the model: more fields of `session/new`.
    session_fields: Callable[[str], dict[str, Any]] = lambda model: {}
    # Of the `toolCall` of a permission request; None: refuse.
    tool_name: Callable[[dict[str, Any]], str | None] = _plain_tool_name
    live_method: str | None = None  # the notification that carries live counts
    live_counts: Callable[[dict[str, Any]], LiveCounts | None] = lambda params: None


@dataclass(frozen=True)
class Handlers:
    """What the harness does for a worker, and where its messages go.

    All are called in the thread that calls `WorkerSession.prompt` or `Worker.start`.
    """

    permission: Callable[[str, dict], bool]
    submit: Callable[[Any], dict]
    record: Callable[[str, Any], None]
    cancelled: Callable[[], bool]
    # The live token counts of the running turn, when they change.
    usage: Callable[[Usage], None] = lambda usage: None
    # One whole snapshot of the quota windows.
    quota: Callable[[tuple[QuotaWindow, ...]], None] = lambda windows: None


@dataclass(frozen=True)
class TurnResult:
    """What one prompt gave. ``text`` is the agent's last text, cut.

    ``turns`` is the number of turns seen, as the turn limit counts them. ``cost`` is in
    USD, None when unknown. ``complete`` is False if token counts may be missing.
    """

    stop_reason: StopReason
    usage: Usage | None = field(default_factory=Usage)  # None: the worker uses no tokens
    text: str = ""
    turns: int = 0
    cost: float | None = None
    complete: bool = True


class WorkerSession(Protocol):
    """A started worker."""

    def prompt(
        self, text: str, *, seconds: float, turns: int, tokens: int | None = None
    ) -> TurnResult:
        """Run one turn within the limits."""
        ...

    def close(self) -> None:
        """Stop the worker for certain. It may be repeated."""
        ...


class Worker(Protocol):
    """Something that can start a worker."""

    def start(self, spec: WorkerSpec, handlers: Handlers) -> WorkerSession:
        """Start a worker. Raises WorkerError."""
        ...


def refuse_all(tool_name: str, tool_input: Any, **context: Any) -> bool:
    """Allow no tool call: what a kind of worker gets that says nothing of its own."""
    return False


@dataclass(frozen=True)
class Kind:
    """A kind of worker that a project can name."""

    build: Callable[["Config", "Project", Path], Worker]
    read_quota: Callable[[float, float], Reading] | None  # None: it has no quota
    decide: Callable[..., bool] = refuse_all  # if its tool calls are allowed
    log_parts: Sequence[str] = ()  # the folder of the clone that its logs are in
    read_run: Callable[..., tuple[list, list]] | None = None  # reads a run's transcript
    runs_scripts: bool = False  # its workers are scripts and have no model
