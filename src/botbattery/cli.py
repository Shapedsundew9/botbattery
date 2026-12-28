"""The `botbattery` command: run a task or a phase, show the tasks or a phase, approve a phase,
cancel a task, import token use into the ledger,
explain what it says, run a task again with another model and compare tasks."""

import argparse
import contextlib
import importlib.metadata
import itertools
import json
import os
import re
import signal
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from botbattery import compare, containers, explain, ledger
from botbattery.adapters import known, registry
from botbattery.adapters.registry import KINDS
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
from botbattery.containers import clean_output
from botbattery.contract import TaskFile, load_task, parse_toml
from botbattery.engine import Built, Engine, EngineError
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
from botbattery.recorder import redact
from botbattery.report import write_report
from botbattery.review import visible
from botbattery.store import (
    FINAL_STATES,
    HarnessRunning,
    Phase,
    PhaseState,
    Role,
    Source,
    State,
    Store,
    Task,
    TaskConflict,
    UnknownPhase,
    UnknownTask,
    request_cancel,
)
from botbattery.version import DISTRIBUTION, code_version
from botbattery.worker import Kind
from botbattery.workspace import (
    BranchTaken,
    WorkspaceError,
    check_branch_free,
    git,
    merge_commit,
    resolve_base,
)

MAX_TASK_ID = 40  # as in a task file
EXIT_ACCEPTED = 0
EXIT_REFUSED = 1  # rejected, cancelled or interrupted
EXIT_ERROR = 2
EXIT_HUMAN = 3
EXIT_RUNNING = 4
EXIT_SIGNAL = 130
LOCK_WAIT = 2.0  # seconds: the children of a killed harness hold its lock for a moment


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


def _build_workers(
    config: Config,
    projects: Sequence[Project],
    data: Path,
    kinds: Mapping[str, Kind],
    secrets: list[str],
) -> dict[str, Built]:
    """Build the worker of each kind that fills a role; add its secrets to ``secrets``.

    ``projects`` is the project as each task to be run sees it (`Project.for_task`).
    """
    # All workers, so that a wrong kind does not show only on the day it is used.
    for name, worker in projects[0].declared().items():
        if worker.kind not in kinds:
            known = ", ".join(sorted(kinds))
            raise ConfigError(f"workers.{name}: unknown kind {worker.kind!r}, known are: {known}")
    for name, worker in projects[0].declared().items():
        if kinds[worker.kind].runs_scripts != (worker.script is not None):
            needs = "a script, not a model" if worker.script is None else "a model, not a script"
            raise ConfigError(f"workers.{name}: the kind {worker.kind!r} needs {needs}")
    built = {}
    needed: dict[str, Project] = {}  # kind: the project of the first task that needs it
    for project in projects:
        for kind in project.kinds():
            needed.setdefault(kind, project)
    for kind, project in needed.items():
        worker = kinds[kind].build(config, project, data)
        if hasattr(worker, "secrets"):
            secrets += worker.secrets()
        built[kind] = Built(worker, kinds[kind].read_quota, kinds[kind].decide)
    return built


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
        worker=asked.worker,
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
        if task.rerun_of:  # `run --retry` needs a task file, which a re-run has not
            _say("look at the reason; the same command starts a new re-run")
        else:
            _say("look at the reason, then use run with --retry")
        return EXIT_HUMAN
    if task.state == State.READY:
        _say(f"interrupted: {reason}")
        _say("the same command goes on" if task.rerun_of else "run the same command to try again")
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


