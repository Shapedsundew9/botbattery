"""A worker that speaks ACP: newline-delimited JSON-RPC 2.0 on a process's stdin and stdout.

Every byte from the process is untrusted. One thread reads bounded lines into a bounded
queue and one drains stderr; all else happens in the caller's thread, in one loop that
never waits longer than a moment, so deadline, cancel request and process are always seen.

Our own requests go through the SDK's `ClientSideConnection`. It only ever sees checked,
cleaned responses to them: what the worker asks and tells is handled here. The SDK's event
loop belongs to the session and is run for one step at a time, only to send a request and
to take its response.
"""

import asyncio
import contextlib
import json
import logging
import math
import os
import queue
import re
import selectors
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Coroutine, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from secrets import randbits
from typing import Any

from acp.client.connection import ClientSideConnection
from acp.schema import (
    AcpMcpServer,
    AuthCapabilities,
    ClientCapabilities,
    FileSystemCapabilities,
    TextContentBlock,
)

from botbattery.permissions import SUBMIT_NAME, SUBMIT_SERVER, worker_options
from botbattery.recorder import redact
from botbattery.worker import (
    Handlers,
    QuotaWindow,
    StopReason,
    TurnResult,
    Usage,
    WorkerError,
    WorkerSpec,
)

MAX_LINE = 16 * 1024 * 1024  # bytes of one message from the worker
MAX_DEPTH = 100  # nesting of one message
MAX_BAD_LINES = 1000
QUEUE_SIZE = 16  # lines read ahead; a full queue makes the worker wait
MAX_PENDING = 32 * 1024 * 1024  # unsent bytes above which no more requests are taken
MAX_STDERR = 1024 * 1024  # bytes of stderr that are kept
MAX_TEXT = 4000  # characters of `TurnResult.text`
_MAX_ID = 200  # characters kept of a message or tool call ID
_MAX_COUNT = 2**53  # a larger token count is nonsense
_MAX_WINDOWS = 50  # quota windows of one snapshot
_MAX_NAME = 100  # characters kept of a quota pool or meter name
_MAX_SPINS = 100  # steps of the event loop for the SDK to take a response
_EXIT_WAIT = 0.5  # seconds for the last output of an ended process
_EXIT_LIMIT = 5.0  # seconds after which an ended process counts as dead, whatever arrives
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = "internal error, try again"
_INTERNAL_CODE = -32603
_PLAN_LIMIT_CODE = -32003
_SDK_MESSAGE = "_claude/sdkMessage"
# The names of the four counts, in the order of `Usage`.
_RESULT_COUNTS = ("inputTokens", "outputTokens", "cachedReadTokens", "cachedWriteTokens")
_MODEL_COUNTS = ("inputTokens", "outputTokens", "cachedInputTokens", "cachedWriteTokens")
_LIVE_COUNTS = (
    "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
)
_EOF = object()
# A string, closed or not. Possessive, so that a long one needs no memory.
_STRING = re.compile(rb'"(?:[^"\\]++|\\.)*+"?', re.DOTALL)
_NOT_BRACKET = re.compile(rb"[^\[\]{}]++")
_STOP_REASONS = {
    "end_turn": StopReason.FINISHED,
    "refusal": StopReason.FINISHED,
    "cancelled": StopReason.CANCELLED,
    "max_turn_requests": StopReason.TURN_LIMIT,
    "max_tokens": StopReason.TOKEN_LIMIT,
}

# A second line of defence: nothing of the SDK is ever printed.
logging.getLogger("acp").addHandler(logging.NullHandler())
logging.getLogger("acp").propagate = False


@dataclass(frozen=True)
class Timings:
    """The waits of a session, in seconds."""

    start: float = 60.0  # for the whole start-up
    cancel_grace: float = 10.0  # for the answer to a cancelled prompt
    close_wait: float = 5.0  # after each step of stopping the process
    cancel_poll: float = 1.0  # between two looks for a cancel request


