"""Run the checks of a contract on a tree, each in a new container without network."""

import contextlib
import os
import re
import selectors
import signal
import subprocess
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import IO, Protocol

from tools.harness.contract import Check, Contract
from tools.harness.workspace import Workspace

MAX_OUTPUT = 16 * 1024 * 1024  # bytes of output kept of one check
_TAIL = 64 * 1024  # of which the last bytes, when the output is longer
KILL_GRACE = 30.0  # seconds after the check's own limit until we kill the container
STOP_WAIT = 10.0  # seconds for the client to end after that
_DOCKER_TIMEOUT = 60.0  # seconds for one `docker kill`, `ps` or `rm`
_LABEL = "botbattery.run=1"
_RUN_LABEL = "botbattery.run-id"
_HOME = "/home/check"
_STARTED = b"botbattery-check-started"
# One line, so that no error message that quotes it holds the mark as a line of its own.
_SCRIPT = (
    "set -e; tar -x -f - -C /work; cd /work; "
    "find . -name __pycache__ -prune -exec rm -rf {} +; limit=$1; shift; "
    f'echo {_STARTED.decode()} >&2; exec timeout -k 5 "$limit" "$@"'
)
_RUN_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}")

_SUMMARY_LINES = 60
_SUMMARY_CHARS = 4000
_LAST_LINES = 30
_LINE_CHARS = 200
_ESCAPES = re.compile(
    r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\n]*(\x07|\x1b\\)?|[ -/]*[0-~])?"
)
_FAILURE = re.compile(r"error|fail|assert|exception|traceback|panic", re.IGNORECASE)


class CheckStatus(StrEnum):
    """How a check ended. ``ERROR``: it could not be run, never the worker's fault."""

    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    ERROR = "error"


@dataclass(frozen=True)
class CheckResult:
    """The outcome of one check."""

    name: str
    status: CheckStatus
    exit_code: int | None
    seconds: float
    summary: str
    output_path: Path
    attempts: int = 1


class CheckRunner(Protocol):
    """Something that can run one check on the files of a tar."""

    def run(self, check: Check, tree_tar: Path, output_path: Path) -> CheckResult:
        """Run ``check`` and write its output to ``output_path``."""
        ...


class DockerError(Exception):
    """A Docker command of the harness failed."""


def run_checks(
    runner: CheckRunner, workspace: Workspace, tree: str, contract: Contract, folder: Path
) -> list[CheckResult]:
    """Run all checks of the contract, in order, on ``tree``. Outputs go to ``folder``.

    A check that timed out is run once more.
    """
    folder.mkdir(parents=True, exist_ok=True)
    results = []
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        tar = Path(temp) / "tree.tar"
        with tar.open("wb") as out:
            workspace.export(tree, out)
        for number, check in enumerate(contract.checks, 1):
            output = folder / f"check-{number}.log"
            result = runner.run(check, tar, output)
            if result.status == CheckStatus.TIMED_OUT:
                result = replace(runner.run(check, tar, output), attempts=2)
            results.append(result)
    return results


def _client_env() -> dict[str, str]:
    """Return the environment of the Docker client: an allowlist.

    The client's configuration is not read, because it can add proxy variables, with
    their passwords, to every container.
    """
    env = {name: os.environ[name] for name in ("PATH", "DOCKER_HOST") if name in os.environ}
    return env | {"DOCKER_CONFIG": "/nonexistent"}


