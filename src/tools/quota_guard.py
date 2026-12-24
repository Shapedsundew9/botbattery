"""Report how much Claude plan quota is left and say whether to continue.

Usage: ``python -m tools.quota_guard <check|wait>``.

``check`` takes one reading and exits 0 (ok), 10 (pause) or 11 (unknown).
``wait`` reads until the quota is ok (exit 0), sleeping between readings. It
gives up after too many unknown readings in a row (11) or after ``--max-wait``
seconds (12). A reading that cannot be taken or understood is never ok.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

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
DEFAULT_LOG = Path(".botbattery/quota.jsonl")

EXIT_OK = 0
EXIT_PAUSE = 10
EXIT_UNKNOWN = 11
EXIT_MAX_WAIT = 12
EXIT_CODES = {"ok": EXIT_OK, "pause": EXIT_PAUSE, "unknown": EXIT_UNKNOWN}

_PERCENT_USED = re.compile(r":\s*(\d+(?:\.\d+)?)% used\b")
_RESETS = re.compile(r"\bresets\s+(.+)$")

Runner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]
Clock = Callable[[], datetime]
Monotonic = Callable[[], float]
Sleep = Callable[[float], None]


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
    """Run a command without stdin and capture its output."""
    return subprocess.run(
        list(command),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def utc_now() -> datetime:
    """Return the current time in UTC."""
    return datetime.now(UTC)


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


def append_log(path: Path, record: dict[str, object]) -> None:
    """Append a record to the log, only warning if that is not possible."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")
    except OSError as error:
        print(f"quota_guard: cannot write log {path}: {error}", file=sys.stderr)


def _percent(text: str) -> float:
    value = float(text)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("must be between 0 and 100")
    return value


def _seconds(text: str) -> float:
    value = float(text)
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError("must be a positive number")
    return value


def _count(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--session-min", type=_percent, default=20.0, help="pause at or below this %% of the five-hour window")
    common.add_argument("--week-min", type=_percent, default=10.0, help="pause at or below this %% of the week")
    common.add_argument("--log", type=Path, default=DEFAULT_LOG, help="JSON lines log file")
    common.add_argument("--json", action="store_true", help="print one JSON object per reading")
    common.add_argument("--label", default="", help="note stored with each reading")

    parser = argparse.ArgumentParser(prog="quota_guard", description="Guard Claude plan quota.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", parents=[common], help="take one reading")
    wait = commands.add_parser("wait", parents=[common], help="sleep until the quota is ok")
    wait.add_argument("--interval", type=_seconds, default=600.0, help="seconds between readings")
    wait.add_argument("--max-unknown", type=_count, default=6, help="unknown readings in a row before giving up")
    wait.add_argument("--max-wait", type=_seconds, help="give up after this many seconds")
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner = run_command,
    clock: Clock = utc_now,
    sleep: Sleep = time.sleep,
    monotonic: Monotonic = time.monotonic,
) -> int:
    """Run the command line interface and return the exit status."""
    args = _parse_args(argv)
    started = monotonic()
    unknown_in_a_row = 0
    while True:
        reading = take_reading(args.session_min, args.week_min, runner)
        record = {
            "timestamp": clock().astimezone(UTC).isoformat(),
            "command": args.command,
            "label": args.label,
            **asdict(reading),
        }
        append_log(args.log, record)
        print(json.dumps(record) if args.json else format_reading(reading), flush=True)

        if args.command == "check" or reading.status == "ok":
            return EXIT_CODES[reading.status]
        unknown_in_a_row = unknown_in_a_row + 1 if reading.status == "unknown" else 0
        if unknown_in_a_row >= args.max_unknown:
            return EXIT_UNKNOWN
        pause = args.interval
        if args.max_wait is not None:
            left = args.max_wait - (monotonic() - started)
            if left <= 0:
                return EXIT_MAX_WAIT
            pause = min(pause, left)
        sleep(pause)


if __name__ == "__main__":
    sys.exit(main())
