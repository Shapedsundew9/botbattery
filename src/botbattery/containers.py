"""Docker: how the harness calls it, and the workers that run in containers."""

import contextlib
import os
import re
import subprocess
import time
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from botbattery.acp_worker import AcpSession, Timings
from botbattery.worker import Dialect, Handlers, TurnResult, WorkerError, WorkerSpec

LABEL = "botbattery.run=1"
RUN_LABEL = "botbattery.run-id"
RUN_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}")
_DOCKER_TIMEOUT = 60.0  # seconds for one short Docker command
_REMOVE_TRIES = 10
_VOLUME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")  # as `docker image inspect` says it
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


def image_id(docker: str, image: str) -> str | None:
    """Return the ID of a local image, None if docker does not tell it. Raises DockerError."""
    found = run_docker(docker, "image", "inspect", "--format", "{{.Id}}", image).strip()
    return found if _IMAGE_ID.fullmatch(found) else None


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
    """Say if a path could change the meaning of a `--mount` value."""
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
    variables: Mapping[str, str] = {},
    secret_names: Sequence[str] = (),
    mountinfo: Path = Path("/proc/self/mountinfo"),
    docker: str = "docker",
    network: str | None = None,
) -> list[str]:
    """Return the `docker run` command of one worker. Raises DockerError.

    The only mount is the run's clone. ``seconds`` ends the container from inside.
    ``variables`` are set to their values. ``secret_names`` are passed on by name: their
    values have to be in the environment of the `docker run` client. ``network`` None
    leaves Docker's default, which has one.
    """
    if not RUN_ID.fullmatch(run_id):
        raise DockerError(f"not a usable run ID: {run_id!r}")
    if not _VOLUME.fullmatch(volume) or not _IMAGE.fullmatch(image):
        raise DockerError(f"not a usable volume or image name: {volume!r}, {image!r}")
    if not agent_command or type(seconds) is not int or seconds <= 0:
        raise DockerError("a worker needs a command and a time limit")
    subpath = volume_subpath(clone, volume, mountinfo)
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
        *(("--network", network) if network is not None else ()),
        "--mount", f"type=volume,src={volume},dst=/work,volume-subpath={subpath}",
        "--workdir", "/work",
        *(arg for name, value in variables.items() for arg in ("--env", f"{name}={value}")),
        *(arg for name in secret_names for arg in ("--env", name)),
        image, "timeout", "--signal=KILL", str(seconds), *agent_command,
    ]


def _component(name: str) -> bool:
    """Say if the name is one part of a path, which stays in its folder."""
    return name not in ("", ".", "..") and not set("/\0") & set(name)


@dataclass(frozen=True)
class ConfigFolder:
    """The agent's own folder below the clone's `.git`, where it also writes its logs."""

    name: str  # one path component
    variable: str  # the environment variable that tells the agent
    files: Mapping[str, str]  # name: content; written before each start

    def __post_init__(self) -> None:
        for name in (self.name, *self.files):
            if not _component(name):
                raise WorkerError(f"not a usable name for the worker's settings: {name!r}")


def _write_settings(clone: Path, config: ConfigFolder) -> None:
    """Write the run's settings files into the clone, without following any link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    opened: list[int] = []
    try:
        opened.append(os.open(clone, flags))
        opened.append(os.open(".git", flags, dir_fd=opened[-1]))
        with contextlib.suppress(FileExistsError):
            os.mkdir(config.name, dir_fd=opened[-1])
        opened.append(os.open(config.name, flags, dir_fd=opened[-1]))
        create = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        for name, content in config.files.items():
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=opened[-1])  # a link goes, not its target
            fd = os.open(name, create, 0o644, dir_fd=opened[-1])
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(content)
    except OSError as error:
        raise WorkerError(f"cannot write the worker's settings file: {error}") from error
    finally:
        for fd in opened:
            os.close(fd)


class _ContainerSession:
    """An ACP session whose container is removed when it closes."""

    def __init__(
        self, session: AcpSession, run_id: str, docker: str, image: str | None
    ) -> None:
        self._session, self._run_id, self._docker = session, run_id, docker
        self.image = image  # the ID of the container's image, if docker told it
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
    """Run an ACP agent in a container on the run's clone, without any secret of its own."""

    def __init__(
        self,
        image: str,
        agent_command: Sequence[str],
        *,
        dialect: Dialect = Dialect(),
        config: ConfigFolder | None = None,
        volume: str = "botbattery",
        docker: str = "docker",
        mountinfo: Path = Path("/proc/self/mountinfo"),
        log_folder: Path | None = None,
        timings: Timings = Timings(),
    ) -> None:
        """``log_folder`` gets the stderr of each run, as `<run-id>.stderr.log`."""
        self.image, self.agent_command = image, list(agent_command)
        self.dialect, self.config = dialect, config
        self.volume, self.docker, self.mountinfo = volume, docker, mountinfo
        self.log_folder, self.timings = log_folder, timings

    def start(self, spec: WorkerSpec, handlers: Handlers) -> _ContainerSession:
        """Start the container and open a session. Raises WorkerError."""
        return self._start(spec, handlers, {})

    def _start(
        self,
        spec: WorkerSpec,
        handlers: Handlers,
        secrets: Mapping[str, str],
    ) -> _ContainerSession:
        """``secrets`` are variables of the agent: name and value."""
        config, variables = self.config, {}
        if config:
            variables = {config.variable: f"/work/.git/{config.name}"}
        try:
            command = worker_command(
                spec.run_id, spec.clone, self.image, self.agent_command,
                seconds=spec.limits.minutes * 60 + spec.idle_seconds, volume=self.volume,
                variables=variables, secret_names=list(secrets), mountinfo=self.mountinfo,
                docker=self.docker,
            )
            # `docker run` would try to pull a missing image from a public registry.
            image = image_id(self.docker, self.image)
        except (DockerError, OSError) as error:
            raise WorkerError(f"the worker cannot be started: {error}") from error
        if image:
            # By ID, or the name could be given to a new image after it was looked up.
            # `worker_command` puts the image before `timeout`, its signal and seconds.
            command[-len(self.agent_command) - 4] = image
        if config:
            _write_settings(spec.clone, config)
        log = self.log_folder and self.log_folder / f"{spec.run_id}.stderr.log"
        env = client_env() | dict(secrets)  # for this one client; no other command gets them
        try:
            session = AcpSession(
                command, env, spec, handlers,
                dialect=self.dialect, timings=self.timings, stderr_path=log,
                secrets=list(secrets.values()),
            )
        except BaseException:
            with contextlib.suppress(DockerError):
                stop(spec.run_id, docker=self.docker)
            raise
        return _ContainerSession(session, spec.run_id, self.docker, image)
