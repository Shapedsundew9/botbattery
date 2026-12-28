"""A phase: several tasks in order, each on the commit of the one before.

As in the engine, the state is written before the step it describes, and every step may
be done again, so a killed phase goes on where it was.
"""

import contextlib
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator, Field

from botbattery.checks import CheckResult, CheckStatus, check_export
from botbattery.contract import (
    Checks,
    ContractError,
    Name,
    Strict,
    TaskFile,
    Text,
    load_contract,
    parse_toml,
    read_committed,
    run_limits,
)
from botbattery.engine import Engine
from botbattery.project import Project, ProjectError, load_project
from botbattery.recorder import redact
from botbattery.store import Phase, PhaseState, State, Store
from botbattery.workspace import BranchTaken, create_branch, export_tree, git

WAITING = (PhaseState.WAITING_APPROVAL, PhaseState.WAITING_HUMAN)
FINAL = (PhaseState.ACCEPTED, PhaseState.REJECTED)
_DIRTY_NAMED = 5
_MAX_REASON = 2000


class PhaseError(Exception):
    """A phase cannot be started or continued as asked."""


def check_task_path(path: str) -> str:
    """Return a path from the repository root, or raise ValueError."""
    if (
        "\\" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or any(segment in ("", ".", "..") for segment in path.split("/"))
    ):
        raise ValueError(f"bad path {path!r}")
    return path


def _unique_paths(paths: list[str]) -> list[str]:
    if len(set(paths)) != len(paths):
        raise ValueError("a task file is named twice")
    return paths


class PhaseFile(Strict):
    """A phase as the user wrote it."""

    id: Name
    title: Text
    tasks: Annotated[
        list[Annotated[str, AfterValidator(check_task_path)]],
        Field(min_length=1, max_length=50),
        AfterValidator(_unique_paths),
    ]
    checks: Checks  # the exit checks


@dataclass(frozen=True)
class Loaded:
    """Everything of a phase, as one commit holds it."""

    file: PhaseFile
    project: Project
    tasks: list[TaskFile]
    sources: dict[str, bytes]  # the phase file and the task files, by path


def load_phase(repo: Path, base: str, path: str) -> Loaded:
    """Read and check the whole phase of the file ``path`` from the commit ``base``.

    Raises ContractError or ProjectError for a missing or bad file, a task with its own
    base, an ID that is used twice, limits above those of the contract and a worker that the
    project does not have.
    """
    sources: dict[str, bytes] = {}

    def read(name: str, kind: str) -> bytes:
        sources[name] = read_committed(repo, base, name, kind)
        return sources[name]

    file = parse_toml(PhaseFile, read(path, "phase"), path)
    project = load_project(repo, base)
    tasks: list[TaskFile] = []
    ids = {file.id}
    for name in file.tasks:
        task = parse_toml(TaskFile, read(name, "task"), name)
        if task.base is not None:
            raise ContractError(f"{name}: a task of a phase has no base of its own")
        if task.id in ids:
            raise ContractError(f"{name}: the ID {task.id!r} is used twice in the phase")
        ids.add(task.id)
        run_limits(task, load_contract(repo, base, task.contract))
        try:
            project.for_task(task.worker)
        except ProjectError as error:
            raise ProjectError(f"{name}: {error}") from error
        tasks.append(task)
    return Loaded(file, project, tasks, sources)


def check_clean(repo: Path) -> None:
    """Refuse a tree with changes or untracked files. Not even the index is written."""
    out = git(
        repo, "--no-optional-locks", "-c", "core.fsmonitor=false",
        "status", "--porcelain", "-z", "--untracked-files=normal",
    )
    names: list[str] = []
    entries = iter(out.split(b"\0")[:-1])
    for entry in entries:
        names.append(entry[3:].decode(errors="replace"))
        if b"R" in entry[:2] or b"C" in entry[:2]:
            next(entries, None)  # the path it was renamed or copied from
    if names:
        more = len(names) - _DIRTY_NAMED
        shown = ", ".join(repr(name[:200]) for name in names[:_DIRTY_NAMED])
        raise PhaseError(
            f"the working tree is not clean: {shown}{f' and {more} more' if more > 0 else ''}"
            ": commit, remove or ignore these first"
        )


def check_unchanged(repo: Path, loaded: Loaded) -> None:
    """Refuse if a file of the phase on disk differs from the one of the loaded commit."""
    for name, content in loaded.sources.items():
        try:
            same = (repo / name).read_bytes() == content
        except OSError:
            same = False
        if not same:
            raise PhaseError(
                f"{name} is missing or differs from the commit that the phase reads: commit "
                "it before a new phase; for a started one, restore it or start a new "
                "phase with new IDs"
            )


