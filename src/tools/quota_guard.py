"""Report how much Claude plan quota is left and say whether to continue.

Usage: ``python -m tools.quota_guard <check|wait>``.

``check`` takes one reading and exits 0 (ok), 10 (pause) or 11 (unknown).
``wait`` reads until the quota is ok (exit 0), sleeping between readings. It
gives up after too many unknown readings in a row (11) or after ``--max-wait``
seconds (12). A reading that cannot be taken or understood is never ok.
"""

import argparse
import json
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from botbattery.adapters.claude_quota import (
    USAGE_COMMAND,
    USAGE_TIMEOUT,
    Limit,
    Runner,
    parse_usage,
    run_command,
    take_reading,
)
from botbattery.quota import Reading, format_reading

DEFAULT_LOG = Path(".botbattery/quota.jsonl")

EXIT_OK = 0
EXIT_PAUSE = 10
EXIT_UNKNOWN = 11
EXIT_MAX_WAIT = 12
EXIT_CODES = {"ok": EXIT_OK, "pause": EXIT_PAUSE, "unknown": EXIT_UNKNOWN}

Clock = Callable[[], datetime]
Monotonic = Callable[[], float]
Sleep = Callable[[float], None]


def utc_now() -> datetime:
    """Return the current time in UTC."""
    return datetime.now(UTC)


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
