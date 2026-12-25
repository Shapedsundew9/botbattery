"""A worker that speaks ACP: newline-delimited JSON-RPC 2.0 on a process's stdin and stdout.

Every byte from the process is untrusted. One thread reads bounded lines into a bounded
queue and one drains stderr; all else happens in the caller's thread, in one loop that
never waits longer than a moment, so deadline, cancel request and process are always seen.
"""

import contextlib
import json
import os
import queue
import re
import selectors
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from secrets import randbits
from typing import Any

from tools.harness.permissions import SUBMIT_NAME, SUBMIT_SERVER, worker_options
from tools.harness.recorder import redact
from tools.harness.worker import (
    Handlers,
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
_EXIT_WAIT = 0.5  # seconds for the last output of an ended process
_EXIT_LIMIT = 5.0  # seconds after which an ended process counts as dead, whatever arrives
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = "internal error, try again"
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

    @property
    def count(self) -> int:
        return max(len(self.messages), len(self.tools))

    def note(self, ids: set[str], value: Any) -> None:
        if isinstance(value, str) and len(ids) <= self.limit:
            ids.add(value[:_MAX_ID])


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count(value: Any) -> int:
    return value if type(value) is int and 0 <= value < _MAX_COUNT else 0


def _usage(value: Any) -> Usage:
    value = _dict(value)
    return Usage(
        input=_count(value.get("inputTokens")),
        output=_count(value.get("outputTokens")),
        cache_read=_count(value.get("cachedReadTokens")),
        cache_write=_count(value.get("cachedWriteTokens")),
    )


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
        self._closed = False
        self._session_id = ""
        self._server_id = uuid.uuid4().hex
        stderr = self._open_stderr(stderr_path)
        try:
            self._process = subprocess.Popen(
                list(command), env=env, cwd="/", bufsize=0, process_group=0,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except (OSError, ValueError) as error:
            if stderr is not None:
                os.close(stderr)
            raise WorkerError(f"the worker could not be started: {error}") from error
        os.set_blocking(self._process.stdin.fileno(), False)
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._drainer = threading.Thread(target=self._drain_stderr, args=(stderr,), daemon=True)
        self._reader.start()
        self._drainer.start()
        try:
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

    def _send(self, message: dict[str, Any]) -> None:
        message = {"jsonrpc": "2.0", **message}
        self.handlers.record("acp.sent", message)
        self._out += json.dumps(message).encode() + b"\n"

    def _request(self, method: str, params: dict[str, Any]) -> None:
        self._waiting = randbits(48)  # the worker cannot answer before it has seen it
        self._send({"id": self._waiting, "method": method, "params": params})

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
            self.handlers.record("acp.received", message)
            if "id" in message:
                if type(message["id"]) not in (int, str):
                    return self._bad("unusable request ID", line)
                self._answer(message["id"], method, _dict(message.get("params")))
            elif method == "session/update":
                self._update(_dict(message.get("params")))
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
        from tools.harness.gate import submit_schema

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
            result = cached | {"tools": [submit_schema()]}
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

    def _update(self, params: dict[str, Any]) -> None:
        turn = self._turn
        update = _dict(params.get("update"))
        kind = update.get("sessionUpdate")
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

    def _call(self, method: str, params: dict[str, Any], deadline: float) -> dict[str, Any]:
        """Send a start-up request and return its result."""
        self._request(method, params)
        while time.monotonic() < deadline:
            response = self._step()
            if response is not None:
                if not isinstance(response.get("result"), dict):
                    raise WorkerError(f"the worker refused {method}")
                return response["result"]
            if self.handlers.cancelled():
                raise WorkerError("the run was cancelled while the worker started")
        raise WorkerError(f"the worker did not answer {method} in time")

    def _start_up(self, spec: WorkerSpec) -> None:
        deadline = time.monotonic() + self.timings.start
        capabilities = {"fs": {}, "auth": {}}
        self._call(
            "initialize", {"protocolVersion": 1, "clientCapabilities": capabilities}, deadline
        )
        server = {"type": "acp", "name": SUBMIT_SERVER, "serverId": self._server_id}
        options = worker_options() | {"model": spec.model}
        session = self._call("session/new", {
            "cwd": spec.cwd,
            "mcpServers": [server],
            "_meta": {"claudeCode": {"options": options}},
        }, deadline)
        if not isinstance(session.get("sessionId"), str):
            raise WorkerError("the worker gave no session ID")
        self._session_id = session["sessionId"]
        # The adapter may start in "auto", which never asks the client.
        self._call(
            "session/set_mode", {"sessionId": self._session_id, "modeId": "default"}, deadline
        )

    def prompt(
        self, text: str, *, seconds: float, turns: int, tokens: int | None = None
    ) -> TurnResult:
        """Run one turn. The first limit reached cancels it and gives the stop reason.

        ``turns`` counts assistant messages, approximately: it is the larger of the number
        of message IDs and the number of tool calls seen in this prompt. ``tokens`` is
        compared with the sum of all four counts, which is known only when the turn ends.
        A worker that does not answer a cancel leaves a session that can only be closed.
        """
        if self._closed:
            raise WorkerError("the session is closed")
        if self._broken:
            return TurnResult(self._broken)
        turn = self._turn = _Turn(turns)
        self._cancelling = False
        reason: StopReason | None = None
        response = None
        deadline = time.monotonic() + seconds
        next_poll = 0.0
        self._request("session/prompt", {
            "sessionId": self._session_id, "prompt": [{"type": "text", "text": text}],
        })
        try:
            while response is None:
                response = self._step()
                if response is not None:
                    break
                now = time.monotonic()
                if reason is None:
                    if now >= deadline:
                        reason = StopReason.TIME_LIMIT
                    elif turn.count > turns:
                        reason = StopReason.TURN_LIMIT
                    elif now >= next_poll:
                        next_poll = now + self.timings.cancel_poll
                        if self.handlers.cancelled():
                            reason = StopReason.CANCELLED
                    if reason is not None:
                        self._cancelling = True
                        self._send({
                            "method": "session/cancel",
                            "params": {"sessionId": self._session_id},
                        })
                        deadline = now + self.timings.cancel_grace
                elif now >= deadline:
                    self._broken = StopReason.PROTOCOL_ERROR
                    break
        except _Ended as ended:
            self._broken = ended.reason
            reason = reason or ended.reason
        self._turn = None

        usage = Usage()
        if response is not None:
            result = _dict(response.get("result"))
            usage = _usage(result.get("usage"))
            stop = result.get("stopReason")
            stop = _STOP_REASONS.get(stop) if isinstance(stop, str) else None
            if reason is None and turn.count > turns:
                reason = StopReason.TURN_LIMIT
            elif reason is None and tokens is not None and usage.total > tokens:
                reason = StopReason.TOKEN_LIMIT
            reason = reason or stop or StopReason.PROTOCOL_ERROR
        # A lone surrogate cannot be written as UTF-8.
        text = turn.text.encode("utf-8", "replace").decode("utf-8")
        return TurnResult(reason, usage, redact(text, self._secrets)[:MAX_TEXT], turn.count)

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
        """Stop the process and all of its group. It may be repeated."""
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(OSError):
            self._process.stdin.close()
        wait = self.timings.close_wait
        if not self._wait_exit(wait):
            self._signal(signal.SIGTERM)
            self._wait_exit(wait)
        self._signal(signal.SIGKILL)  # the process itself, or what it left in its group
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(max(wait, 5.0))  # a killed process: only the reaping
        self._drainer.join(0.5)  # to its end, unless something still holds the pipe
        self._stop.set()
        for thread, pipe in ((self._reader, self._process.stdout),
                             (self._drainer, self._process.stderr)):
            thread.join(2)
            if not thread.is_alive():
                pipe.close()
