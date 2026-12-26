"""Read the logs that Claude Code keeps of a session, and the transcripts of runs of Claude.

It writes nothing. What is taken from a log is bounded as ``botbattery.ledger`` says.
"""

import io
import json
import os
import re
from collections.abc import Iterable
from pathlib import Path

from botbattery.ledger import (
    MAX_COUNT,
    LogError,
    Pending,
    Result,
    Tally,
    count,
    figures_of,
    finish,
    get,
    in_range,
    length,
    list_of,
    parse_time,
    read_bounded,
)
from botbattery.recorder import read_transcript
from botbattery.store import LedgerRequest, Source, ToolOutput

_ROLES = {"implementer": "coder", "reviewer": "reviewer"}


def project_log_dir(project_dir: str) -> Path:
    """Return where Claude Code keeps the logs for a working directory."""
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(config) if config else Path.home() / ".claude"
    name = re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(project_dir))
    return base / "projects" / name


def _pending(model: object, time: object, usage: object) -> Pending:
    split = get(usage, "cache_creation")
    total = count(usage, "cache_creation_input_tokens")
    split_5m = count(split, "ephemeral_5m_input_tokens")
    write_1h = count(split, "ephemeral_1h_input_tokens")
    input_, cache_read = count(usage, "input_tokens"), count(usage, "cache_read_input_tokens")
    return Pending(
        model=model,
        time=parse_time(time),
        input=input_,
        cache_read=cache_read,
        # Writes that the split does not account for count as 5-minute writes.
        write_5m=max(split_5m, total - write_1h),
        write_1h=write_1h,
        output=count(usage, "output_tokens"),
        usable=in_range(input_, cache_read, total, split_5m, write_1h),
    )


def session_logs(folder: Path, session: str) -> tuple[Path | None, list[Path]]:
    """Return the main log of a session, if there, and the logs of its subagents."""
    main_log = folder / f"{session}.jsonl"
    return (
        main_log if os.path.lexists(main_log) else None,
        sorted((folder / session / "subagents").glob("agent-*.jsonl")),
    )


def _role(log: Path) -> str:
    try:
        meta = json.loads(read_bounded(log.with_suffix(".meta.json")))
    except (OSError, LogError, ValueError, RecursionError):
        return "other"
    agent_type = get(meta, "agentType")
    return _ROLES.get(agent_type, "other") if isinstance(agent_type, str) else "other"


def _read_session_log(
    path: Path, calls: dict, tally: Tally
) -> list[tuple[object, Pending | Result]]:
    """Return the requests and results of a log in order, each request with its message ID.

    A request stands where its ID first appears and holds its last line.
    """
    order: list[tuple[object, Result | None]] = []
    requests: dict[object, Pending] = {}
    for number, line in enumerate(io.BytesIO(read_bounded(path))):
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
            for block in list_of(message.get("content")):
                if get(block, "type") == "tool_use" and isinstance(get(block, "id"), str):
                    calls[block["id"]] = (block.get("name"), block.get("input"))
        elif kind == "user":
            for block in list_of(get(message, "content")):
                if get(block, "type") == "tool_result":
                    call = block.get("tool_use_id")
                    result = Result(
                        call if isinstance(call, str) else None, length(block.get("content"))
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
        read.append((source, *finish(items, calls, root, tracked, tally, counted)))
    return read


def _turn_rest(turn: list[Pending], usage: list, time: object) -> list[Pending]:
    """Return the requests that the sums of a turn hold beyond the ones that started in it."""
    sums: dict[str, list[int]] = {}
    for entry in usage:
        model, tokens = get(entry, "model"), get(entry, "token_count")
        if isinstance(model, str) and isinstance(tokens, dict):
            total = sums.setdefault(model, [0, 0, 0, 0])
            keys = ("inputTokens", "cachedInputTokens", "cachedWriteTokens", "outputTokens")
            for index, key in enumerate(keys):
                number = count(tokens, key)
                # A bad count stays bad in the sum.
                total[index] = total[index] + number if in_range(number, total[index]) else -1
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
        if in_range(*total):
            left = [max(a - b, 0) for a, b in zip(total, had)]
            if not any(left):
                continue
            usable = True
        else:
            left, usable = [0, 0, 0, 0], False
        rest.append(Pending(
            model, parse_time(time), left[0], left[1], left[2], 0, left[3],
            usable=usable, reads=False,
        ))
    return rest


def read_run(
    path: Path, root: str, tracked: set[str], tally: Tally
) -> tuple[list[LedgerRequest], list[ToolOutput]]:
    """Read the transcript of a run."""
    read_bounded(path)  # raises if it must not be read
    items: list[Pending | Result] = []
    started: dict[str, Pending] = {}
    turn: list[Pending] = []  # the requests since the end of the turn before
    calls: dict[str, tuple] = {}
    answered: set[str] = set()
    transcript = read_transcript(path)
    for event in transcript:
        data = event.get("data")
        if event.get("kind") != "acp.received" or not isinstance(data, dict):
            continue
        method = data.get("method")
        if method == "_claude/sdkMessage":
            message = get(data, "params", "message")
            if get(message, "type") != "stream_event":
                continue
            stream = get(message, "event")
            if get(stream, "type") == "message_start":
                start = get(stream, "message")
                key = get(start, "id")
                if not isinstance(key, str):
                    continue
                request = _pending(
                    get(start, "model"), event.get("time"), get(start, "usage")
                )
                if key in started:  # the same message again: not a second request
                    continue
                started[key] = request
                items.append(request)
                turn.append(request)
            elif get(stream, "type") == "message_delta":
                key = get(message, "api_message_id")
                usage = get(stream, "usage")
                if isinstance(key, str) and key in started and "output_tokens" in (
                    usage if isinstance(usage, dict) else {}
                ):
                    started[key].output = count(usage, "output_tokens")
        elif method == "session/update":
            update = get(data, "params", "update")
            if get(update, "sessionUpdate") not in ("tool_call", "tool_call_update"):
                continue
            call = update.get("toolCallId")
            if not isinstance(call, str):
                continue
            name, arguments = calls.get(call, (None, {}))
            name = get(update, "_meta", "claudeCode", "toolName") or name
            if isinstance(update.get("rawInput"), dict):
                arguments = arguments | update["rawInput"]
            calls[call] = (name, arguments)
            output = update.get("rawOutput")
            if isinstance(output, (str, list)) and call not in answered:
                answered.add(call)
                items.append(Result(call, length(output)))
        elif "id" in data and isinstance(get(data, "result"), dict):
            result = data["result"]
            if "stopReason" not in result:
                continue
            usage = list_of(get(result, "_meta", "quota", "model_usage"))
            items += _turn_rest(turn, usage, event.get("time"))
            turn = []
    tally.unreadable += transcript.unreadable
    return finish(items, calls, root, tracked, tally)
