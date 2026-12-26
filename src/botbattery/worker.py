"""What the harness asks of a worker: start a session, prompt it, stop it."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from botbattery.contract import Limits
from botbattery.store import Role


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
    usage: Usage = field(default_factory=Usage)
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
