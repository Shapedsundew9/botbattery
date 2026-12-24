"""Docker: how the harness calls it, and the workers that run in containers."""

import contextlib
import json
import os
import re
import stat
import subprocess
import time
import unicodedata
from collections.abc import Sequence
from pathlib import Path

from tools.harness.acp_worker import AcpSession, Timings
from tools.harness.permissions import worker_settings_file
from tools.harness.worker import Handlers, TurnResult, WorkerError, WorkerSpec

LABEL = "botbattery.run=1"
RUN_LABEL = "botbattery.run-id"
RUN_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}")
TOKEN_FILE = Path("~/.config/botbattery/worker-token")
TOKEN_RISK = "the worker can read its own token"
_TOKEN_NAME = "CLAUDE_CODE_OAUTH_TOKEN"
_MAX_TOKEN_FILE = 4096
_DOCKER_TIMEOUT = 60.0  # seconds for one short Docker command
_REMOVE_TRIES = 10
_CONFIG_FOLDER = "botbattery-claude"  # below the clone's `.git`
# Seconds a container may live beyond the worker's time, for the checks between turns.
_LIFETIME_MARGIN = 3600
_VOLUME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}")
_ESCAPES = re.compile(
    r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\n]*(\x07|\x1b\\)?|[ -/]*[0-~])?"
)


class DockerError(Exception):
    """A Docker command of the harness failed."""


def clean_output(text: str) -> str:
    """Remove terminal escapes and control and invisible characters."""
    text = _ESCAPES.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return "".join(
        char for char in text
        if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf", "Zl", "Zp", "Cs")
    )


def client_env() -> dict[str, str]:
    """Return the environment of the Docker client: an allowlist.

    The client's configuration is not read, because it can add proxy variables, with
    their passwords, to every container.
    """
    env = {name: os.environ[name] for name in ("PATH", "DOCKER_HOST") if name in os.environ}
    return env | {"DOCKER_CONFIG": "/nonexistent"}