@contextlib.contextmanager
def _harness(
    config: Config,
    project: Project,
    repo: Path,
    data: Path,
    secrets: list[str],
    kinds: Mapping[str, Kind],
    build_check_runner: Callable[[Config, str], CheckRunner],
    stop_containers: Callable[[str], None],
    sleep: Callable[[float], None],
    version: str,
) -> Iterator[tuple[Store, Engine]]:
    """Build the workers, open the store and yield it with an engine that has recovered."""
    # Before anything is created: bad settings or a worker that may not be used stop here.
    workers = _build_workers(config, [project], data, kinds, secrets)
    data.mkdir(exist_ok=True)
    with _open_store(data / DATABASE) as store, _sigterm_as_interrupt():
        engine = Engine(
            store, repo, data, workers, partial(build_check_runner, config),
            stop_containers=stop_containers, sleep=sleep, secrets=secrets, report=_say,
            log_parts={name: kind.log_parts for name, kind in kinds.items()},
            version=version,
        )
        for line in engine.recover():
            _say(f"recovery: {line}")
        yield store, engine


def _require_recovered(engine: Engine, task_id: str) -> None:
    if reason := engine.unrecovered.get(task_id):
        raise EngineError(f"the last run of {task_id} could not be recovered: {reason}")


def _run(
    args: argparse.Namespace,
    secrets: list[str],
    config_path: Path,
    kinds: Mapping[str, Kind],
    build_check_runner: Callable[[Config, str], CheckRunner],
    stop_containers: Callable[[str], None],
    sleep: Callable[[float], None],
) -> int:
    version = code_version()  # now: later the files may be others than the code that runs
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
    project = load_project(repo, resolve_base(repo, base)).for_task(asked.worker)
    with _harness(
        config, project, repo, data, secrets, kinds, build_check_runner,
        stop_containers, sleep, version,
    ) as (store, engine):
        _require_recovered(engine, asked.id)
        task = _add_task(store, repo, asked)
        if task.state in FINAL_STATES:
            return _not_run_again(store, repo, task.id)
        if task.state == State.WAITING_HUMAN:
            if not args.retry:
                return _outcome(store, repo, task.id)
            engine.retry(task.id)
        engine.run_task(task.id)
        return _outcome(store, repo, task.id)


def _rerunnable(store: Store, repo: Path, task_id: str) -> Task:
    """Return the task, if it may be run again."""
    task = store.task(task_id)
    if task.rerun_of:
        raise EngineError(f"{task_id} is a re-run: run {task.rerun_of} again instead")
    if task.state not in (*FINAL_STATES, State.WAITING_HUMAN):
        raise EngineError(
            f"{task_id} is {task.state}: only a task that has ended can be run again"
        )
    try:
        resolve_base(repo, task.base_commit)
    except WorkspaceError as error:
        raise EngineError(
            f"the base commit {task.base_commit} of {task_id} is not in this repository"
        ) from error
    return task


def _open_rerun(store: Store, task_id: str, coder: str) -> Task | None:
    """Return the re-run of the task with this coder that has not ended, or None."""
    for other in store.tasks():
        if (
            other.rerun_of == task_id
            and other.coder_model == coder
            and other.state not in (*FINAL_STATES, State.WAITING_HUMAN)
        ):
            return other
    return None


def _new_rerun(store: Store, repo: Path, task: Task, coder: str) -> Task:
    """Add a re-run under the first number whose ID and branch are free."""
    # A branch `botbattery` would take every number. No branch has the name asked for
    # here, so only that one can stop it.
    check_branch_free(repo, "botbattery/.none")
    known = {other.id for other in store.tasks()}
    for number in itertools.count(1):
        new_id = f"{task.id}-rerun-{number}"
        if len(new_id) > MAX_TASK_ID:
            raise EngineError(f"the ID {new_id} is longer than {MAX_TASK_ID} characters")
        if new_id in known:
            continue
        branch = f"botbattery/{new_id}"
        try:
            check_branch_free(repo, branch)
            return store.add_task(  # refuses the ID of a phase or of a package of one
                new_id, title=task.title, base_commit=task.base_commit,
                contract=task.contract, prompt=task.prompt, branch=branch,
                limits=task.limits, rerun_of=task.id, coder_model=coder,
                worker=task.worker,
            )
        except (BranchTaken, TaskConflict):
            continue


