"""A minimal ACP client for the spikes: start the Claude adapter, prompt, log everything.

The adapter gets an environment built from nothing plus a short allowlist.
Every protocol line in both directions is written to a JSONL log as it passes.
"""

import asyncio
import contextlib
import json
import os
import shutil
import signal
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from acp import PROTOCOL_VERSION
from acp.client.connection import ClientSideConnection
from acp.schema import (
    AllowedOutcome,
    DeniedOutcome,
    RequestPermissionResponse,
    TextContentBlock,
)

ADAPTER = (
    Path(__file__).resolve().parent
    / "node_modules/@agentclientprotocol/claude-agent-acp/dist/index.js"
)
TOKEN_FILE = Path("~/.config/botbattery/worker-token").expanduser()
TOKEN_NAME = "CLAUDE_CODE_OAUTH_TOKEN"
LINE_LIMIT = 16 * 1024 * 1024
STOP_TIMEOUT = 5.0  # seconds to wait after each step of stopping the adapter
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

Decide = Callable[[dict[str, Any]], bool]
McpHandler = Callable[[dict[str, Any]], dict[str, Any]]


def read_token(path: Path = TOKEN_FILE) -> str:
    """Read the worker token from its one-line ``NAME=value`` file."""
    name, _, value = path.read_text().strip().partition("=")
    if name != TOKEN_NAME or not value:
        raise ValueError(f"{path} does not hold one {TOKEN_NAME}=... line")
    return value


def build_env(
    home: Path,
    config_dir: Path,
    token: str,
    extra_env: Mapping[str, str | None] | None = None,
) -> dict[str, str]:
    """Build the adapter's whole environment.

    Only PATH, LANG and TERM come from this process. ``extra_env`` adds or
    replaces variables; a value of None removes one.
    """
    env = {name: os.environ[name] for name in ("PATH", "LANG", "TERM") if name in os.environ}
    env.setdefault("LANG", "C.UTF-8")
    env["HOME"] = str(home)
    env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    env[TOKEN_NAME] = token
    claude = shutil.which("claude")
    if claude:
        env["CLAUDE_CODE_EXECUTABLE"] = claude
    for name, value in (extra_env or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


class MessageLog:
    """An append-only JSONL log of protocol messages, flushed line by line."""

    def __init__(self, path: Path, secret: str = "") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = path.open("a", encoding="utf-8")
        self._secret = secret

    def redact(self, text: str) -> str:
        """Replace the secret in a text."""
        return text.replace(self._secret, "[redacted]") if self._secret else text

    def write(self, direction: str, line: str) -> None:
        """Log one wire line; a line that is not JSON is kept as text under ``raw``."""
        line = self.redact(line.strip())
        record: dict[str, Any] = {"t": time.monotonic(), "dir": direction}
        try:
            record["message"] = json.loads(line)
        except ValueError:
            record["raw"] = line
        self._file.write(json.dumps(record) + "\n")
        self._file.flush()

    def close(self) -> None:
        """Close the log file."""
        self._file.close()


class WireTransport:
    """Newline-delimited JSON over the adapter's pipes, tapped into a log.

    It also keeps the agent's text and the last prompt result of the current
    turn, taken from the raw messages so that adapter extensions survive.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        log: MessageLog,
        mcp: McpHandler | None = None,
    ) -> None:
        self._mcp = mcp
        self._reader = reader
        self._writer = writer
        self._log = log
        self.text: list[str] = []
        self.prompt_result: dict[str, Any] = {}

    def start_turn(self) -> None:
        """Forget the previous turn's text and result."""
        self.text = []
        self.prompt_result = {}

    async def send(self, message: dict[str, Any]) -> None:
        """Log and write one message."""
        line = json.dumps(message, separators=(",", ":"))
        self._log.write("send", line)
        self._writer.write(line.encode() + b"\n")
        await self._writer.drain()

    async def receive(self) -> dict[str, Any] | None:
        """Read, log and return the next message, or None at end of stream."""
        while line := await self._reader.readline():
            if not line.strip():
                continue
            self._log.write("recv", line.decode(errors="replace"))
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict) or self._is_extension(message):
                continue
            if self._mcp and message.get("method") == "mcp/message" and "id" in message:
                await self._serve_mcp(message)
                continue
            if self._is_unsupported(message):
                await self._refuse(message)
                continue
            self._collect(message)
            return message
        return None

    @staticmethod
    def _is_extension(message: dict[str, Any]) -> bool:
        """Say if this is an adapter notification that only belongs in the log."""
        return "id" not in message and message.get("method") not in (
            "session/update",
            "$/cancel_request",
        )

    @staticmethod
    def _is_unsupported(message: dict[str, Any]) -> bool:
        """Say if this is a request we do not implement, such as terminal or file access."""
        return (
            "id" in message
            and "method" in message
            and message["method"] != "session/request_permission"
        )

    async def _serve_mcp(self, request: dict[str, Any]) -> None:
        """Answer one MCP-over-ACP request with what the handler returns.

        The request comes from the worker's side. Malformed params, or a handler
        that fails, get a JSON-RPC error, and the session goes on.
        """
        answer: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        params = request.get("params")
        inner = params.get("params") if isinstance(params, dict) else None
        arguments = inner.get("arguments") if isinstance(inner, dict) else None
        if not (
            isinstance(params, dict)
            and isinstance(inner, dict | None)
            and isinstance(arguments, dict | None)
        ):
            answer["error"] = {"code": INVALID_PARAMS, "message": "Invalid params"}
        else:
            try:
                answer["result"] = self._mcp(params)
            except Exception:  # whatever the handler does, the session goes on
                answer["error"] = {"code": INTERNAL_ERROR, "message": "Internal error"}
        await self.send(answer)

    async def _refuse(self, request: dict[str, Any]) -> None:
        error = {"code": METHOD_NOT_FOUND, "message": "Method not found"}
        await self.send({"jsonrpc": "2.0", "id": request["id"], "error": error})

    def _collect(self, message: dict[str, Any]) -> None:
        if message.get("method") == "session/update":
            update = message.get("params", {}).get("update", {})
            if update.get("sessionUpdate") == "agent_message_chunk":
                self.text.append(update.get("content", {}).get("text", ""))
        result = message.get("result")
        if isinstance(result, dict) and "stopReason" in result:
            self.prompt_result = result

    async def close(self) -> None:
        """Close the adapter's stdin."""
        self._writer.close()
        with contextlib.suppress(ConnectionError):
            await self._writer.wait_closed()


