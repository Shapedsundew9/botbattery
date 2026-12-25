"""The `botbattery` command: run a task, show the tasks, cancel one."""

import argparse
import contextlib
import importlib.metadata
import signal
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from botbattery import containers
from botbattery.checks import CheckRunner, ContainerCheckRunner
from botbattery.config import (
    CONFIG_PATH,
    DATABASE,
    Config,
    ConfigError,
    data_folder,
    load_config,
)
from botbattery.containers import TOKEN_RISK, ClaudeContainerWorker, clean_output
from botbattery.contract import TaskFile, load_task
from botbattery.engine import Engine, EngineError
from botbattery.project import Project, load_project
from botbattery.quota import Reading, take_reading
from botbattery.recorder import redact
from botbattery.store import (
    FINAL_STATES,
    HarnessRunning,
    State,
    Store,
    Task,
    UnknownTask,
    request_cancel,
)
from botbattery.worker import Worker
from botbattery.workspace import git, resolve_base

EXIT_ACCEPTED = 0
EXIT_REFUSED = 1  # rejected, cancelled or interrupted
EXIT_ERROR = 2
EXIT_HUMAN = 3
EXIT_RUNNING = 4
EXIT_SIGNAL = 130
LOCK_WAIT = 2.0  # seconds: the children of a killed harness hold its lock for a moment
DISTRIBUTION = "botbattery"  # the name of the distribution in pyproject.toml