def _rerun(
    args: argparse.Namespace,
    secrets: list[str],
    config_path: Path,
    kinds: Mapping[str, Kind],
    build_check_runner: Callable[[Config, str], CheckRunner],
    stop_containers: Callable[[str], None],
    sleep: Callable[[float], None],
) -> int:
    version = code_version()  # now: later the files may be others than the code that runs
    repo = _repository()
    data = data_folder(repo)
    if not (data / DATABASE).exists():
        raise UnknownTask(f"no task {args.task_id!r}")
    with _open_store(data / DATABASE) as store:
        task = _rerunnable(store, repo, args.task_id)
    config = load_config(config_path)
    project = load_project(repo, task.base_commit).for_task(task.worker)
    if project.worker(Role.CODER).script is not None:
        raise EngineError(f"{task.id} is done by a script, which has no model to change")
    with _harness(
        config, project, repo, data, secrets, kinds, build_check_runner,
        stop_containers, sleep, version,
    ) as (store, engine):
        rerun = _open_rerun(store, task.id, args.coder)
        if rerun:
            _require_recovered(engine, rerun.id)
        else:
            rerun = _new_rerun(store, repo, task, args.coder)
        reviewer = project.worker(Role.REVIEWER).model
        _say(f"rerun {rerun.id}: coder {args.coder}, reviewer {reviewer}")
        engine.run_task(rerun.id)
        return _outcome(store, repo, rerun.id)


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
            say("look at the reason, and at the findings and the saved work in the report")
            say("then run the same command with --continue: a refused package starts anew")
        code = EXIT_HUMAN
    say(f"report: {report}")
    return code


