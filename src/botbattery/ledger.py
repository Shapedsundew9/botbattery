"""Read Claude Code logs and transcripts of runs into the rows of the ledger.

It writes nothing. Workers write part of what is in a log, so only figures and names that
match a narrow pattern are taken: never message content, the text of a command, or a path
that Git does not track. A line or value of another shape is skipped, never raised.
"""

import io
import json
import os
import re
import stat
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from botbattery.recorder import read_transcript
from botbattery.store import LedgerRequest, Source, ToolOutput
from tools.usage_report import Request, parse_time, request_cost

MAX_BYTES = 64 * 1024 * 1024
MAX_LINES = 1_000_000
MAX_COUNT = 10**12
MAX_FILES = 50
MAX_INPUT_TEXT = 100_000
OPEN_START = "0001-01-01T00:00:00.000000Z"
OPEN_END = "9999-12-31T23:59:59.999999Z"
_ROLES = {"implementer": "coder", "reviewer": "reviewer"}
_SEPARATORS = re.compile(r"""[\s'"`=:;,|&<>()\[\]{}]+""")
_INPUT_KEYS = ("file_path", "path", "notebook_path", "command")


class LogError(Exception):
    """A log cannot be imported."""


@dataclass
class Tally:
    """What was skipped or has no price, over all logs of one command."""

    unreadable: int = 0
    left_out: int = 0
    unpriced: Counter = field(default_factory=Counter)


@dataclass
class _Pending:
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
class _Result:
    """The result of a tool call."""

    call: str | None
    characters: int


def format_time(time: datetime | None) -> str | None:
    """Return the time in the form of the ledger, or None if it has none."""
    if time is None:
        return None
    try:
        time = time.astimezone(UTC)
    except (OverflowError, ValueError):
        return None
    return time.replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"


def _get(value: object, *keys: str) -> object:
    """Return ``value[key]...``, or None where there is no dict or no such key."""
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _list(value: object) -> list:
    return value if isinstance(value, list) else []


def _count(value: object, key: str) -> int:
    number = _get(value, key)
    return int(number) if isinstance(number, int) else 0


def _in_range(*counts: int) -> bool:
    return all(0 <= count <= MAX_COUNT for count in counts)


def _length(content: object) -> int:
    """Return the length of all text of the content of a result."""
    if isinstance(content, str):
        return len(content)
    return sum(
        len(block["text"])
        for block in _list(content)
        if _get(block, "type") == "text" and isinstance(_get(block, "text"), str)
    )


def _pending(model: object, time: object, usage: object) -> _Pending:
    split = _get(usage, "cache_creation")
    total = _count(usage, "cache_creation_input_tokens")
    split_5m = _count(split, "ephemeral_5m_input_tokens")
    write_1h = _count(split, "ephemeral_1h_input_tokens")
    input_, cache_read = _count(usage, "input_tokens"), _count(usage, "cache_read_input_tokens")
    return _Pending(
        model=model,
        time=parse_time(time),
        input=input_,
        cache_read=cache_read,
        # Writes that the split does not account for count as 5-minute writes.
        write_5m=max(split_5m, total - write_1h),
        write_1h=write_1h,
        output=_count(usage, "output_tokens"),
        usable=_in_range(input_, cache_read, total, split_5m, write_1h),
    )


def _read_bounded(path: Path) -> bytes:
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


def _paths(arguments: object, root: str, tracked: set[str]) -> list[str]:
    """Return the tracked files that the input of a tool call names."""
    found: dict[str, None] = {}
    for key in _INPUT_KEYS:
        text = _get(arguments, key)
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