def _docker(docker: str, *args: str) -> str:
    """Run one short Docker command and return its output."""
    try:
        done = subprocess.run(
            [docker, *args], env=_client_env(), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=_DOCKER_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DockerError(f"docker {args[0]} could not be run: {error}") from error
    if done.returncode:
        message = _clean(done.stderr.decode(errors="replace")).strip()[:_LINE_CHARS]
        raise DockerError(f"docker {args[0]} failed: {message}")
    return done.stdout.decode(errors="replace")


def cleanup(run_id: str, *, docker: str = "docker") -> None:
    """Remove all containers of a run, running or not. Raises DockerError."""
    if not _RUN_ID.fullmatch(run_id):
        raise DockerError(f"not a usable run ID: {run_id!r}")
    found = _docker(
        docker, "ps", "--all", "--quiet",
        "--filter", f"label={_LABEL}", "--filter", f"label={_RUN_LABEL}={run_id}",
    ).split()
    if found:
        _docker(docker, "rm", "--force", *found)


class _Output:
    """Write a stream to a file, keeping its start and its end if it is too long."""

    def __init__(self, out: IO[bytes]) -> None:
        self.out = out
        self.written = 0
        self.tail = bytearray()
        self.cut = False
        self.first = bytearray()  # where the start mark is looked for

    def add(self, chunk: bytes) -> None:
        self.first += chunk[: _TAIL - len(self.first)]
        room = MAX_OUTPUT - _TAIL - self.written
        head = chunk[: max(room, 0)]
        self.out.write(head)
        self.written += len(head)
        self.tail += chunk[len(head):]
        if len(self.tail) > _TAIL:
            self.cut = True
            del self.tail[:-_TAIL]

    def finish(self) -> None:
        if self.cut:
            self.out.write(b"\n[... output cut ...]\n")
        self.out.write(self.tail)

    @property
    def started(self) -> bool:
        return b"\n" + _STARTED + b"\n" in b"\n" + self.first


def _pump(process: subprocess.Popen[bytes], output: _Output, deadline: float) -> bool:
    """Copy the client's output until it has ended. False if the deadline came first."""
    pipe = process.stdout
    with selectors.DefaultSelector() as selector:
        selector.register(pipe, selectors.EVENT_READ)
        while (left := deadline - time.monotonic()) > 0:
            if selector.select(min(left, 0.1)):
                chunk = os.read(pipe.fileno(), 65536)
                if not chunk:
                    break
                output.add(chunk)
            elif process.poll() is not None:
                return True  # ended, though something still holds the pipe
    try:
        process.wait(max(deadline - time.monotonic(), 0))
    except subprocess.TimeoutExpired:
        return False
    return True


def _clean(text: str) -> str:
    """Remove terminal escapes and control and invisible characters."""
    text = _ESCAPES.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return "".join(
        char for char in text
        if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf", "Zl", "Zp", "Cs")
    )


def _summarise(heading: str, output: str) -> str:
    """Return the heading, the lines that look like failures and the last lines."""
    lines = [line[:_LINE_CHARS] for line in _clean(output).split("\n") if line.strip()]
    lines = [line for line in lines if line != _STARTED.decode()]
    last = lines[-_LAST_LINES:]
    failures = [line for line in lines[:-_LAST_LINES] if _FAILURE.search(line)]
    kept = failures[: _SUMMARY_LINES - 1 - len(last)] + last
    while len("\n".join([heading, *kept])) > _SUMMARY_CHARS:
        del kept[0]
    return "\n".join([heading, *kept])


class ContainerCheckRunner:
    """Run each check in a new container that has no network, mounts or secrets."""

    def __init__(self, image: str, run_id: str, *, docker: str = "docker") -> None:
        """``run_id`` labels the containers; ``docker`` is the client to use."""
        if not _RUN_ID.fullmatch(run_id):
            raise DockerError(f"not a usable run ID: {run_id!r}")
        self.image, self.run_id, self.docker = image, run_id, docker

    def _command(self, check: Check, name: str) -> list[str]:
        env = [part for key, value in check.env.items() for part in ("--env", f"{key}={value}")]
        return [
            self.docker, "run", "--rm", "--init", "--interactive", "--pull", "never",
            "--name", name,
            "--label", _LABEL, "--label", f"{_RUN_LABEL}={self.run_id}",
            "--user", "1000:1000",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--network", "none", "--read-only", "--log-driver", "none",
            "--tmpfs", "/work:rw,exec,nosuid,nodev,mode=1777,size=1g",
            "--tmpfs", "/tmp:rw,exec,nosuid,nodev,mode=1777,size=512m",
            "--tmpfs", f"{_HOME}:rw,exec,nosuid,nodev,mode=1777,size=256m",
            "--memory", "2g", "--memory-swap", "2g", "--cpus", "2", "--pids-limit", "512",
            "--env", f"HOME={_HOME}",
            # Bytecode in the tree could hide a broken source. The script deletes it; this
            # keeps the check from writing more of it into the tree.
            "--env", "PYTHONPYCACHEPREFIX=/tmp/pycache", *env,
            "--entrypoint", "sh", self.image,
            "-c", _SCRIPT, "sh", str(check.timeout_seconds), *check.command,
        ]

    def run(self, check: Check, tree_tar: Path, output_path: Path) -> CheckResult:
        """Run one check. Its output goes to ``output_path``.

        If the Docker daemon is lost after the start mark, the result is ``failed`` and not
        ``error``, because the client's exit code cannot be told from the check's. It can
        never show as ``passed``: the client then does not exit with 0.
        """
        name = f"botbattery-check-{self.run_id}-{uuid.uuid4().hex[:12]}"
        begin = time.monotonic()

        def result(status: CheckStatus, code: int | None, text: str) -> CheckResult:
            seconds = time.monotonic() - begin
            return CheckResult(check.name, status, code, seconds, text, output_path)

        with output_path.open("wb") as out, tree_tar.open("rb") as tar:
            output = _Output(out)
            try:
                process = subprocess.Popen(
                    self._command(check, name), env=_client_env(), stdin=tar,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                )
            except (OSError, ValueError) as error:
                return result(CheckStatus.ERROR, None, f"Docker could not be started: {error}")
            finished = False
            try:
                finished = _pump(process, output, begin + check.timeout_seconds + KILL_GRACE)
                if not finished:
                    with contextlib.suppress(DockerError):
                        _docker(self.docker, "kill", name)
                    _pump(process, output, time.monotonic() + STOP_WAIT)
            finally:
                self._end(process, name, finished)
                output.finish()

        code = process.returncode
        text = output_path.read_bytes().decode(errors="replace")
        if not output.started:
            heading = f"Docker did not start the check (exit code {code})"
            return result(CheckStatus.ERROR, code, _summarise(heading, text))
        if not finished or (
            code in (124, 137) and time.monotonic() - begin >= check.timeout_seconds
        ):
            heading = f"timed out after {check.timeout_seconds} s"
            code = code if finished else None
            return result(CheckStatus.TIMED_OUT, code, _summarise(heading, text))
        if code < 0:
            heading = f"the Docker client was ended by signal {-code}"
            return result(CheckStatus.ERROR, None, _summarise(heading, text))
        heading = f"exit code {code}"
        if code == 127:
            heading += ": the command was not found in the image"
        elif code == 126:
            heading += ": the command cannot be executed"
        status = CheckStatus.PASSED if code == 0 else CheckStatus.FAILED
        return result(status, code, _summarise(heading, text))

    def _end(self, process: subprocess.Popen[bytes], name: str, finished: bool) -> None:
        """Leave no client process behind and, unless it finished, no container."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)  # SIGKILL: nothing can ignore it
        process.wait()
        process.stdout.close()
        if not finished:
            with contextlib.suppress(DockerError):
                _docker(self.docker, "rm", "--force", name)