class PermissionClient:
    """The client side of the protocol. Permission is denied unless ``decide`` says True."""

    def __init__(self, decide: Decide | None = None) -> None:
        self._decide = decide
        self.session_id: str | None = None

    async def request_permission(
        self, session_id: str, tool_call: Any, options: list[Any], **kwargs: Any
    ) -> RequestPermissionResponse:
        """Answer a permission request by choosing an option of the right kind."""
        allowed = False
        if self._decide is not None and session_id == self.session_id:
            try:
                info = tool_call.model_dump(mode="json", by_alias=True, exclude_none=True)
                allowed = self._decide(info) is True
            except Exception:  # any failure to decide means deny
                allowed = False
        wanted = "allow_once" if allowed else "reject_once"
        for option in options:
            if option.kind == wanted:
                outcome = AllowedOutcome(option_id=option.option_id)
                return RequestPermissionResponse(outcome=outcome)
        return RequestPermissionResponse(outcome=DeniedOutcome())

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        """Accept updates; the transport already logs and collects them."""


@dataclass
class PromptResult:
    """What one prompt turn returned."""

    stop_reason: str
    usage: dict[str, int]
    text: str
    meta: dict[str, Any] = field(default_factory=dict)


class Session:
    """A live ACP session in a running adapter."""

    def __init__(
        self, connection: ClientSideConnection, transport: WireTransport, session_id: str, pid: int
    ) -> None:
        self._connection = connection
        self._transport = transport
        self._closed = False
        self.session_id = session_id
        self.pid = pid

    async def prompt(self, text: str) -> PromptResult:
        """Run one turn and return its result."""
        self._transport.start_turn()
        response = await self._connection.prompt(
            session_id=self.session_id, prompt=[TextContentBlock(type="text", text=text)]
        )
        raw = self._transport.prompt_result
        usage = raw.get("usage") or {}
        return PromptResult(
            stop_reason=response.stop_reason,
            usage={key: value for key, value in usage.items() if isinstance(value, int)},
            text="".join(self._transport.text),
            meta=raw.get("_meta") or {},
        )

    async def cancel(self) -> None:
        """Ask the adapter to cancel the running turn."""
        await self._connection.cancel(session_id=self.session_id)

    async def close(self) -> None:
        """Close the ACP session. The adapter stops when the context exits."""
        if not self._closed:
            self._closed = True
            await self._connection.close_session(session_id=self.session_id)


