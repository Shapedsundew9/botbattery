"""A worker that is a Python script of the repository, run in a container without network.

The script gets the task on standard input and prints its submission on standard output. It
has no credential. Standard error is for its own notes.
"""

import contextlib
import json
import os
import selectors
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from botbattery.config import Config
from botbattery.containers import (
    DockerError,
    clean_output,
    client_env,
    image_id,
    stop,
    worker_command,
)
from botbattery.project import Project
from botbattery.worker import (
    Handlers,
    StopReason,
    TurnResult,
    Worker,
    WorkerError,
    WorkerSpec,
)

MAX_OUTPUT = 4 * 1024 * 1024  # bytes of standard output; more ends the script
MAX_LOG = 1024 * 1024  # bytes of standard error that go to the log
_TAIL = 64 * 1024  # bytes of standard error kept for the reason
_HEAD = 64 * 1024  # bytes of standard error in which the start line is looked for
_REASON_LINES = 10
_REASON_CHARS = 1000
_CANCEL_POLL = 0.2  # seconds between two questions for a cancel
_STARTED = b"botbattery-script-started"
# What the client writes before this line is Docker's, what comes after it is the script's.
_SHELL = f'echo {_STARTED.decode()} >&2; exec python3 "$1"'


class _Errors:
    """Standard error: from the start line on, the log's beginning and the end in memory."""

    def __init__(self, log: int | None) -> None:
        self.log, self.room = log, MAX_LOG
        self.head = bytearray()
        self.tail = bytearray()  # before the start line, that of the Docker client
        self.started = False

    def add(self, chunk: bytes) -> None:
        if not self.started:
            seen = len(self.head)
            self.head += chunk[: _HEAD - seen]
            at = (b"\n" + self.head).find(b"\n" + _STARTED + b"\n")
            if at < 0:
                self._keep(chunk)
                return
            self.started = True
            self.tail.clear()
            chunk = chunk[at + len(_STARTED) + 1 - seen :]
        if self.log is not None and self.room and chunk:
            with contextlib.suppress(OSError):
                self.room -= os.write(self.log, chunk[: self.room])
        self._keep(chunk)

    def _keep(self, chunk: bytes) -> None:
        self.tail += chunk
        del self.tail[:-_TAIL]

    def last_lines(self) -> str:
        text = clean_output(self.tail.decode(errors="replace"))
        lines = [line for line in text.split("\n") if line.strip()]
        return "\n".join(lines[-_REASON_LINES:])[-_REASON_CHARS:]