def _finish(
    items: Iterable[_Pending | _Result],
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
    unread: list[_Result] = []
    results = 0
    for item in items:
        if isinstance(item, _Result):
            unread.append(item)
            continue
        if item.replayed:
            unread.clear()
            continue
        time = format_time(item.time)
        if time is None or not item.usable or not _in_range(item.output):
            tally.left_out += 1
            continue
        model = item.model
        if not (isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9._:/@-]{1,100}", model)):
            model = "unknown"
        counts = (item.input, item.cache_read, item.write_5m, item.write_1h, item.output)
        if (time, model, *counts) in counted:
            unread.clear()
            continue
        cost = request_cost(Request(model, None, None, *counts))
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
            paths = _paths(arguments, root, tracked)
            if not 1 <= len(paths) <= MAX_FILES:
                paths = [None]
            files = 0 if paths == [None] else len(paths)
            each, rest = divmod(result.characters, len(paths))
            outputs += [
                ToolOutput(
                    results, part, len(requests), name,
                    each + (rest if part == 1 else 0), path, files,
                )
                for part, path in enumerate(paths, 1)
            ]
        unread.clear()
    return requests, outputs


def session_logs(folder: Path, session: str) -> tuple[Path | None, list[Path]]:
    """Return the main log of a session, if there, and the logs of its subagents."""
    main_log = folder / f"{session}.jsonl"
    return (
        main_log if os.path.lexists(main_log) else None,
        sorted((folder / session / "subagents").glob("agent-*.jsonl")),
    )


def _role(log: Path) -> str:
    try:
        meta = json.loads(_read_bounded(log.with_suffix(".meta.json")))
    except (OSError, LogError, ValueError, RecursionError):
        return "other"
    agent_type = _get(meta, "agentType")
    return _ROLES.get(agent_type, "other") if isinstance(agent_type, str) else "other"


def _read_session_log(
    path: Path, calls: dict, tally: Tally
) -> list[tuple[object, _Pending | _Result]]:
    """Return the requests and results of a log in order, each request with its message ID.

    A request stands where its ID first appears and holds its last line.
    """
    order: list[tuple[object, _Result | None]] = []
    requests: dict[object, _Pending] = {}
    for number, line in enumerate(io.BytesIO(_read_bounded(path))):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            tally.unreadable += 1
            continue
        if not isinstance(record, dict):
            tally.unreadable += 1
            continue
        kind = record.get("type")
        message = record.get("message")
        if kind == "assistant":
            if not isinstance(message, dict):
                tally.unreadable += 1
                continue
            if message.get("model") == "<synthetic>":
                continue
            key = message.get("id")
            if not isinstance(key, str):
                key = (str(path), number)
            if key not in requests:
                order.append((key, None))
            requests[key] = _pending(
                message.get("model"), record.get("timestamp"), message.get("usage")
            )
            for block in _list(message.get("content")):
                if _get(block, "type") == "tool_use" and isinstance(_get(block, "id"), str):
                    calls[block["id"]] = (block.get("name"), block.get("input"))
        elif kind == "user":
            for block in _list(_get(message, "content")):
                if _get(block, "type") == "tool_result":
                    call = block.get("tool_use_id")
                    result = _Result(
                        call if isinstance(call, str) else None, _length(block.get("content"))
                    )
                    order.append((None, result))
    return [(key, result or requests[key]) for key, result in order]


def read_session(
    session: str,
    main_log: Path | None,
    subagent_logs: list[Path],
    root: str,
    tracked: set[str],
    tally: Tally,
    main_requests: Iterable[LedgerRequest] = (),
) -> list[tuple[Source, list[LedgerRequest], list[ToolOutput]]]:
    """Read the logs of a session, the main log first if it is there.

    A message ID that an earlier log had is left out. If the main log is gone, its IDs
    are unknown: ``main_requests``, as stored from it, are recognised by their figures.
    """
    logs = [(main_log, Source(session, "session", "lead", None))] if main_log else []
    logs += [
        (log, Source(f"{session}/{log.stem}", "subagent", _role(log), session))
        for log in subagent_logs
    ]
    read = []
    seen: set[object] = set()
    counted = frozenset() if main_log else frozenset(map(figures_of, main_requests))
    for log, source in logs:
        calls: dict = {}
        entries = _read_session_log(log, calls, tally)
        for key, item in entries:
            if key is not None and key in seen:
                item.replayed = True
        items = [item for _, item in entries]
        seen.update(key for key, _ in entries if key is not None)
        read.append((source, *_finish(items, calls, root, tracked, tally, counted)))
    return read


def _turn_rest(turn: list[_Pending], usage: list, time: object) -> list[_Pending]:
    """Return the requests that the sums of a turn hold beyond the ones that started in it."""
    sums: dict[str, list[int]] = {}
    for entry in usage:
        model, tokens = _get(entry, "model"), _get(entry, "token_count")
        if isinstance(model, str) and isinstance(tokens, dict):
            total = sums.setdefault(model, [0, 0, 0, 0])
            keys = ("inputTokens", "cachedInputTokens", "cachedWriteTokens", "outputTokens")
            for index, key in enumerate(keys):
                count = _count(tokens, key)
                # A bad count stays bad in the sum.
                total[index] = total[index] + count if _in_range(count, total[index]) else -1
    if any(not isinstance(r.model, str) or r.model not in sums for r in turn):
        return []  # the same tokens would count twice under two names
    rest = []
    for model, total in sums.items():
        had = [0, 0, 0, 0]
        for request in turn:
            if request.model == model:
                counts = (
                    request.input, request.cache_read,
                    request.write_5m + request.write_1h, request.output,
                )
                had = [a + min(max(b, 0), MAX_COUNT) for a, b in zip(had, counts)]
        if _in_range(*total):
            left = [max(a - b, 0) for a, b in zip(total, had)]
            if not any(left):
                continue
            usable = True
        else:
            left, usable = [0, 0, 0, 0], False
        rest.append(_Pending(
            model, parse_time(time), left[0], left[1], left[2], 0, left[3],
            usable=usable, reads=False,
        ))
    return rest


def read_run(
    path: Path, root: str, tracked: set[str], tally: Tally
) -> tuple[list[LedgerRequest], list[ToolOutput]]:
    """Read the transcript of a run."""
    _read_bounded(path)  # raises if it must not be read
    items: list[_Pending | _Result] = []
    started: dict[str, _Pending] = {}
    turn: list[_Pending] = []  # the requests since the end of the turn before
    calls: dict[str, tuple] = {}
    answered: set[str] = set()
    transcript = read_transcript(path)
    for event in transcript:
        data = event.get("data")
        if event.get("kind") != "acp.received" or not isinstance(data, dict):
            continue
        method = data.get("method")
        if method == "_claude/sdkMessage":
            message = _get(data, "params", "message")
            if _get(message, "type") != "stream_event":
                continue
            stream = _get(message, "event")
            if _get(stream, "type") == "message_start":
                start = _get(stream, "message")
                key = _get(start, "id")
                if not isinstance(key, str):
                    continue
                request = _pending(
                    _get(start, "model"), event.get("time"), _get(start, "usage")
                )
                if key in started:  # the same message again: not a second request
                    continue
                started[key] = request
                items.append(request)
                turn.append(request)
            elif _get(stream, "type") == "message_delta":
                key = _get(message, "api_message_id")
                usage = _get(stream, "usage")
                if isinstance(key, str) and key in started and "output_tokens" in (
                    usage if isinstance(usage, dict) else {}
                ):
                    started[key].output = _count(usage, "output_tokens")
        elif method == "session/update":
            update = _get(data, "params", "update")
            if _get(update, "sessionUpdate") not in ("tool_call", "tool_call_update"):
                continue
            call = update.get("toolCallId")
            if not isinstance(call, str):
                continue
            name, arguments = calls.get(call, (None, {}))
            name = _get(update, "_meta", "claudeCode", "toolName") or name
            if isinstance(update.get("rawInput"), dict):
                arguments = arguments | update["rawInput"]
            calls[call] = (name, arguments)
            output = update.get("rawOutput")
            if isinstance(output, (str, list)) and call not in answered:
                answered.add(call)
                items.append(_Result(call, _length(output)))
        elif "id" in data and isinstance(_get(data, "result"), dict):
            result = data["result"]
            if "stopReason" not in result:
                continue
            usage = _list(_get(result, "_meta", "quota", "model_usage"))
            items += _turn_rest(turn, usage, event.get("time"))
            turn = []
    tally.unreadable += transcript.unreadable
    return _finish(items, calls, root, tracked, tally)