class _VersionAction(argparse.Action):
    """Print the installed version and exit; the lookup happens only when the option is given."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, help=None):
        super().__init__(
            option_strings=option_strings, dest=dest, nargs=0, default=argparse.SUPPRESS,
            help=help,
        )

    def __call__(self, parser, namespace, values, option_string=None):
        try:
            version = importlib.metadata.version(DISTRIBUTION)
        except importlib.metadata.PackageNotFoundError:
            parser.exit(2, f"botbattery: the package {DISTRIBUTION} is not installed\n")
        print(f"botbattery {version}", flush=True)
        parser.exit()


def claude_worker(config: Config, project: Project, data: Path) -> Worker:
    """Return the only worker the command builds, if the project accepts its risk."""
    if project.accept_token_risk != TOKEN_RISK:
        raise ConfigError(
            "no Claude worker without the accepted risk (question Q-5 in "
            "docs/vision/phase1-decisions.md): the worker can read its own token and, with "
            f'an open network, send it away. To accept, set accept_token_risk = "{TOKEN_RISK}" '
            "in .harness/project.toml and commit it"
        )
    return ClaudeContainerWorker(
        config.image, accept_token_risk=project.accept_token_risk,
        log_folder=data / "runs",
    )


def container_check_runner(config: Config, run_id: str) -> CheckRunner:
    """Return the check runner of one run."""
    return ContainerCheckRunner(config.image, run_id)


def _say(line: str) -> None:
    """Print one line without control characters, as parts of it come from workers."""
    print(" ".join(clean_output(line).split()), flush=True)


def _repository() -> Path:
    return Path(git(Path.cwd(), "rev-parse", "--show-toplevel").decode().removesuffix("\n"))


def _add_task(store: Store, repo: Path, asked: TaskFile) -> Task:
    """Add the task, or return the same one if it is there."""
    base = asked.base
    if base is None:  # HEAD may have moved since the task was added
        with contextlib.suppress(UnknownTask):
            base = store.task(asked.id).base_commit
    return store.add_task(
        asked.id,
        title=asked.title,
        base_commit=resolve_base(repo, base),
        contract=asked.contract,
        prompt=asked.prompt,
        branch=f"botbattery/{asked.id}",
        limits=asked.limits.model_dump(exclude_none=True),
    )


def _open_store(database: Path) -> Store:
    """Open the store, waiting up to `LOCK_WAIT` for its lock."""
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            return Store.open(database)
        except HarnessRunning:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _outcome(store: Store, repo: Path, task_id: str) -> int:
    """Print how the task stands and return the exit code."""
    task = store.task(task_id)
    reason = events[-1].reason if (events := store.events(task_id)) else ""
    if task.state == State.ACCEPTED:
        commit = git(repo, "for-each-ref", "--format=%(objectname)", f"refs/heads/{task.branch}")
        _say(f"accepted: branch {task.branch}, commit {commit.decode().strip() or '(gone)'}")
        return EXIT_ACCEPTED
    if task.state == State.WAITING_HUMAN:
        _say(f"waiting for a human: {reason}")
        _say("look at the reason, then use run with --retry")
        return EXIT_HUMAN
    if task.state == State.READY:
        _say(f"interrupted: {reason}")
        _say("run the same command to try again")
        return EXIT_REFUSED
    _say(f"{task.state}: {reason}")
    return EXIT_REFUSED


def _not_run_again(store: Store, repo: Path, task_id: str) -> int:
    """Print the outcome of a final task and that it stays as it is; return the exit code."""
    code = _outcome(store, repo, task_id)
    _say(
        f"task {task_id} is {store.task(task_id).state} and is not run again; "
        "for another attempt give it a new id"
    )
    return code


@contextlib.contextmanager
def _sigterm_as_interrupt() -> Iterator[None]:
    def interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    before = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)


def _run(
    args: argparse.Namespace,
    secrets: list[str],
    config_path: Path,
    build_worker: Callable[[Config, Project, Path], Worker],
    build_check_runner: Callable[[Config, str], CheckRunner],
    stop_containers: Callable[[str], None],
    read_quota: Callable[[float, float], Reading],
    sleep: Callable[[float], None],
) -> int:
    config = load_config(config_path)
    asked = load_task(args.task_file)
    repo = _repository()
    data = data_folder(repo)
    base = asked.base
    if (data / DATABASE).exists():
        with _open_store(data / DATABASE) as store:
            stored = None
            with contextlib.suppress(UnknownTask):
                stored = store.task(asked.id)
            if stored and stored.state in FINAL_STATES:  # needs no settings and no worker
                _add_task(store, repo, asked)  # other content under this ID is an error
                return _not_run_again(store, repo, asked.id)
        if base is None and stored:
            base = stored.base_commit
    # Before anything is created: bad settings or a worker that may not be used stop here.
    project = load_project(repo, resolve_base(repo, base))
    worker = build_worker(config, project, data)
    if hasattr(worker, "secrets"):
        secrets += worker.secrets()
    data.mkdir(exist_ok=True)
    with _open_store(data / DATABASE) as store, _sigterm_as_interrupt():
        engine = Engine(
            store, repo, data, worker, partial(build_check_runner, config),
            stop_containers=stop_containers, read_quota=read_quota, sleep=sleep,
            secrets=secrets, report=_say,
        )
        for line in engine.recover():
            _say(f"recovery: {line}")
        if reason := engine.unrecovered.get(asked.id):
            raise EngineError(f"the last run of {asked.id} could not be recovered: {reason}")
        task = _add_task(store, repo, asked)
        if task.state in FINAL_STATES:
            return _not_run_again(store, repo, task.id)
        if task.state == State.WAITING_HUMAN:
            if not args.retry:
                return _outcome(store, repo, task.id)
            engine.retry(task.id)
        engine.run_task(task.id)
        return _outcome(store, repo, task.id)


def _age(created_at: str) -> str:
    seconds = int((datetime.now(UTC) - datetime.fromisoformat(created_at)).total_seconds())
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{max(seconds, 0)}s"


def _status() -> int:
    database = data_folder(_repository()) / DATABASE
    if not database.exists():
        _say("no tasks")
        return EXIT_ACCEPTED
    with Store.open_readonly(database) as store:
        _say("ID STATE RUNS TURNS TOKENS AGE REASON")
        for task in store.tasks():
            runs = store.runs(task.id)
            tokens = sum(store.usage_totals(run.id).total for run in runs)
            events = store.events(task.id)
            _say(
                f"{task.id} {task.state} {len(runs)} {sum(run.turns for run in runs)} "
                f"{tokens} {_age(task.created_at)} {events[-1].reason if events else ''}"
            )
    return EXIT_ACCEPTED


def _cancel(task_id: str) -> int:
    database = data_folder(_repository()) / DATABASE
    if not database.exists():
        raise UnknownTask(f"no task {task_id!r}")
    try:
        store = Store.open(database)
    except HarnessRunning:
        with Store.open_readonly(database) as reader:
            state = reader.task(task_id).state
        if state == State.COMMITTING:
            _say(f"{task_id} is committing: it is too late to cancel, the request is ignored")
        elif request_cancel(database, task_id):
            _say(f"cancel of {task_id} requested; the running harness will act on it")
        else:
            _say(f"{task_id} is {state}: nothing to cancel")
        return EXIT_ACCEPTED
    with store:
        state = store.task(task_id).state
        if state in (State.READY, State.WAITING_HUMAN, State.WAITING_QUOTA):
            store.transition(task_id, state, State.CANCELLED, "cancelled by the user")
            _say(f"{task_id} is cancelled")
        elif state == State.COMMITTING:
            _say(f"{task_id} is committing: it is too late to cancel, the next run finishes it")
        elif request_cancel(database, task_id):
            _say(f"cancel of {task_id} requested; the next run acts on it")
        else:
            _say(f"{task_id} is {state}: nothing to cancel")
    return EXIT_ACCEPTED


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="botbattery", description="Give one coding task to one AI worker."
    )
    parser.add_argument("--version", action=_VersionAction, help="show the version and exit")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the task of a task file")
    run.add_argument("task_file", type=Path)
    run.add_argument("--retry", action="store_true", help="retry a task that waits for a human")
    commands.add_parser("status", help="show all tasks of this repository")
    cancel = commands.add_parser("cancel", help="cancel a task")
    cancel.add_argument("task_id")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    build_worker: Callable[[Config, Project, Path], Worker] = claude_worker,
    build_check_runner: Callable[[Config, str], CheckRunner] = container_check_runner,
    stop_containers: Callable[[str], None] = containers.stop,
    config_path: Path = CONFIG_PATH,
    read_quota: Callable[[float, float], Reading] = take_reading,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the command and return its exit code.

    The keyword arguments are for tests and demonstrations: no option of the command
    reaches them.
    """
    try:
        args = _parser().parse_args(argv)
    except SystemExit as error:
        return error.code
    secrets: list[str] = []
    try:
        if args.command == "status":
            return _status()
        if args.command == "cancel":
            return _cancel(args.task_id)
        return _run(
            args, secrets, config_path, build_worker, build_check_runner, stop_containers,
            read_quota, sleep,
        )
    except KeyboardInterrupt:
        code, message = EXIT_SIGNAL, "stopped; the next run recovers"
    except HarnessRunning as error:
        code, message = EXIT_RUNNING, str(error)
    except Exception as error:  # one line, never a traceback
        code, message = EXIT_ERROR, str(error) or type(error).__name__
    message = " ".join(clean_output(redact(message, secrets)).split())
    print(f"botbattery: {message}", file=sys.stderr)
    return code
