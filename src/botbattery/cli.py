"""The `botbattery` command: run a task or a phase, show the tasks or a phase, approve a phase,
cancel a task."""

import argparse
import contextlib
import importlib.metadata
import os
import signal
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from botbattery import containers
from botbattery.approve import (
    ApproveError,
    check_safe,
    checked_out_branch,
    describe,
    finished_phase,
    is_merged,
    merge_message,
    user_identity,
)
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
from botbattery.contract import TaskFile, load_task, parse_toml
from botbattery.engine import Engine, EngineError
from botbattery.phase import (
    FINAL,
    WAITING,
    PhaseError,
    PhaseFile,
    PhaseRunner,
    check_clean,
    check_task_path,
    check_unchanged,
    load_phase,
)
from botbattery.project import Project, load_project
from botbattery.quota import Reading, take_reading
from botbattery.recorder import redact
from botbattery.report import write_report
from botbattery.review import visible
from botbattery.store import (
    FINAL_STATES,
    HarnessRunning,
    Phase,
    PhaseState,
    State,
    Store,
    Task,
    UnknownPhase,
    UnknownTask,
    request_cancel,
)
from botbattery.worker import Worker
from botbattery.workspace import (
    WorkspaceError,
    check_branch_free,
    git,
    merge_commit,
    resolve_base,
)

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


def _known_phase(database: Path, phase_id: str) -> Phase | None:
    if not database.exists():
        return None
    with _open_store(database) as store:
        try:
            return store.phase(phase_id)
        except UnknownPhase:
            return None


def _retry_packages(store: Store, engine: Engine, phase_id: str) -> None:
    """Make the task of the phase that waits for a human ready again, if there is one."""
    stored = {task.id: task.state for task in store.tasks()}
    for task_id in store.phase_task_ids(phase_id):
        if stored.get(task_id) == State.WAITING_HUMAN:
            engine.retry(task_id)


def _phase_outcome(
    store: Store, repo: Path, data: Path, phase_id: str, secrets: Sequence[str]
) -> int:
    """Write the report, print how the phase stands and return the exit code."""
    report = write_report(store, repo, data, phase_id, secrets)
    phase = store.phase(phase_id)

    def say(line: str) -> None:
        _say(redact(clean_output(line), secrets))

    if phase.state == PhaseState.ACCEPTED:
        say(f"accepted: branch {phase.branch}, commit {phase.commit_id}")
        code = EXIT_ACCEPTED
    elif phase.state == PhaseState.REJECTED:
        say(f"rejected: {phase.reason}")
        say("for another attempt write a new phase with new IDs")
        code = EXIT_REFUSED
    else:
        say(f"{phase.state.replace('_', ' ')}: {phase.reason}")
        if phase.state == PhaseState.WAITING_APPROVAL:
            say("look at the work, then run the same command with --continue")
        else:
            say("look at the reason, then run the same command with --continue to try again")
        code = EXIT_HUMAN
    say(f"report: {report}")
    return code


def _phase(
    args: argparse.Namespace,
    secrets: list[str],
    config_path: Path,
    build_worker: Callable[[Config, Project, Path], Worker],
    build_check_runner: Callable[[Config, str], CheckRunner],
    stop_containers: Callable[[str], None],
    read_quota: Callable[[float, float], Reading],
    sleep: Callable[[float], None],
) -> int:
    repo = _repository()
    data = data_folder(repo)
    file = args.phase_file.parent.resolve() / args.phase_file.name
    if not file.is_relative_to(repo):
        raise PhaseError(f"the phase file {file} is not inside the repository {repo}")
    path = check_task_path(file.relative_to(repo).as_posix())
    try:
        content = file.read_bytes()
    except OSError as error:
        raise PhaseError(f"cannot read the phase file {path}: {error.strerror}") from error
    phase_id = parse_toml(PhaseFile, content, f"phase file {path}").id
    known = _known_phase(data / DATABASE, phase_id)
    if known is None:
        if args.continue_:
            raise PhaseError(f"phase {phase_id} has not been started: leave out --continue")
        base = resolve_base(repo)
        check_clean(repo)
        loaded = load_phase(repo, base, path)
        check_unchanged(repo, loaded)  # `git status` can be told not to look at a file
        for name in (phase_id, *(task.id for task in loaded.tasks)):
            check_branch_free(repo, f"botbattery/{name}")
    else:
        if path != known.path:
            raise PhaseError(f"phase {phase_id} was started from {known.path}: use that file")
        base = known.base_commit
        loaded = load_phase(repo, base, path)
        check_unchanged(repo, loaded)
        if known.state in FINAL or (known.state in WAITING and not args.continue_):
            if token := os.environ.get("BOTBATTERY_WORKER_TOKEN"):
                secrets.append(token)  # no worker is built that would name it
            with _open_store(data / DATABASE) as store:
                return _phase_outcome(store, repo, data, phase_id, secrets)
    # Before anything is created: bad settings or a worker that may not be used stop here.
    config = load_config(config_path)
    worker = build_worker(config, loaded.project, data)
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
        for task in loaded.tasks:
            if reason := engine.unrecovered.get(task.id):
                raise EngineError(f"the last run of {task.id} could not be recovered: {reason}")
        if known is None:
            store.create_phase(
                phase_id,
                title=loaded.file.title,
                path=path,
                base_commit=base,
                approval=loaded.project.approval,
                branch=f"botbattery/{phase_id}",
                task_ids=[task.id for task in loaded.tasks],
            )
        else:
            state = store.phase(phase_id).state
            if args.continue_ and state in WAITING:
                if state == PhaseState.WAITING_HUMAN:
                    # Before the phase moves: after a kill in between, the same command
                    # finds the phase still waiting.
                    _retry_packages(store, engine, phase_id)
                store.phase_transition(
                    phase_id, state, PhaseState.RUNNING, "continue asked for",
                    approve=state == PhaseState.WAITING_APPROVAL, continued=True,
                )
            elif state not in (*FINAL, *WAITING):
                store.count_start(phase_id)
        PhaseRunner(store, engine, phase_id, loaded, _say).run()
        return _phase_outcome(store, repo, data, phase_id, secrets)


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