def run_docker(docker: str, *args: str) -> str:
    """Run one short Docker command and return its output. Raises DockerError."""
    try:
        done = subprocess.run(
            [docker, *args], env=client_env(), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=_DOCKER_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DockerError(f"docker {args[0]} could not be run: {error}") from error
    if done.returncode:
        message = clean_output(done.stderr.decode(errors="replace")).strip()[:200]
        raise DockerError(f"docker {args[0]} failed: {message}")
    return done.stdout.decode(errors="replace")


def stop(run_id: str, *, docker: str = "docker") -> None:
    """Remove all containers of a run, running or not. Raises DockerError."""
    if not RUN_ID.fullmatch(run_id):
        raise DockerError(f"not a usable run ID: {run_id!r}")

    def find() -> list[str]:
        return run_docker(
            docker, "ps", "--all", "--quiet",
            "--filter", f"label={LABEL}", "--filter", f"label={RUN_LABEL}={run_id}",
        ).split()

    found = find()
    for attempt in range(1, _REMOVE_TRIES + 1):
        if not found:
            return
        try:
            run_docker(docker, "rm", "--force", *found)
            return
        except DockerError:
            # A container started with `--rm` may be on its way out just now.
            time.sleep(0.2)
            found = find()
            if found and attempt == _REMOVE_TRIES:
                raise


def _unusable(text: str) -> bool:
    """Say if a path could change the meaning of a `--mount` or `--env-file` value."""
    return not text.isprintable() or bool(set(",\"'") & set(text))


def _unescape(field: str) -> str:
    """Decode a field of mountinfo, which writes spaces and the like as octal."""
    return re.sub(r"\\([0-7]{3})", lambda found: chr(int(found[1], 8)), field)


def volume_subpath(
    clone: Path, volume: str = "botbattery", mountinfo: Path = Path("/proc/self/mountinfo")
) -> str:
    """Return where ``clone`` lies inside the named volume. Raises DockerError.

    ``mountinfo`` says where the volume is mounted here. Only a real folder directly
    inside a `.botbattery/clones/` folder will do.
    """
    clone = Path(clone)
    if _unusable(str(clone)):
        raise DockerError(f"the clone's path has unusable characters: {str(clone)!r}")
    if clone.parent.name != "clones" or clone.parent.parent.name != ".botbattery":
        raise DockerError(f"not the clone of a run: {clone}")
    if not clone.is_absolute() or clone.is_symlink() or clone.resolve() != clone:
        raise DockerError(f"the clone is or lies behind a link: {clone}")
    if not clone.is_dir():
        raise DockerError(f"there is no clone folder: {clone}")
    best: tuple[Path, str] | None = None
    for line in mountinfo.read_text().splitlines():
        fields = line.split()
        point = Path(_unescape(fields[4]))
        # The deepest mount holds the clone, and of two on one point the later one.
        if clone.is_relative_to(point) and (
            best is None or len(point.parts) >= len(best[0].parts)
        ):
            best = (point, _unescape(fields[3]))
    pattern = rf".*/volumes/{re.escape(volume)}/_data(/.*)?"
    found = re.fullmatch(pattern, best[1]) if best else None
    if found is None:
        raise DockerError(f"the clone is not in the volume {volume}: {clone}")
    inside = Path((found[1] or "/").lstrip("/")) / clone.relative_to(best[0])
    if _unusable(str(inside)) or ".." in inside.parts:
        raise DockerError(f"unusable path in the volume: {str(inside)!r}")
    return inside.as_posix()


def worker_command(
    run_id: str,
    clone: Path,
    image: str,
    agent_command: Sequence[str],
    *,
    seconds: int,
    volume: str = "botbattery",
    token_file: Path | None = None,
    mountinfo: Path = Path("/proc/self/mountinfo"),
    docker: str = "docker",
) -> list[str]:
    """Return the `docker run` command of one worker. Raises DockerError.

    The only mount is the run's clone. ``seconds`` ends the container from inside.
    """
    if not RUN_ID.fullmatch(run_id):
        raise DockerError(f"not a usable run ID: {run_id!r}")
    if not _VOLUME.fullmatch(volume) or not _IMAGE.fullmatch(image):
        raise DockerError(f"not a usable volume or image name: {volume!r}, {image!r}")
    if not agent_command or type(seconds) is not int or seconds <= 0:
        raise DockerError("a worker needs a command and a time limit")
    subpath = volume_subpath(clone, volume, mountinfo)
    env_file = []
    if token_file is not None:
        if not Path(token_file).is_absolute() or _unusable(str(token_file)):
            raise DockerError("unusable path of the token file")
        env_file = ["--env-file", str(token_file)]
    return [
        docker, "run", "--rm", "--init", "--interactive",
        "--name", f"botbattery-worker-{run_id}",
        "--label", LABEL, "--label", f"{RUN_LABEL}={run_id}",
        "--user", "1000:1000",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "2g", "--memory-swap", "2g",
        "--pids-limit", "512",
        "--cpus", "2",
        "--read-only",
        "--log-driver", "none",  # or a flooding worker fills the host's disk
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
        "--tmpfs", "/home/worker:rw,nosuid,nodev,size=256m,mode=0700,uid=1000,gid=1000",
        "--mount", f"type=volume,src={volume},dst=/work,volume-subpath={subpath}",
        "--workdir", "/work",
        "--env", f"CLAUDE_CONFIG_DIR=/work/.git/{_CONFIG_FOLDER}",
        *env_file,
        image, "timeout", "--signal=KILL", str(seconds), *agent_command,
    ]


def _write_settings(clone: Path) -> None:
    """Write the run's settings file into the clone, without following any link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    opened: list[int] = []
    try:
        opened.append(os.open(clone, flags))
        opened.append(os.open(".git", flags, dir_fd=opened[-1]))
        with contextlib.suppress(FileExistsError):
            os.mkdir(_CONFIG_FOLDER, dir_fd=opened[-1])
        opened.append(os.open(_CONFIG_FOLDER, flags, dir_fd=opened[-1]))
        with contextlib.suppress(FileNotFoundError):
            os.unlink("settings.json", dir_fd=opened[-1])  # a link goes, not its target
        create = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open("settings.json", create, 0o644, dir_fd=opened[-1])
        with os.fdopen(fd, "w") as out:
            json.dump(worker_settings_file(), out)
    except OSError as error:
        raise WorkerError(f"cannot write the worker's settings file: {error}") from error
    finally:
        for fd in opened:
            os.close(fd)


class _ContainerSession:
    """An ACP session whose container is removed when it closes."""

    def __init__(self, session: AcpSession, run_id: str, docker: str) -> None:
        self._session, self._run_id, self._docker = session, run_id, docker
        self._removed = False

    def prompt(
        self, text: str, *, seconds: float, turns: int, tokens: int | None = None
    ) -> TurnResult:
        return self._session.prompt(text, seconds=seconds, turns=turns, tokens=tokens)

    def close(self) -> None:
        self._session.close()
        if not self._removed:
            stop(self._run_id, docker=self._docker)
            self._removed = True


class ContainerWorker:
    """Run an ACP agent in a container on the run's clone, without any token."""

    def __init__(
        self,
        image: str,
        agent_command: Sequence[str],
        *,
        volume: str = "botbattery",
        docker: str = "docker",
        mountinfo: Path = Path("/proc/self/mountinfo"),
        log_folder: Path | None = None,
        timings: Timings = Timings(),
    ) -> None:
        """``log_folder`` gets the stderr of each run, as `<run-id>.stderr.log`."""
        self.image, self.agent_command = image, list(agent_command)
        self.volume, self.docker, self.mountinfo = volume, docker, mountinfo
        self.log_folder, self.timings = log_folder, timings

    def start(self, spec: WorkerSpec, handlers: Handlers) -> _ContainerSession:
        """Start the container and open a session. Raises WorkerError."""
        return self._start(spec, handlers, None, [])

    def _start(
        self,
        spec: WorkerSpec,
        handlers: Handlers,
        token_file: Path | None,
        secrets: list[str],
    ) -> _ContainerSession:
        try:
            command = worker_command(
                spec.run_id, spec.clone, self.image, self.agent_command,
                seconds=spec.limits.minutes * 60 + _LIFETIME_MARGIN, volume=self.volume,
                token_file=token_file, mountinfo=self.mountinfo, docker=self.docker,
            )
            # `docker run` would try to pull a missing image from a public registry.
            run_docker(self.docker, "image", "inspect", "--format", "{{.Id}}", self.image)
        except (DockerError, OSError) as error:
            raise WorkerError(f"the worker cannot be started: {error}") from error
        _write_settings(spec.clone)
        log = self.log_folder and self.log_folder / f"{spec.run_id}.stderr.log"
        try:
            session = AcpSession(
                command, client_env(), spec, handlers,
                timings=self.timings, stderr_path=log, secrets=secrets,
            )
        except BaseException:
            with contextlib.suppress(DockerError):
                stop(spec.run_id, docker=self.docker)
            raise
        return _ContainerSession(session, spec.run_id, self.docker)


class ClaudeContainerWorker(ContainerWorker):
    """Run Claude Code in a container, with the worker token."""

    def __init__(
        self,
        image: str,
        *,
        accept_token_risk: str | None = None,
        token_file: Path = TOKEN_FILE,
        volume: str = "botbattery",
        docker: str = "docker",
        mountinfo: Path = Path("/proc/self/mountinfo"),
        log_folder: Path | None = None,
        timings: Timings = Timings(),
    ) -> None:
        """``accept_token_risk`` must be `TOKEN_RISK`, from the user's configuration."""
        super().__init__(
            image, ["claude-agent-acp"], volume=volume, docker=docker,
            mountinfo=mountinfo, log_folder=log_folder, timings=timings,
        )
        self.accept_token_risk = accept_token_risk
        self.token_file = Path(token_file).expanduser()

    def secrets(self) -> list[str]:
        """Return the token, to give to the `Recorder` as a secret. Raises WorkerError."""
        if self.accept_token_risk != TOKEN_RISK:
            raise WorkerError(
                f"a Claude worker needs the accepted risk, exactly this text: {TOKEN_RISK!r}"
            )
        path = self.token_file
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise WorkerError(f"the token file is not a regular file: {path}")
                if stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
                    raise WorkerError(f"the token file must be ours and have mode 0600: {path}")
                content = file.read(_MAX_TOKEN_FILE)
        except OSError as error:
            raise WorkerError(f"cannot read the token file {path}: {error.strerror}") from error
        lines = content.decode("ascii", "replace").strip().split("\n")
        name, _, value = lines[0].partition("=")
        if len(lines) != 1 or name != _TOKEN_NAME or not value.strip():
            raise WorkerError(f"the token file must hold one {_TOKEN_NAME}=... line: {path}")
        return [value]

    def start(self, spec: WorkerSpec, handlers: Handlers) -> _ContainerSession:
        """Start Claude Code. Raises WorkerError, first of all without the accepted risk."""
        secrets = self.secrets()
        return self._start(spec, handlers, self.token_file, secrets)