def _phase(
    args: argparse.Namespace,
    secrets: list[str],
    config_path: Path,
    kinds: Mapping[str, Kind],
    build_check_runner: Callable[[Config, str], CheckRunner],
    stop_containers: Callable[[str], None],
    sleep: Callable[[float], None],
) -> int:
    version = code_version()  # now: later the files may be others than the code that runs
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
    workers = _build_workers(
        config, [loaded.project.for_task(task.worker) for task in loaded.tasks],
        data, kinds, secrets,
    )
    data.mkdir(exist_ok=True)
    with _open_store(data / DATABASE) as store, _sigterm_as_interrupt():
        engine = Engine(
            store, repo, data, workers, partial(build_check_runner, config),
            stop_containers=stop_containers, sleep=sleep, secrets=secrets, report=_say,
            log_parts={name: kind.log_parts for name, kind in kinds.items()},
            version=version,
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
            others = [run for run in runs if run.script is None]
            tokens = sum(store.usage_totals(run.id).total for run in others)
            if runs and not others:
                tokens = "none"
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


def _figures(requests: Sequence) -> str:
    cost = sum(request.cost or 0.0 for request in requests)
    return f"{len(requests)} requests, ${cost:.2f}"


def _say_tally(tally: ledger.Tally) -> None:
    if tally.unreadable:
        _say(f"unreadable lines: {tally.unreadable}")
    if tally.left_out:
        _say(f"requests left out: {tally.left_out}")
    for model, count in sorted(tally.unpriced.items()):
        _say(f"no price for {model}: {count} requests")


def _time_option(option: str, text: str | None, default: str | None) -> str | None:
    if text is None:
        return default
    time_ = ledger.format_time(ledger.parse_time(text))
    if time_ is None:
        raise ValueError(f"{option} is not an ISO-8601 time: {text!r}")
    return time_


def _tracked(repo: Path) -> set[str]:
    """Return the paths that Git tracks; a name that is not UTF-8 cannot be stored."""
    tracked = set()
    for name in git(repo, "ls-files", "-z").split(b"\0"):
        with contextlib.suppress(UnicodeDecodeError):
            tracked.add(name.decode())
    tracked.discard("")
    return tracked


def _import(args: argparse.Namespace, kinds: Mapping[str, Kind]) -> int:
    if args.runs == (args.session is not None):
        raise ValueError("give either a session or --runs")
    if args.runs:
        if args.package is not None or args.since is not None or args.until is not None:
            raise ValueError("--runs takes no --package, --since or --until")
        return _import_runs(kinds)
    if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", args.session):
        raise ValueError(f"not a session ID: {args.session!r}")
    if not args.package:
        raise ValueError("a session needs --package")
    for name in args.package:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", name):
            raise ValueError(f"not a package name: {name!r}")
    since = _time_option("--since", args.since, ledger.OPEN_START)
    until = _time_option("--until", args.until, ledger.OPEN_END)
    if since >= until:
        raise ValueError("--since must be before --until")
    return _import_session(args.session, since, until, list(dict.fromkeys(args.package)))


def _import_session(session: str, since: str, until: str, packages: list[str]) -> int:
    repo = _repository()
    reader = registry.LEAD
    folder = reader.folder(str(repo))
    main_log, subagent_logs = reader.logs(folder, session)
    if main_log is None and not subagent_logs:
        raise ledger.LogError(f"no session {session} in {folder}")
    data = data_folder(repo)
    database = data / DATABASE
    tally = ledger.Tally()
    tracked = _tracked(repo)

    def read_logs(main_requests: Sequence = ()) -> list:
        return reader.read(
            session, main_log, subagent_logs, str(repo), tracked, tally, main_requests
        )

    def check_period(requests: Sequence) -> list:
        chosen = [request for request in requests if since <= request.time < until]
        if not chosen:
            raise ledger.LogError(
                f"no request of session {session} is in the period from {since} to {until};"
                " nothing is stored"
            )
        return chosen

    read = None
    if not database.exists():  # nothing is created for an import that stores nothing
        read = read_logs()
        check_period([request for _, requests, _ in read for request in requests])
        data.mkdir(exist_ok=True)
    with _open_store(database) as store:
        kept = store.requests(session) if main_log is None else []
        sources = list(read_logs(kept) if read is None else read)
        if main_log is None:  # what the ledger has of the main log stays
            source = Source(session, "session", "lead", None)
            sources.insert(0, (source, kept, store.outputs(session)))
        requests = [request for _, part, _ in sources for request in part]
        imported = {source.id for source, _, _ in sources}
        for source in store.sources():
            if source.parent == session and source.id not in imported:  # its log is gone
                requests += store.requests(source.id)
        chosen = check_period(requests)
        store.import_session(sources, since, until, packages)
    _say_tally(tally)
    logs = len(subagent_logs) + (main_log is not None)
    _say(
        f"imported session {session}: {logs} logs, {_figures(requests)};"
        f" in the period {_figures(chosen)}"
    )
    return EXIT_ACCEPTED


def _import_runs(kinds: Mapping[str, Kind]) -> int:
    repo = _repository()
    data = data_folder(repo)
    tally = ledger.Tally()
    imported: list = []
    runs = 0
    if (data / DATABASE).exists():
        tracked = _tracked(repo)
        with _open_store(data / DATABASE) as store:
            for task in store.tasks():
                for run in store.runs(task.id):
                    if run.ended_at is None or run.script is not None:
                        continue
                    path = data / "runs" / run.id / "transcript.jsonl"
                    name = known.OLD_FORM_KIND if run.kind is None else run.kind
                    kind = kinds.get(name)
                    if kind is None or kind.read_run is None:
                        if os.path.lexists(path):
                            _say(f"{run.id}: no log reader for the kind '{name}'")
                        else:
                            _say(f"{run.id}: no transcript")
                        continue
                    try:
                        requests, outputs = kind.read_run(path, str(repo), tracked, tally)
                    except FileNotFoundError:
                        _say(f"{run.id}: no transcript")
                        continue
                    except ledger.LogError as error:
                        _say(str(error))
                        continue
                    source = Source(run.id, "run", str(run.role), None)
                    store.import_session(
                        [(source, requests, outputs)],
                        ledger.OPEN_START, ledger.OPEN_END, [task.id],
                    )
                    runs += 1
                    imported += requests
                    tokens = sum(
                        r.input + r.cache_read + r.write_5m + r.write_1h + r.output
                        for r in requests
                    )
                    used = store.usage_totals(run.id).total
                    if tokens != used:
                        _say(f"{run.id}: {tokens} tokens in the ledger, {used} in the usage table")
    _say_tally(tally)
    _say(f"imported {runs} runs: {_figures(imported)}")
    return EXIT_ACCEPTED


def _explain(args: argparse.Namespace) -> int:
    since = _time_option("--since", args.since, None)
    database = data_folder(_repository()) / DATABASE
    document = explain.empty(since)
    if database.exists():
        with Store.open_readonly(database) as store:
            document = explain.explain(store, args.package, since)
    if explain.prices_changed(document):
        print("the prices have changed since the import: import again", file=sys.stderr)
    if args.json:
        text = json.dumps(document)
    elif document["total"]["requests"] or document["scripts"]:
        text = explain.render(document)
    else:
        text = "nothing to explain"
    _print_report(text)
    return EXIT_ACCEPTED


def _print_report(text: str) -> None:
    try:  # not `_say`, which folds white space
        print(text, flush=True)
    except BrokenPipeError:  # the reader has enough, as with `| head`
        # Or the flush at the exit of the interpreter fails again and says so.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def _compare(args: argparse.Namespace) -> int:
    ids = list(dict.fromkeys(args.task_ids))
    repo = _repository()
    database = data_folder(repo) / DATABASE
    if not database.exists():
        raise UnknownTask(f"no task {ids[0]!r}")
    with Store.open_readonly(database) as store:
        document = compare.compare(store, repo, ids)
    _print_report(json.dumps(document) if args.json else compare.render(document))
    return EXIT_ACCEPTED


def _model(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._:/@-]{1,100}", text):
        raise argparse.ArgumentTypeError(f"not a model name: {text!r}")
    return text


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
    import_ = commands.add_parser("import", help="copy the token use of logs into the ledger")
    import_.add_argument("session", nargs="?", help="ID of a session of the agent that leads the work")
    import_.add_argument("--runs", action="store_true", help="import all runs that have ended")
    import_.add_argument(
        "--package", nargs="+", action="extend", help="packages that share the session's cost"
    )
    import_.add_argument("--since", help="start of the period, ISO-8601")
    import_.add_argument("--until", help="end of the period, ISO-8601")
    explain_ = commands.add_parser("explain", help="show what the ledger of token use says")
    explain_.add_argument("package", nargs="*", help="packages to explain; all if none")
    explain_.add_argument("--since", help="leave out requests before this time, ISO-8601")
    explain_.add_argument("--json", action="store_true", help="print one JSON object")
    rerun = commands.add_parser("rerun", help="run a task again with another model for the coder")
    rerun.add_argument("task_id", metavar="task")
    rerun.add_argument("--coder", required=True, type=_model, help="the coder's model")
    compare_ = commands.add_parser("compare", help="set the results of tasks side by side")
    compare_.add_argument("task_ids", metavar="task", nargs="+", help="at least two tasks")
    compare_.add_argument("--json", action="store_true", help="print one JSON object")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    kinds: Mapping[str, Kind] = KINDS,
    build_check_runner: Callable[[Config, str], CheckRunner] = container_check_runner,
    stop_containers: Callable[[str], None] = containers.stop,
    config_path: Path = CONFIG_PATH,
    sleep: Callable[[float], None] = time.sleep,
    ask: Callable[[str], str] = input,
    is_terminal: Callable[[], bool] = _stdin_is_terminal,
) -> int:
    """Run the command and return its exit code.

    The keyword arguments are for tests and demonstrations: no option of the command
    reaches them.
    """
    try:
        parser = _parser()
        args = parser.parse_args(argv)
        if args.command == "compare" and len(set(args.task_ids)) < 2:
            parser.error("compare needs at least two different tasks")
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
        if args.command == "import":
            return _import(args, kinds)
        if args.command == "explain":
            return _explain(args)
        if args.command == "compare":
            return _compare(args)
        command = {"phase": _phase, "run": _run, "rerun": _rerun}[args.command]
        return command(
            args, secrets, config_path, kinds, build_check_runner, stop_containers, sleep,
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