def _finished(phase_id: str, secrets: list[str]) -> tuple[Path, Phase]:
    """Return the repository and its finished phase; add the token to ``secrets``."""
    if token := os.environ.get("BOTBATTERY_WORKER_TOKEN"):
        secrets.append(token)
    repo = _repository()
    database = data_folder(repo) / DATABASE
    if not database.exists():
        raise UnknownPhase(f"no phase {phase_id!r}")
    with Store.open_readonly(database) as store:
        return repo, finished_phase(store, phase_id)


def _print_phase(repo: Path, phase: Phase, secrets: Sequence[str]) -> None:
    # Not `_say`, which folds white space.
    print(redact(describe(repo, phase), secrets), end="", flush=True)


def _show(phase_id: str, secrets: list[str]) -> int:
    """Print what a finished phase would bring into the user's branch; change nothing."""
    repo, phase = _finished(phase_id, secrets)
    _print_phase(repo, phase, secrets)
    return EXIT_ACCEPTED


def _stdin_is_terminal() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def _approve(
    phase_id: str, secrets: list[str], ask: Callable[[str], str],
    is_terminal: Callable[[], bool],
) -> int:
    """Show a finished phase and merge it into the checked-out branch if the user says yes."""
    if not is_terminal():  # so that nobody approves by a pipe
        raise ApproveError("the input is not a terminal: run approve yourself in a terminal")
    repo, phase = _finished(phase_id, secrets)
    branch = checked_out_branch(repo)

    def line(text: str) -> str:
        return redact(visible(text), secrets)

    if is_merged(repo, phase.commit_id):
        print(line(f"phase {phase.id} is merged into {branch} already"), flush=True)
        return EXIT_ACCEPTED
    identity = user_identity(repo)  # before the user is asked for nothing
    head = resolve_base(repo)
    check_safe(repo, phase, branch, head)
    _print_phase(repo, phase, secrets)
    try:
        answer = ask(line(f"merge phase {phase.id} into {branch}? Only yes merges: "))
    except EOFError:
        print()  # ends the line of the question
        answer = ""
    if answer.strip() != "yes":
        print("not merged", flush=True)
        return EXIT_REFUSED
    try:  # the user may have read for an hour
        check_safe(repo, phase, branch, head)
    except (ApproveError, PhaseError, WorkspaceError) as error:
        raise ApproveError(
            f"nothing is merged, as things changed after the text was made: {error}"
        ) from error
    commit = merge_commit(repo, phase.commit_id, merge_message(phase), identity)
    print(line(f"merged into {branch}: commit {commit}"), flush=True)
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
    phase = commands.add_parser("phase", help="run the tasks of a phase file in order")
    phase.add_argument("phase_file", type=Path)
    phase.add_argument(
        "--continue", action="store_true", dest="continue_", help="go on with a phase that waits"
    )
    commands.add_parser("status", help="show all tasks of this repository")
    show = commands.add_parser("show", help="show the commits and the diff of a finished phase")
    show.add_argument("phase_id")
    approve = commands.add_parser("approve", help="merge a finished phase after you say yes")
    approve.add_argument("phase_id")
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
    ask: Callable[[str], str] = input,
    is_terminal: Callable[[], bool] = _stdin_is_terminal,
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
        if args.command == "show":
            return _show(args.phase_id, secrets)
        if args.command == "approve":
            return _approve(args.phase_id, secrets, ask, is_terminal)
        if args.command == "cancel":
            return _cancel(args.task_id)
        command = _phase if args.command == "phase" else _run
        return command(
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