class PhaseRunner:
    """Carry a phase that is running or finishing on, until it waits or is final."""

    def __init__(
        self,
        store: Store,
        engine: Engine,
        phase_id: str,
        loaded: Loaded,
        report: Callable[[str], None],
    ) -> None:
        """``report`` gets one line for each step. The engine gives all else."""
        self.store, self.engine, self.loaded, self.report = store, engine, loaded, report
        self.id = phase_id
        self.folder = engine.data / "phases" / phase_id

    def run(self) -> None:
        """Go on. A package that waits for a human stops the phase."""
        self._remove_left_trees()
        if self._phase().state == PhaseState.RUNNING:
            commit = self._packages()
            if commit is None:
                return
            self._exit_checks(commit)
        if self._phase().state == PhaseState.FINISHING:
            self._finish()

    def _phase(self) -> Phase:
        return self.store.phase(self.id)

    def _move(
        self, to_state: PhaseState, reason: str, *, commit: str | None = None
    ) -> None:
        reason = redact(reason, self.engine.secrets)[:_MAX_REASON]
        self.store.phase_transition(
            self.id, self._phase().state, to_state, reason, commit=commit
        )
        self.report(f"phase {self.id}: {to_state} ({reason})")

    def _packages(self) -> str | None:
        """Run the packages in order. Return the last commit, None if the phase stopped."""
        phase = self._phase()
        base = phase.base_commit
        total = len(self.loaded.tasks)
        for number, asked in enumerate(self.loaded.tasks, 1):
            self.report(f"phase {self.id}: package {number} of {total}: {asked.id}")
            state = self._package(asked, base)
            reason = events[-1].reason if (events := self.store.events(asked.id)) else ""
            if state == State.WAITING_HUMAN:
                self._move(PhaseState.WAITING_HUMAN, f"package {asked.id}: {reason}")
                return None
            if state != State.ACCEPTED:
                self._move(PhaseState.REJECTED, f"package {asked.id} is {state}: {reason}")
                return None
            base = self.store.task(asked.id).commit_id
            if phase.approval == "package" and number > phase.approved:
                self._move(
                    PhaseState.WAITING_APPROVAL,
                    f"package {asked.id} is accepted and waits for approval",
                )
                return None
        return base

    def _package(self, asked: TaskFile, base: str) -> State:
        """Add the package's task and run it until it is not ready."""
        self.store.add_task(
            asked.id,
            title=asked.title,
            base_commit=base,
            contract=asked.contract,
            prompt=asked.prompt,
            branch=f"botbattery/{asked.id}",
            limits=asked.limits.model_dump(exclude_none=True),
            phase=self.id,
            worker=asked.worker,
        )
        state = self.engine.run_task(asked.id)
        while state == State.READY:  # an interrupted run: the engine stops after some
            state = self.engine.run_task(asked.id)
        return state

    def _remove_left_trees(self) -> None:
        """Remove the copies of the tree that a killed harness left."""
        for left in self.folder.glob("botbattery-tree-*"):
            shutil.rmtree(left)

    def _exit_checks(self, commit: str) -> None:
        """Run the exit checks on ``commit``; move to finishing only if all passed."""
        results = self._run_checks(commit)
        secrets = self.engine.secrets
        self.store.add_phase_checks(
            self.id,
            commit,
            [
                asdict(result)
                | {
                    "name": redact(result.name, secrets),
                    "summary": redact(result.summary, secrets),
                }
                for result in results
            ],
        )
        for result in results:
            name = redact(result.name, secrets)
            self.report(f"phase {self.id}: exit check {name!r} {result.status}")
        wrong = [result for result in results if result.status != CheckStatus.PASSED]
        if not wrong:
            self._move(PhaseState.FINISHING, "the exit checks passed", commit=commit)
            return
        said = ", ".join(
            f"{result.name!r} could not be run" if result.status == CheckStatus.ERROR
            else f"{result.name!r} {result.status}"
            for result in wrong
        )
        self._move(PhaseState.WAITING_HUMAN, f"exit checks did not pass: {said}")

    def _run_checks(self, commit: str) -> list[CheckResult]:
        run_id = f"phase-{self.id}"
        rounds = [check.round for check in self.store.phase_checks(self.id)]
        outputs = self.folder / f"exit-checks-{max(rounds, default=0) + 1}"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.engine.stop_containers(run_id)  # what a killed harness left
        try:
            return check_export(
                self.engine.check_runner(run_id),
                partial(export_tree, self.engine.repo, commit),
                self.loaded.file.checks,
                outputs,
                self.folder,
            )
        except BaseException:
            with contextlib.suppress(Exception):
                self.engine.stop_containers(run_id)
            raise

    def _finish(self) -> None:
        """Create the phase's branch at its commit."""
        phase = self._phase()
        try:
            create_branch(self.engine.repo, phase.branch, phase.commit_id)
        except BranchTaken as error:
            self._move(PhaseState.WAITING_HUMAN, str(error))
            return
        self._move(PhaseState.ACCEPTED, f"committed to {phase.branch}")