async def _copy_stderr(stream: asyncio.StreamReader, path: Path, log: MessageLog) -> None:
    with path.open("a", encoding="utf-8") as out:
        while line := await stream.readline():
            out.write(log.redact(line.decode(errors="replace")))
            out.flush()


async def _stop(process: asyncio.subprocess.Process) -> None:
    """Stop the adapter: end of stdin first, then signals to its process group."""
    process.stdin.close()
    for signum in (signal.SIGTERM, signal.SIGKILL):
        try:
            await asyncio.wait_for(process.wait(), timeout=STOP_TIMEOUT)
            break
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signum)
    await process.wait()
    # Anything the adapter left in its group.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


@asynccontextmanager
async def open_session(
    workspace: Path,
    *,
    config_dir: Path,
    log_path: Path,
    decide: Decide | None = None,
    mcp_servers: Sequence[Any] = (),
    model: str = "claude-haiku-5-5",
    meta_options: Mapping[str, Any] | None = None,
    command: Sequence[str] | None = None,
    extra_env: Mapping[str, str | None] | None = None,
    token: str | None = None,
    session_cwd: str | None = None,
    mode: str | None = "default",
    client: PermissionClient | None = None,
    mcp_over_acp: McpHandler | None = None,
) -> AsyncIterator[Session]:
    """Start the adapter, open one session in ``workspace`` and yield it.

    The session is put in permission mode ``default``, so that tool calls
    which need permission reach ``decide``. A ``mode`` of None leaves the mode
    the session started in. ``client`` replaces the permission client, and
    ``decide`` is then not used. ``mcp_over_acp`` serves the ``mcp/message``
    requests for MCP servers of type ``acp``; it gets their params and returns
    ``{"result": ...}`` or ``{"error": ...}``.

    ``command`` replaces how the adapter is started. ``meta_options`` are
    merged into ``_meta.claudeCode.options``. Adapter stderr goes to
    ``log_path`` with the suffix ``.stderr.log``. ``session_cwd`` is the
    workspace path as the adapter sees it, if that differs (in a container).
    """
    token = read_token() if token is None else token
    command = list(command or (shutil.which("node") or "node", str(ADAPTER)))
    log = MessageLog(log_path, token)
    try:
        with tempfile.TemporaryDirectory(prefix="acp-home-", ignore_cleanup_errors=True) as home:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=build_env(Path(home), config_dir, token, extra_env),
                cwd=workspace,
                limit=LINE_LIMIT,
                start_new_session=True,
            )
            errors = asyncio.create_task(
                _copy_stderr(process.stderr, log_path.with_suffix(".stderr.log"), log)
            )
            transport = WireTransport(process.stdout, process.stdin, log, mcp_over_acp)
            client = client or PermissionClient(decide)
            connection = ClientSideConnection(client, transport)
            try:
                async with asyncio.timeout(60):
                    await connection.initialize(protocol_version=PROTOCOL_VERSION)
                    options = {"model": model, **(meta_options or {})}
                    response = await connection.new_session(
                        cwd=session_cwd or str(workspace),
                        mcp_servers=list(mcp_servers),
                        claudeCode={"options": options},
                    )
                    # The adapter may start in "auto", which never asks the client.
                    if mode is not None:
                        await connection.set_session_mode(
                            session_id=response.session_id, mode_id=mode
                        )
                client.session_id = response.session_id
                yield Session(connection, transport, response.session_id, process.pid)
            finally:
                await _stop(process)
                await connection.close()
                # A stray grandchild may hold stderr open; do not wait for it.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(errors, timeout=2)
    finally:
        log.close()
