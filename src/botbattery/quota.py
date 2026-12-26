"""Read how much Claude plan quota is left, and decide whether to go on."""

import json
import os
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass

USAGE_COMMAND = (
    "claude",
    "-p",
    "/usage",
    "--output-format",
    "json",
    "--no-session-persistence",
    "--strict-mcp-config",
    "--setting-sources",
    "",
)
USAGE_TIMEOUT = 60.0

_PERCENT_USED = re.compile(r":\s*(\d+(?:\.\d+)?)% used\b")
_RESETS = re.compile(r"\bresets\s+(.+)$")

_WORKER_TOKEN = "BOTBATTERY_WORKER_TOKEN"

Runner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class Limit:
    """What is left of one quota window."""

    remaining: float
    resets: str | None


@dataclass(frozen=True)
class Reading:
    """One quota reading and the decision made from it."""

    status: str  # "ok", "pause" or "unknown"
    session_remaining: float | None = None
    week_remaining: float | None = None
    session_resets: str | None = None
    week_resets: str | None = None
    reason: str | None = None


def run_command(command: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run a command without stdin and capture its output.

    The worker token is not passed on: the command does not need it.
    """
    env = {name: value for name, value in os.environ.items() if name != _WORKER_TOKEN}
    return subprocess.run(
        list(command),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _clean(text: str) -> str:
    """Replace characters that cannot be printed, such as lone surrogates."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def parse_usage(text: str) -> tuple[Limit, Limit]:
    """Extract the five-hour and weekly limits from the ``/usage`` text.

    With several weekly lines, the one with least remaining is returned.

    Raises:
        ValueError: A limit is missing, or a limit line cannot be read.
    """
    sessions: list[Limit] = []
    weeks: list[Limit] = []
    for line in text.splitlines():
        if line.startswith("Current session"):
            found = sessions
        elif line.startswith("Current week"):
            found = weeks
        else:
            continue
        used = _PERCENT_USED.search(line)
        if used is None:
            raise ValueError(f"unreadable limit line: {line!r}")
        resets = _RESETS.search(line)
        remaining = round(100 - float(used[1]), 4)
        found.append(Limit(remaining, _clean(resets[1].strip()) if resets else None))
    if not sessions:
        raise ValueError("no 'Current session' line in the usage text")
    if not weeks:
        raise ValueError("no 'Current week' line in the usage text")
    return (
        min(sessions, key=lambda limit: limit.remaining),
        min(weeks, key=lambda limit: limit.remaining),
    )


def _fetch_usage_text(runner: Runner, timeout: float) -> str:
    """Return the ``/usage`` text, raising ValueError if it is unavailable."""
    try:
        done = runner(USAGE_COMMAND, timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"claude timed out after {timeout:g} s") from None
    except OSError as error:
        raise ValueError(f"cannot run claude: {error}") from None
    if done.returncode != 0:
        raise ValueError(f"claude exited with status {done.returncode}")
    try:
        reply = json.loads(done.stdout)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError("claude returned invalid JSON") from None
    if not isinstance(reply, dict) or reply.get("is_error") is not False:
        raise ValueError("claude reported an error")
    result = reply.get("result")
    if not isinstance(result, str):
        raise ValueError("claude returned no result text")
    return result


def take_reading(
    session_min: float,
    week_min: float,
    runner: Runner = run_command,
    timeout: float = USAGE_TIMEOUT,
) -> Reading:
    """Read the quota once and decide whether to continue.

    The result is "pause" when either remaining percentage is at or below its
    minimum, and "unknown" when the quota could not be read.
    """
    try:
        session, week = parse_usage(_fetch_usage_text(runner, timeout))
    except ValueError as error:
        return Reading("unknown", reason=str(error))
    tripped = []
    if session.remaining <= session_min:
        tripped.append(f"five-hour limit (<= {session_min:g}% left)")
    if week.remaining <= week_min:
        tripped.append(f"week limit (<= {week_min:g}% left)")
    return Reading(
        "pause" if tripped else "ok",
        session.remaining,
        week.remaining,
        session.resets,
        week.resets,
        " and ".join(tripped) or None,
    )


def format_reading(reading: Reading) -> str:
    """Describe a reading on one line."""
    if reading.status == "unknown":
        return f"unknown: {reading.reason}"
    parts = [reading.reason] if reading.reason else []
    for name, remaining, resets in (
        ("5h", reading.session_remaining, reading.session_resets),
        ("week", reading.week_remaining, reading.week_resets),
    ):
        suffix = f" (resets {resets})" if resets else ""
        parts.append(f"{name} {remaining:g}% left{suffix}")
    return f"{reading.status}: {'; '.join(parts)}"