class _Ended(Exception):
    """The session cannot go on."""

    def __init__(self, reason: StopReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass
class _Turn:
    """What one prompt has seen so far."""

    limit: int
    messages: set[str] = field(default_factory=set)
    tools: set[str] = field(default_factory=set)
    text_id: str = ""
    text: str = ""
    # Live counts by API message ID, their sums, and the last message of each agent.
    live: dict[str, list[int]] = field(default_factory=dict)
    sums: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    current: dict[str | None, str | None] = field(default_factory=dict)
    cost_before: float = 0.0
    cost_total: float | None = None

    @property
    def count(self) -> int:
        return max(len(self.messages), len(self.tools), len(self.live))

    @property
    def usage(self) -> Usage:
        return Usage(*(min(total, _MAX_COUNT) for total in self.sums))

    @property
    def cost(self) -> float | None:
        if self.cost_total is None or self.cost_total < self.cost_before:
            return None
        return self.cost_total - self.cost_before

    def note(self, ids: set[str], value: Any) -> None:
        if isinstance(value, str) and len(ids) <= self.limit:
            ids.add(value[:_MAX_ID])


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _is_count(value: Any) -> bool:
    return type(value) is int and 0 <= value < _MAX_COUNT


def _count(value: Any) -> int:
    return value if _is_count(value) else 0


def _usage(value: Any) -> Usage:
    value = _dict(value)
    return Usage(*(_count(value.get(name)) for name in _RESULT_COUNTS))


def _final_usage(result: dict[str, Any]) -> tuple[Usage, bool]:
    """Return the counts of a prompt's result and whether they are usable.

    They are those of all models, else of its `usage`, in which the counts of the cache
    may be left out.
    """
    quota = _dict(_dict(result.get("_meta")).get("quota"))
    rows = [_dict(_dict(row).get("token_count")) for row in _list(quota.get("model_usage"))]
    if rows and all(_is_count(row.get(name)) for row in rows for name in _MODEL_COUNTS):
        sums = (min(sum(row[name] for row in rows), _MAX_COUNT) for name in _MODEL_COUNTS)
        return Usage(*sums), True
    value = _dict(result.get("usage"))
    required, optional = _RESULT_COUNTS[:2], _RESULT_COUNTS[2:]
    usable = all(_is_count(value.get(name)) for name in required) and all(
        value.get(name) is None or _is_count(value.get(name)) for name in optional
    )
    return _usage(value), usable


def _amount(value: Any) -> float | None:
    """Return a finite number that is not negative, or None."""
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _time(value: Any) -> datetime | None:
    """Return an ISO time with a zone, in UTC, or None."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
        return None if when.utcoffset() is None else when.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _too_deep(line: bytes) -> bool:
    """Say if the JSON is nested deeper than `MAX_DEPTH`, without parsing it."""
    if line.count(b"[") + line.count(b"{") <= MAX_DEPTH:
        return False
    depth = 0
    for bracket in _NOT_BRACKET.sub(b"", _STRING.sub(b"", line)):
        if bracket in b"[{":
            depth += 1
            if depth > MAX_DEPTH:
                return True
        else:
            depth -= 1
    return False


@contextlib.contextmanager
def _signals_held() -> Iterator[None]:
    """Block all signals in this thread, so that no handler raises here: asyncio can
    swallow what one raises. The kernel keeps them until the mask is restored.

    It also serves to start threads with all signals blocked, as they inherit the mask.
    """
    if threading.current_thread() is not threading.main_thread():
        yield  # handlers never run here
        return
    before = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    try:
        # Inside the `try`: it can raise what a pending handler raises, with the mask set.
        signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
        yield
    finally:
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, before)  # runs the handlers
        except BaseException:
            # One that raises leaves the others waiting until signals are checked again.
            signal.pthread_sigmask(signal.SIG_BLOCK, [])
            raise


class _Transport:
    """What the SDK sends its requests through, and gets their responses from."""

    def __init__(self, session: "AcpSession") -> None:
        self._session = session
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._sdk_id: Any = None

    async def send(self, message: dict[str, Any]) -> None:
        if "id" in message:
            # The SDK counts 0, 1, 2, which a worker can guess. On the wire the ID is
            # random: the worker cannot answer before it has seen it.
            self._sdk_id = message["id"]
            self._session._waiting = randbits(48)
            message = message | {"id": self._session._waiting}
        self._session._send(message)

    def deliver(self, response: dict[str, Any]) -> None:
        """Hand the SDK a clean copy of the response: only the fields that we use."""
        result = response.get("result")
        if isinstance(result, dict):
            version, session_id = result.get("protocolVersion"), result.get("sessionId")
            stop = result.get("stopReason")
            clean: dict[str, Any] = {"result": {
                "protocolVersion": version if type(version) is int and 0 <= version < 65536 else 1,
                "sessionId": session_id if isinstance(session_id, str) else "",
                "stopReason":
                    stop if isinstance(stop, str) and stop in _STOP_REASONS else "end_turn",
            }}
        else:
            code = _dict(response.get("error")).get("code")
            clean = {"error": {
                "code": code if type(code) is int else _INTERNAL_CODE,
                "message": "the worker's error",
            }}
        self._inbox.put_nowait({"jsonrpc": "2.0", "id": self._sdk_id, **clean})

    async def receive(self) -> dict[str, Any]:
        return await self._inbox.get()

    async def close(self) -> None:
        pass  # the process is the session's


class AcpSession:
    """One ACP session with a process that the session owns."""

    def __init__(
        self,
        command: Sequence[str],
        env: dict[str, str],
        spec: WorkerSpec,
        handlers: Handlers,
        *,
        timings: Timings = Timings(),
        stderr_path: Path | None = None,
        secrets: Iterable[str] = (),
    ) -> None:
        """Start ``command`` with exactly ``env`` and open a session. Raises WorkerError.

        Its stderr goes to ``stderr_path``, without the ``secrets``, or nowhere.
        """
        self.handlers, self.timings = handlers, timings
        self._role = spec.role  # of the submit tool that is served
        self._secrets = [secret for secret in secrets if secret]
        self._queue: queue.Queue[Any] = queue.Queue(QUEUE_SIZE)
        self._stop = threading.Event()
        self._out = bytearray()
        self._waiting: int | None = None
        self._turn: _Turn | None = None
        self._cancelling = False
        self._broken: StopReason | None = None
        self._bad_lines = 0
        self._exit_seen: float | None = None
        self._closed = False  # no more prompts
        self._finished = False  # `close` has done all of its work
        self._session_id = ""
        self._cost = 0.0  # the session's last known total
        self._client: ClientSideConnection | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._reader: threading.Thread | None = None
        self._drainer: threading.Thread | None = None
        self._server_id = uuid.uuid4().hex
        stderr = self._stderr = self._open_stderr(stderr_path)
        try:
            self._process = subprocess.Popen(
                list(command), env=env, cwd="/", bufsize=0, process_group=0,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except (OSError, ValueError) as error:
            if stderr is not None:
                os.close(stderr)
            raise WorkerError(f"the worker could not be started: {error}") from error
        try:
            os.set_blocking(self._process.stdin.fileno(), False)
            self._reader = threading.Thread(target=self._read_stdout, daemon=True)
            self._drainer = threading.Thread(
                target=self._drain_stderr, args=(stderr,), daemon=True
            )
            # A signal must reach the main thread only, or `_signals_held` cannot hold it.
            with _signals_held():
                self._reader.start()
                self._drainer.start()
            self._loop = asyncio.new_event_loop()
            self._loop.set_exception_handler(lambda loop, context: None)  # never print
            self._transport = _Transport(self)
            with _signals_held():
                self._client = self._loop.run_until_complete(self._connect())
            self._start_up(spec)
        except _Ended as ended:
            self.close()
            raise WorkerError(f"the worker did not start: {ended.reason}") from ended
        except BaseException:
            self.close()
            raise

    # Threads.

    def _chunks(self, fd: int) -> Iterator[bytes]:
        """Yield what a pipe gives, until it ends or the session stops."""
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while not self._stop.is_set():
                if selector.select(0.05):
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        return
                    yield chunk

    def _put(self, item: Any) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(queue.Full):
                self._queue.put(item, timeout=0.05)
                return

    def _read_stdout(self) -> None:
        """Queue each line, and None for a line that is too long."""
        line = bytearray()
        too_long = False
        for chunk in self._chunks(self._process.stdout.fileno()):
            first = True
            for part in chunk.split(b"\n"):
                if not first:  # a newline came before this part
                    if too_long:
                        self._put(None)
                    elif line.strip():
                        self._put(bytes(line))
                    line.clear()
                    too_long = False
                first = False
                if too_long or len(line) + len(part) > MAX_LINE:
                    too_long = True
                    line.clear()
                else:
                    line += part
        self._put(_EOF)

    def _open_stderr(self, path: Path | None) -> int | None:
        if path is None:
            return None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
            return os.open(path, flags, 0o600)
        except OSError as error:
            raise WorkerError(f"cannot open {path}: {error}") from error

    def _drain_stderr(self, out: int | None) -> None:
        """Keep the first `MAX_STDERR` bytes, redacted; read the rest and drop it."""
        # Latin-1 maps bytes to characters one to one, whatever the worker writes.
        secrets = [secret.encode().decode("latin-1") for secret in self._secrets]
        overlap = 2 * max(map(len, secrets), default=0)
        pending, room = "", MAX_STDERR

        def write(text: str) -> None:
            nonlocal room
            data = text.encode("latin-1", "replace")[:room]
            if out is not None and data:
                with contextlib.suppress(OSError):
                    room -= os.write(out, data)

        try:
            for chunk in self._chunks(self._process.stderr.fileno()):
                pending = redact(pending + chunk.decode("latin-1"), secrets)
                # Keep back what could be the start of a secret.
                if len(pending) > overlap:
                    cut = len(pending) - overlap
                    write(pending[:cut])
                    pending = pending[cut:]
            write(pending)
        finally:
            if out is not None:
                os.close(out)

    # The loop.

    def _exited(self) -> bool:
        """Say if the process has ended, without reaping it: its group stays ours."""
        if self._process.returncode is not None:
            return True
        options = os.WEXITED | os.WNOHANG | os.WNOWAIT
        return os.waitid(os.P_PID, self._process.pid, options) is not None

    def _flush(self) -> None:
        """Write as much as the worker takes now."""
        try:
            while self._out:
                written = os.write(self._process.stdin.fileno(), self._out[:65536])
                del self._out[:written]
        except BlockingIOError:
            pass
        except (OSError, ValueError):  # the worker reads no more: its end will show
            self._out.clear()

    def _step(self) -> dict[str, Any] | None:
        """Send, take at most one line and handle it. Return the awaited response."""
        self._flush()
        if self._exited():
            self._exit_seen = self._exit_seen or time.monotonic()
        ended = 0.0 if self._exit_seen is None else time.monotonic() - self._exit_seen
        if ended > _EXIT_LIMIT:
            raise _Ended(StopReason.DIED)
        if len(self._out) > MAX_PENDING:
            time.sleep(0.02)
            return None
        try:
            item = self._queue.get(timeout=0.02 if self._out else 0.05)
        except queue.Empty:
            if ended > _EXIT_WAIT:
                raise _Ended(StopReason.DIED) from None
            return None
        if item is _EOF:
            raise _Ended(StopReason.DIED)
        response = self._handle(item)
        self._flush()
        return response

    # The SDK.

    async def _connect(self) -> ClientSideConnection:
        return ClientSideConnection(object(), self._transport)

    def _spin(self) -> None:
        """Run the event loop for one step."""
        with _signals_held():
            self._loop.call_soon(self._loop.stop)
            self._loop.run_forever()

    def _request(self, call: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Let the SDK send a request or notification."""
        task = self._loop.create_task(call)
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        self._spin()
        if task.done():
            task.result()  # it could not be sent, or needs no answer
        return task

    def _deliver(self, task: asyncio.Task[Any], response: dict[str, Any]) -> None:
        """Let the SDK end a request. The verdict is taken from ``response``, not from it."""
        self._transport.deliver(response)
        for _ in range(_MAX_SPINS):
            if task.done():
                return
            self._spin()

    async def _disconnect(self) -> None:
        if self._client is not None:
            await self._client.close()
        rest = asyncio.all_tasks() - {asyncio.current_task()}
        for task in rest:
            task.cancel()
        await asyncio.gather(*rest, return_exceptions=True)

    # The wire.

    def _send(self, message: dict[str, Any]) -> None:
        message = {"jsonrpc": "2.0", **message}
        self.handlers.record("acp.sent", message)
        self._out += json.dumps(message).encode() + b"\n"

    def _bad(self, reason: str, line: bytes | None = None) -> None:
        """Record a line that is dropped, and end the session after too many."""
        # Redacted before the cut, so that a cut cannot leave part of a secret.
        start = "" if line is None else redact(line.decode(errors="replace"), self._secrets)[:200]
        self.handlers.record("acp.dropped", {"reason": reason, "start": start})
        self._bad_lines += 1
        if self._bad_lines > MAX_BAD_LINES:
            raise _Ended(StopReason.PROTOCOL_ERROR)

    def _handle(self, line: bytes | None) -> dict[str, Any] | None:
        if line is None:
            return self._bad("line too long")
        try:
            # Given bytes, `json.loads` would also take UTF-16 and UTF-32, in which the
            # depth check cannot see the brackets.
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            return self._bad("not UTF-8", line)
        if _too_deep(line):
            return self._bad("nested too deeply", line)
        try:
            message = json.loads(text)
        except (ValueError, RecursionError):
            return self._bad("not JSON", line)
        if not isinstance(message, dict):
            return self._bad("not a message", line)
        method = message.get("method")
        if isinstance(method, str):
            if method == _SDK_MESSAGE and "id" not in message:
                return self._sdk_message(message)
            self.handlers.record("acp.received", message)
            if "id" in message:
                if type(message["id"]) not in (int, str):
                    return self._bad("unusable request ID", line)
                self._answer(message["id"], method, _dict(message.get("params")))
            elif method == "session/update":
                self._update(_dict(message.get("params")))
            elif method == "quota/status_update":
                self.handlers.quota(self._windows(_dict(message.get("params"))))
            return None
        awaited = (
            "method" not in message
            and type(message.get("id")) is int
            and message["id"] == self._waiting
            and ("result" in message or "error" in message)
        )
        if not awaited:
            return self._bad("unexpected message", line)
        self.handlers.record("acp.received", message)
        self._waiting = None
        return message

    # What the worker asks and tells.

    def _answer(self, request_id: int | str, method: str, params: dict[str, Any]) -> None:
        if method == "session/request_permission":
            self._send({"id": request_id, "result": self._permission(params)})
        elif method == "mcp/message":
            self._send({"id": request_id, "result": self._mcp(params)})
        else:
            error = {"code": _METHOD_NOT_FOUND, "message": "Method not found"}
            self._send({"id": request_id, "error": error})

    def _allowed(self, params: dict[str, Any]) -> bool:
        call = _dict(params.get("toolCall"))
        meta = _dict(_dict(call.get("_meta")).get("claudeCode"))
        # The main agent names the tool in `name`, subagents in `_meta`.
        names = [name for name in (call.get("name"), meta.get("toolName")) if name is not None]
        if params.get("sessionId") != self._session_id or not names:
            return False
        tool_input = call.get("rawInput")
        if not all(isinstance(name, str) and name == names[0] for name in names):
            return False
        if not isinstance(tool_input, dict):
            return False
        try:
            return self.handlers.permission(names[0], tool_input) is True
        except Exception:  # any failure to decide means no
            return False

    def _permission(self, params: dict[str, Any]) -> dict[str, Any]:
        cancelled = {"outcome": {"outcome": "cancelled"}}
        if self._cancelling:
            return cancelled
        wanted = "allow_once" if self._allowed(params) else "reject_once"
        options = params.get("options")
        for option in options if isinstance(options, list) else []:
            option = _dict(option)
            if option.get("kind") == wanted and isinstance(option.get("optionId"), str):
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
        return cancelled

    def _mcp(self, params: dict[str, Any]) -> dict[str, Any]:
        """Serve one request to the `submit` MCP server."""
        # Imported here: `gate` imports `checks`, which imports the module that imports us.
        from botbattery.gate import submit_schema

        if params.get("serverId") != self._server_id:
            return {"error": {"code": _INVALID_PARAMS, "message": "unknown server"}}
        method, inner = params.get("method"), _dict(params.get("params"))
        cached = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"}
        if method == "server/discover":
            result = cached | {
                "supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}},
            }
        elif method == "initialize":
            version = inner.get("protocolVersion")
            result = {
                "protocolVersion": version if isinstance(version, str) else "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SUBMIT_SERVER, "version": "1"},
            }
        elif method == "tools/list":
            result = cached | {"tools": [submit_schema(self._role)]}
        elif method == "tools/call" and inner.get("name") == SUBMIT_NAME:
            result = self._submit(inner.get("arguments"))
        else:
            return {"error": {"code": _METHOD_NOT_FOUND, "message": "method not served"}}
        return {"result": result}

    def _submit(self, arguments: Any) -> dict[str, Any]:
        failed = False
        try:
            text = json.dumps(self.handlers.submit(arguments))
        except Exception:  # the worker learns no details
            text, failed = _INTERNAL_ERROR, True
        content = [{"type": "text", "text": text}]
        return {"content": content, "isError": failed, "resultType": "complete"}

    def _sdk_message(self, message: dict[str, Any]) -> None:
        """Count the tokens of a streamed model message; the rest repeats `session/update`."""
        params = _dict(message.get("params"))
        outer = _dict(params.get("message"))
        event = _dict(outer.get("event"))
        kind = event.get("type")
        if outer.get("type") != "stream_event" or kind not in ("message_start", "message_delta"):
            return
        self.handlers.record("acp.received", message)
        turn = self._turn
        if turn is None or params.get("sessionId") != self._session_id:
            return
        before = turn.usage
        parent = outer.get("parent_tool_use_id")
        parent = parent[:_MAX_ID] if isinstance(parent, str) else None
        if kind == "message_start":
            start = _dict(event.get("message"))
            message_id, usage = start.get("id"), _dict(start.get("usage"))
            message_id = message_id[:_MAX_ID] if isinstance(message_id, str) else None
            if message_id is not None and message_id not in turn.live:
                if len(turn.live) <= turn.limit:
                    turn.live[message_id] = [0, 0, 0, 0]
                else:
                    message_id = None
            if parent in turn.current or len(turn.current) <= turn.limit:
                turn.current[parent] = message_id
        else:
            message_id, usage = turn.current.get(parent), _dict(event.get("usage"))
        counts = turn.live.get(message_id) if message_id is not None else None
        if counts is None:
            return
        for index, name in enumerate(_LIVE_COUNTS):
            value = usage.get(name)
            if _is_count(value):  # cumulative: it replaces the old one
                turn.sums[index] += value - counts[index]
                counts[index] = value
        if turn.usage != before:
            self.handlers.usage(turn.usage)

    def _windows(self, params: dict[str, Any]) -> tuple[QuotaWindow, ...]:
        """Return the usable windows of one quota snapshot."""
        def name(value: str) -> str:
            value = value.encode("utf-8", "replace").decode("utf-8")
            return redact(value, self._secrets)[:_MAX_NAME]

        windows: list[QuotaWindow] = []
        for pool in map(_dict, _list(params.get("pools"))):
            for meter in map(_dict, _list(pool.get("meters"))):
                ids = pool.get("poolId"), meter.get("meterId")
                if len(windows) < _MAX_WINDOWS and all(isinstance(i, str) and i for i in ids):
                    windows.append(QuotaWindow(
                        name(ids[0]), name(ids[1]), _amount(meter.get("usedPercent")),
                        _time(meter.get("resetsAt")),
                    ))
        return tuple(windows)

    def _note_cost(self, cost: Any) -> None:
        """Keep the running total of the session's cost, if it is a usable one."""
        cost = _dict(cost)
        amount = _amount(cost.get("amount"))
        if amount is None or cost.get("currency") != "USD":
            return
        self._cost = amount
        if self._turn is not None:
            self._turn.cost_total = amount

    def _update(self, params: dict[str, Any]) -> None:
        turn = self._turn
        update = _dict(params.get("update"))
        kind = update.get("sessionUpdate")
        if kind == "usage_update":
            self._note_cost(update.get("cost"))
        if turn is None:
            return
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            turn.note(turn.messages, update.get("messageId"))
        elif kind == "tool_call":
            turn.note(turn.tools, update.get("toolCallId"))
        if kind == "agent_message_chunk":
            text = _dict(update.get("content")).get("text")
            if isinstance(text, str):
                message_id = update.get("messageId")
                message_id = message_id[:_MAX_ID] if isinstance(message_id, str) else ""
                if message_id != turn.text_id:
                    turn.text_id, turn.text = message_id, ""
                # Kept longer than the result, so that a cut cannot split a secret.
                turn.text = (turn.text + text[: 2 * MAX_TEXT])[: 2 * MAX_TEXT]

    # The protocol as we use it.

    def _call(
        self, method: str, call: Coroutine[Any, Any, Any], deadline: float
    ) -> dict[str, Any]:
        """Send a start-up request and return its result."""
        task = self._request(call)
        while time.monotonic() < deadline:
            response = self._step()
            if response is not None:
                if not isinstance(response.get("result"), dict):
                    raise WorkerError(f"the worker refused {method}")
                self._deliver(task, response)
                return response["result"]
            if self.handlers.cancelled():
                raise WorkerError("the run was cancelled while the worker started")
        raise WorkerError(f"the worker did not answer {method} in time")

    def _start_up(self, spec: WorkerSpec) -> None:
        deadline = time.monotonic() + self.timings.start
        client = self._client
        capabilities = ClientCapabilities(fs=FileSystemCapabilities(), auth=AuthCapabilities())
        self._call(
            "initialize",
            client.initialize(protocol_version=1, client_capabilities=capabilities),
            deadline,
        )
        server = AcpMcpServer(type="acp", name=SUBMIT_SERVER, server_id=self._server_id)
        claude_code = {
            "options": worker_options() | {"model": spec.model},
            "emitRawSDKMessages": [{"type": "stream_event"}],  # for live token counts
        }
        session = self._call(
            "session/new",
            client.new_session(cwd=spec.cwd, mcp_servers=[server], claudeCode=claude_code),
            deadline,
        )
        if not isinstance(session.get("sessionId"), str):
            raise WorkerError("the worker gave no session ID")
        self._session_id = session["sessionId"]
        # The adapter may start in "auto", which never asks the client.
        self._call(
            "session/set_mode",
            client.set_session_mode(session_id=self._session_id, mode_id="default"),
            deadline,
        )

    def prompt(
        self, text: str, *, seconds: float, turns: int, tokens: int | None = None
    ) -> TurnResult:
        """Run one turn. The first limit reached cancels it and gives the stop reason.

        ``turns`` counts assistant messages, approximately: it is the largest of the
        numbers of message IDs, of tool calls and of model messages seen in this prompt.
        ``tokens`` is compared with the sum of all four counts, live and at the end.
        A worker that does not answer a cancel leaves a session that can only be closed.
        """
        if self._closed:
            raise WorkerError("the session is closed")
        if self._broken:
            return TurnResult(self._broken, complete=False)
        turn = self._turn = _Turn(turns, cost_before=self._cost)
        self._cancelling = False
        reason: StopReason | None = None
        response = None
        deadline = time.monotonic() + seconds
        next_poll = 0.0
        task = self._request(self._client.prompt(
            session_id=self._session_id, prompt=[TextContentBlock(type="text", text=text)]
        ))
        try:
            while response is None:
                response = self._step()
                if response is not None:
                    self._deliver(task, response)
                    break
                now = time.monotonic()
                if reason is None:
                    if now >= deadline:
                        reason = StopReason.TIME_LIMIT
                    elif turn.count > turns:
                        reason = StopReason.TURN_LIMIT
                    elif tokens is not None and turn.usage.total > tokens:
                        reason = StopReason.TOKEN_LIMIT
                    elif now >= next_poll:
                        next_poll = now + self.timings.cancel_poll
                        if self.handlers.cancelled():
                            reason = StopReason.CANCELLED
                    if reason is not None:
                        self._cancelling = True
                        self._request(self._client.cancel(session_id=self._session_id))
                        deadline = now + self.timings.cancel_grace
                elif now >= deadline:
                    self._broken = StopReason.PROTOCOL_ERROR
                    break
        except _Ended as ended:
            self._broken = ended.reason
            reason = reason or ended.reason
        self._turn = None

        usage = turn.usage
        complete = False
        if response is not None:
            result = _dict(response.get("result"))
            final, usable = _final_usage(result)
            complete = usable and final.total >= usage.total
            if final.total >= usage.total:
                usage = final
            stop = result.get("stopReason")
            stop = _STOP_REASONS.get(stop) if isinstance(stop, str) else None
            error = _dict(response.get("error"))
            if "result" not in response and error.get("code") == _PLAN_LIMIT_CODE:
                stop = StopReason.PLAN_LIMIT
            if reason is None and turn.count > turns:
                reason = StopReason.TURN_LIMIT
            elif reason is None and tokens is not None and usage.total > tokens:
                reason = StopReason.TOKEN_LIMIT
            reason = reason or stop or StopReason.PROTOCOL_ERROR
        # A lone surrogate cannot be written as UTF-8.
        text = turn.text.encode("utf-8", "replace").decode("utf-8")
        return TurnResult(
            reason, usage, redact(text, self._secrets)[:MAX_TEXT], turn.count, turn.cost,
            complete,
        )

    # The end.

    def _wait_exit(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while not self._exited():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
        return True

    def _signal(self, signum: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self._process.pid, signum)

    def close(self) -> None:
        """Stop the process and all of its group. It may be repeated.

        An exception, such as from a second Ctrl-C, still gets the group killed, and the
        next call finishes what this one did not.
        """
        if self._finished:
            return
        self._closed = True
        try:
            with contextlib.suppress(OSError):
                self._process.stdin.close()
            wait = self.timings.close_wait
            if not self._wait_exit(wait):
                self._signal(signal.SIGTERM)
                self._wait_exit(wait)
        finally:
            self._release()
        self._finished = True

    def _release(self) -> None:
        """Kill the group, reap the process and give back threads, pipes and loop."""
        if self._process.returncode is None:  # once reaped, the group may not be ours
            self._signal(signal.SIGKILL)  # the process, or what it left in its group
        with contextlib.suppress(subprocess.TimeoutExpired):
            # A killed process: only the reaping.
            self._process.wait(max(self.timings.close_wait, 5.0))
        drainer_started = self._drainer is not None and self._drainer.ident is not None
        if drainer_started:
            self._drainer.join(0.5)  # to its end, unless something still holds the pipe
        elif self._stderr is not None:
            os.close(self._stderr)  # else the drainer closes it
            self._stderr = None
        self._stop.set()
        for thread, pipe in ((self._reader, self._process.stdout),
                             (self._drainer, self._process.stderr)):
            if thread is not None and thread.ident is not None:
                thread.join(2)
                if thread.is_alive():
                    continue
            pipe.close()
        if self._loop is not None and not self._loop.is_closed():
            with _signals_held():
                self._loop.run_until_complete(self._disconnect())
                self._loop.close()