def _pump(
    process: subprocess.Popen[bytes], out: bytearray, errors: _Errors, seconds: float,
    handlers: Handlers,
) -> StopReason | None:
    """Read both streams until the client has ended, or say why it has to be stopped.

    `FAILED` stands for too much standard output.
    """
    deadline, ask = time.monotonic() + seconds, 0.0
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        selector.register(process.stderr, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            if now >= ask:
                if handlers.cancelled():
                    return StopReason.CANCELLED
                ask = now + _CANCEL_POLL
            if now >= deadline:
                return StopReason.TIME_LIMIT
            ready = selector.select(min(deadline - now, 0.1))
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                elif key.fileobj is process.stderr:
                    errors.add(chunk)
                elif len(out) + len(chunk) > MAX_OUTPUT:
                    return StopReason.FAILED
                else:
                    out += chunk
            # Ended: all is read, or something still holds a pipe and says nothing.
            if not ready and process.poll() is not None:
                return None


def _end(process: subprocess.Popen[bytes]) -> None:
    """Leave no client process behind."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()
    process.stdout.close()
    process.stderr.close()


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _result(stop_reason: StopReason, text: str = "") -> TurnResult:
    return TurnResult(stop_reason, None, text, turns=1)


class _ScriptSession:
    """One script, which is started once."""

    def __init__(
        self, command: list[str], spec: WorkerSpec, handlers: Handlers, docker: str,
        image: str | None, log: Path | None,
    ) -> None:
        self._command, self._run_id, self._handlers = command, spec.run_id, handlers
        self._docker, self._log = docker, log
        self.image = image  # the ID of the container's image, if docker told it
        self._used = False
        self._left = False  # a container may be there

    def prompt(
        self, text: str, *, seconds: float, turns: int, tokens: int | None = None
    ) -> TurnResult:
        """Run the script with ``text`` on standard input and submit what it prints."""
        if self._used:
            raise WorkerError("a script is started only once")
        self._used = True
        out = bytearray()
        log = self._open_log()
        try:
            errors = _Errors(log)
            why, code = self._run(text, seconds, out, errors)
        finally:
            if log is not None:
                os.close(log)
        if why == StopReason.CANCELLED or self._handlers.cancelled():
            return _result(StopReason.CANCELLED)
        if why == StopReason.TIME_LIMIT:
            return _result(why)
        if why == StopReason.FAILED:
            return _result(why, f"it printed over {MAX_OUTPUT} bytes on standard output")
        said = errors.last_lines()
        if not errors.started or code < 0:
            raise WorkerError(
                f"Docker did not run the script (exit code {code})" + (said and f": {said}")
            )
        if code:
            wrong = f"exit code {code}: {said}" if said else (
                f"exit code {code}, and nothing on standard error"
            )
            return _result(StopReason.FAILED, wrong)
        return self._submit(bytes(out))

    def _open_log(self) -> int | None:
        if self._log is None:
            return None
        try:
            self._log.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
            return os.open(self._log, flags, 0o600)
        except OSError as error:
            raise WorkerError(f"cannot open {self._log}: {error}") from error

    def _run(
        self, text: str, seconds: float, out: bytearray, errors: _Errors
    ) -> tuple[StopReason | None, int]:
        """Run the container to its end and remove it. Return `_pump`'s and the exit code."""
        # A file and not a pipe: a script that never reads it blocks nobody.
        with tempfile.TemporaryFile() as given:
            given.write(text.encode())
            given.seek(0)
            try:
                process = subprocess.Popen(
                    self._command, env=client_env(), stdin=given, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, start_new_session=True,
                )
            except (OSError, ValueError) as error:
                raise WorkerError(f"Docker could not be started: {error}") from error
            self._left = True
            try:
                why = _pump(process, out, errors, seconds, self._handlers)
            except BaseException:
                _end(process)
                with contextlib.suppress(DockerError):
                    self.close()
                raise
            _end(process)
        try:
            self.close()  # before the submission: nothing may change the clone any more
        except DockerError as error:
            raise WorkerError(f"the script's container was not removed: {error}") from error
        return why, process.returncode

    def _submit(self, out: bytes) -> TurnResult:
        if not out.strip():
            return _result(StopReason.FAILED, "it printed nothing on standard output")
        try:
            # Decoded first: of bytes, `json.loads` also takes UTF-16.
            value = json.loads(out.decode(), parse_constant=_no_constant)
        except (ValueError, RecursionError):
            value = None
        if not isinstance(value, dict):
            return _result(StopReason.FAILED, "its standard output is not one JSON object")
        answer = self._handlers.submit(value)
        if answer["accepted"]:
            return _result(StopReason.FINISHED)
        violations = "; ".join(answer["violations"])
        return _result(StopReason.FAILED, f"its submission was refused: {violations}")

    def close(self) -> None:
        """Remove the container. Raises DockerError."""
        if self._left:
            stop(self._run_id, docker=self._docker)
            self._left = False


class ScriptWorker:
    """Run a Python script of the run's clone in a container without network or secrets."""

    def __init__(
        self,
        image: str,
        *,
        volume: str = "botbattery",
        docker: str = "docker",
        mountinfo: Path = Path("/proc/self/mountinfo"),
        log_folder: Path | None = None,
    ) -> None:
        """``log_folder`` gets the stderr of each run, as `<run-id>.stderr.log`."""
        self.image, self.volume, self.docker = image, volume, docker
        self.mountinfo, self.log_folder = mountinfo, log_folder

    def start(self, spec: WorkerSpec, handlers: Handlers) -> _ScriptSession:
        """Look up the image; the container starts in `prompt`. Raises WorkerError."""
        if spec.script is None:
            raise WorkerError("there is no script to run")
        try:
            image = image_id(self.docker, self.image)
            command = worker_command(
                spec.run_id, spec.clone, image or self.image,
                ["sh", "-c", _SHELL, "sh", f"/work/{spec.script}"],
                seconds=spec.limits.minutes * 60 + spec.idle_seconds, volume=self.volume,
                # Bytecode of an imported neighbour would be a changed file of the clone.
                variables={"PYTHONDONTWRITEBYTECODE": "1"}, mountinfo=self.mountinfo,
                docker=self.docker, network="none",
            )
        except (DockerError, OSError) as error:
            raise WorkerError(f"the worker cannot be started: {error}") from error
        log = self.log_folder and self.log_folder / f"{spec.run_id}.stderr.log"
        return _ScriptSession(command, spec, handlers, self.docker, image, log)


def script_worker(config: Config, project: Project, data: Path) -> Worker:
    """Return the worker of the kind `python`."""
    return ScriptWorker(config.image, log_folder=data / "runs")
