"""What the logs of agents have in common on their way into the rows of the ledger.

It writes nothing. Workers write part of what is in a log, so only figures and names that
match a narrow pattern are taken: never message content, the text of a command, or a path
that Git does not track. A line or value of another shape is skipped, never raised.
The logs of one vendor are read by its adapter.
"""

import os
import re
import stat
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from botbattery.adapters.prices import prices_of
from botbattery.store import LedgerRequest, ToolOutput

MAX_BYTES = 64 * 1024 * 1024
MAX_LINES = 1_000_000
MAX_COUNT = 10**12
MAX_FILES = 50
MAX_INPUT_TEXT = 100_000
OPEN_START = "0001-01-01T00:00:00.000000Z"
OPEN_END = "9999-12-31T23:59:59.999999Z"
_SEPARATORS = re.compile(r"""[\s'"`=:;,|&<>()\[\]{}]+""")
_INPUT_KEYS = ("file_path", "path", "notebook_path", "command")


class LogError(Exception):
    """A log cannot be imported."""


@dataclass(frozen=True)
class SessionReader:
    """How the sessions of the agent that leads the work are found and read."""

    folder: Callable[[str], Path]  # the working directory -> where its logs are
    logs: Callable[[Path, str], tuple[Path | None, list[Path]]]
    read: Callable[..., list]  # as `read_session`


@dataclass
class Tally:
    """What was skipped or has no price, over all logs of one command."""

    unreadable: int = 0
    left_out: int = 0
    unpriced: Counter = field(default_factory=Counter)


@dataclass
class Pending:
    """A request as read, not yet checked."""

    model: object
    time: datetime | None
    input: int = 0
    cache_read: int = 0
    write_5m: int = 0
    write_1h: int = 0
    output: int = 0
    usable: bool = True  # no count but the output was out of range
    reads: bool = True  # False for the request made of the sums of a turn
    replayed: bool = False  # an earlier log of the session had the message


@dataclass
class Result:
    """The result of a tool call."""

    call: str | None
    characters: int


def parse_time(text: object) -> datetime | None:
    """Parse an ISO-8601 timestamp (UTC if it names no zone), or return None."""
    if not isinstance(text, str):
        return None
    try:
        time = datetime.fromisoformat(text)
    except ValueError:
        return None
    return time if time.tzinfo else time.replace(tzinfo=UTC)


def format_time(time: datetime | None) -> str | None:
    """Return the time in the form of the ledger, or None if it has none."""
    if time is None:
        return None
    try:
        time = time.astimezone(UTC)
    except (OverflowError, ValueError):
        return None
    return time.replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"


def get(value: object, *keys: str) -> object:
    """Return ``value[key]...``, or None where there is no dict or no such key."""
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def list_of(value: object) -> list:
    return value if isinstance(value, list) else []


def count(value: object, key: str) -> int:
    number = get(value, key)
    return int(number) if isinstance(number, int) else 0


def in_range(*counts: int) -> bool:
    return all(0 <= count <= MAX_COUNT for count in counts)


def length(content: object) -> int:
    """Return the length of all text of the content of a result."""
    if isinstance(content, str):
        return len(content)
    return sum(
        len(block["text"])
        for block in list_of(content)
        if get(block, "type") == "text" and isinstance(get(block, "text"), str)
    )


def read_bounded(path: Path) -> bytes:
    """Return the content of a regular file within the bounds."""
    error = LogError(f"{path}: too large to import")
    if path.is_symlink():
        raise error
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_BYTES:
            raise error
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            content = file.read(MAX_BYTES + 1)  # it may grow while it is read
    finally:
        os.close(descriptor)
    lines = content.count(b"\n") + (not content.endswith(b"\n") and bool(content))
    if len(content) > MAX_BYTES or lines > MAX_LINES:
        raise error
    return content


def paths(arguments: object, root: str, tracked: set[str]) -> list[str]:
    """Return the tracked files that the input of a tool call names."""
    found: dict[str, None] = {}
    for key in _INPUT_KEYS:
        text = get(arguments, key)
        if not isinstance(text, str):
            continue
        text = text[:MAX_INPUT_TEXT].replace(f"{root}/", "").replace("/work/", "")
        for word in _SEPARATORS.split(text):
            word = word.removeprefix("./")
            if word in tracked:
                found[word] = None
    return list(found)


def figures_of(request: LedgerRequest) -> tuple:
    """Return what tells a stored request apart, as the ledger keeps no message IDs."""
    return (
        request.time, request.model, request.input, request.cache_read,
        request.write_5m, request.write_1h, request.output,
    )


def _cost(model: str, counts: tuple[int, int, int, int, int]) -> float | None:
    """Return the cost in dollars of the counts of a request, or None without a price."""
    input_, cache_read, write_5m, write_1h, output = counts
    prices = prices_of(model, input_ + cache_read + write_5m + write_1h)
    if prices is None:
        return None
    # The order of the additions settles the last digit of a cost.
    terms = (
        (input_, prices.input),
        (write_5m, prices.write_5m),
        (write_1h, prices.write_1h),
        (cache_read, prices.cache_read),
        (output, prices.output),
    )
    return sum(number * price for number, price in terms) / 1_000_000


def finish(
    items: Iterable[Pending | Result],
    calls: dict,
    root: str,
    tracked: set[str],
    tally: Tally,
    counted: frozenset[tuple] = frozenset(),
) -> tuple[list[LedgerRequest], list[ToolOutput]]:
    """Check and number the requests, and give each result the request that first read it.

    A replayed request, or one with the figures of a request in ``counted``, belongs to
    another source: it is left out, and so are the results that it first read.
    """
    requests: list[LedgerRequest] = []
    outputs: list[ToolOutput] = []
    unread: list[Result] = []
    results = 0
    for item in items:
        if isinstance(item, Result):
            unread.append(item)
            continue
        if item.replayed:
            unread.clear()
            continue
        time = format_time(item.time)
        if time is None or not item.usable or not in_range(item.output):
            tally.left_out += 1
            continue
        model = item.model
        if not (isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9._:/@-]{1,100}", model)):
            model = "unknown"
        counts = (item.input, item.cache_read, item.write_5m, item.write_1h, item.output)
        if (time, model, *counts) in counted:
            unread.clear()
            continue
        cost = _cost(model, counts)
        if cost is None:
            tally.unpriced[model] += 1
        requests.append(LedgerRequest(len(requests) + 1, time, model, *counts, cost))
        if not item.reads:
            continue
        for result in unread:
            results += 1
            name, arguments = calls.get(result.call, (None, None))
            if not (isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name)):
                name = "other"
            named = paths(arguments, root, tracked)
            if not 1 <= len(named) <= MAX_FILES:
                named = [None]
            files = 0 if named == [None] else len(named)
            each, rest = divmod(result.characters, len(named))
            outputs += [
                ToolOutput(
                    results, part, len(requests), name,
                    each + (rest if part == 1 else 0), path, files,
                )
                for part, path in enumerate(named, 1)
            ]
        unread.clear()
    return requests, outputs
