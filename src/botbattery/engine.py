"""The state machine: drive one task to its end, and finish what a killed harness left.

The state is written first, then the step it describes is done, and every step may be done
again. So after a kill the stored state says what may be half done, and `Engine.recover`
repeats or discards it.
"""

import contextlib
import shutil
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Any

from botbattery import gate
from botbattery.checks import CheckResult, CheckRunner, CheckStatus, run_checks
from botbattery.containers import DockerError
from botbattery.contract import (
    Contract,
    ContractError,
    Limits,
    TaskFile,
    TaskLimits,
    load_contract,
    run_limits,
)
from botbattery.permissions import decide
from botbattery.project import Project, Quota, load_project
from botbattery.quota import Reading, format_reading
from botbattery.recorder import Recorder, RecorderError, redact
from botbattery.store import FINAL_STATES, Receipt, State, Store, StoreError, Task
from botbattery.worker import (
    Handlers,
    StopReason,
    Usage,
    Worker,
    WorkerError,
    WorkerSession,
    WorkerSpec,
)
from botbattery.workspace import (
    BranchTaken,
    NotSaved,
    UnsuitableBase,
    Workspace,
    WorkspaceError,
    check_branch_free,
)

MAX_INTERRUPTED = 3  # interrupted runs in a row after which a human must look
MAX_TRANSCRIPT_BYTES = 256 * 1024 * 1024  # above this, session updates are dropped
WORK_DIR = "/work"  # the clone as the worker sees it
_LOG_PARTS = (".git", "botbattery-claude", "projects")
_MAX_REASON = 2000
_WAIT_SLICE = 2.0  # seconds of one sleep while parked, so that a cancel is seen soon
_LIMIT_REASONS = {
    StopReason.TIME_LIMIT: "the run reached its time limit",
    StopReason.TURN_LIMIT: "the run reached its turn limit",
    StopReason.TOKEN_LIMIT: "the run reached its token limit",
}


class EngineError(Exception):
    """The engine was asked to do something that does not fit the task's state."""


class _End(Exception):
    """A run is over: the state its task goes to, and why. READY means interrupted."""

    def __init__(self, state: State, reason: str) -> None:
        super().__init__(reason)
        self.state, self.reason = state, reason


@dataclass
class _Run:
    """What the engine holds of the run it is working on."""

    task: Task
    id: str
    state: State
    recorder: Recorder
    project: Project | None = None  # None in recovery, which needs no setting
    turns: int = 0
    workspace: Workspace | None = None
    contract: Contract | None = None
    limits: Limits | None = None
    session: WorkerSession | None = None
    deadline: float = 0.0
    prompts: int = 0
    prompting: bool = False
    answered: bool = False  # the worker has shown that it works
    checked: Receipt | None = None  # the submission whose tree the checks ran on
    fatal: Exception | None = None  # a lost record inside a handler
    dropped: bool = False  # the transcript is full


class Engine:
    """Run tasks of one repository. The caller holds the store's lock."""

    def __init__(
        self,
        store: Store,
        repo: Path,
        data: Path,
        worker: Worker,
        check_runner: Callable[[str], CheckRunner],
        *,
        stop_containers: Callable[[str], None],
        read_quota: Callable[[float, float], Reading],
        sleep: Callable[[float], None] = time.sleep,
        secrets: Sequence[str] = (),
        report: Callable[[str], None] = lambda line: None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``check_runner`` and ``stop_containers`` are given a run ID.

        ``secrets`` are removed from all that is recorded or stored. ``report`` gets one
        line for each change of state and each reading of the quota that is not ok.
        ``read_quota`` is given the five-hour and the week threshold. ``clock`` counts the
        seconds of a run and of a wait, which is made of calls of ``sleep``.
        """
        self.store, self.repo, self.data = store, Path(repo), Path(data)
        self.worker, self.check_runner = worker, check_runner
        self.stop_containers, self.read_quota, self.sleep = stop_containers, read_quota, sleep
        self.secrets, self.report, self.clock = list(secrets), report, clock
        self.unrecovered: dict[str, str] = {}  # task ID: why `recover` left its run open

    def run_task(self, task_id: str) -> State:
        """Run a ready or parked task and return the state it is in afterwards.

        It returns only when a run has ended otherwise than by the plan limit, or the
        task was cancelled. While the plan has too little quota, the task is parked in
        waiting_quota and this waits, without end. READY means that the run was
        interrupted and may be tried again. A task that is final or waits for a human is
        not touched. Call `recover` first. Raises ProjectError before anything is changed.
        """
        self._settle(task_id)
        task = self.store.task(task_id)
        if task.state in FINAL_STATES or task.state == State.WAITING_HUMAN:
            return task.state
        if task.state not in (State.READY, State.WAITING_QUOTA):
            raise EngineError(f"task {task_id} is {task.state}: recover first")
        project = load_project(self.repo, task.base_commit)
        limit_hit = False
        while self._wait_for_quota(task_id, project.quota, pause=limit_hit):
            self._attempt(task, project)
            self._settle(task_id)
            if self.store.task(task_id).state != State.WAITING_QUOTA:
                break
            limit_hit = True  # the reading may not show the limit: do not spin
        return self.store.task(task_id).state

    def _attempt(self, task: Task, project: Project) -> None:
        """Make one run of a ready task."""
        run_id = self.store.start_run(task.id, model=project.models.coder)
        with self._recorder(run_id) as recorder:
            run = _Run(task, run_id, State.PREPARING, recorder, project)
            with self._stopping_on_failure(run):
                self._record(run, "state", {"from": State.READY, "to": State.PREPARING})
                self.report(f"{task.id}: {State.PREPARING}")
                self._end(run, self._outcome(run, self._drive))

    def _wait_for_quota(self, task_id: str, quota: Quota, *, pause: bool) -> bool:
        """Wait until a run of the task may start and it is ready. False if cancelled.

        With ``pause``, one interval passes before the first reading.
        """
        if pause:
            self._pause(task_id, quota.interval_seconds)
        while not self.store.cancel_requested(task_id):
            reading = self.read_quota(quota.five_hour, quota.week)
            if self.store.cancel_requested(task_id):
                break
            state = self.store.task(task_id).state
            text = format_reading(reading)
            if reading.status == "ok":
                if state == State.WAITING_QUOTA:
                    self._shift(task_id, state, State.READY, f"there is quota again: {text}")
                return True
            if state == State.READY:
                self._shift(task_id, state, State.WAITING_QUOTA, text)
            else:  # parked already: no new event
                self.report(f"{task_id}: {state} ({redact(text, self.secrets)})")
            self._pause(task_id, quota.interval_seconds)
        self._settle(task_id)
        return False

    def _pause(self, task_id: str, seconds: float) -> None:
        """Sleep for ``seconds``, or until a cancel of the task is asked for."""
        end = self.clock() + seconds
        while (left := end - self.clock()) > 0 and not self.store.cancel_requested(task_id):
            self.sleep(min(left, _WAIT_SLICE))

    def _shift(self, task_id: str, from_state: State, to_state: State, reason: str) -> None:
        """Change the state of a task that has no run."""
        reason = redact(reason, self.secrets)[:_MAX_REASON]
        self.store.transition(task_id, from_state, to_state, reason)
        self.report(f"{task_id}: {to_state} ({reason})")

    def retry(self, task_id: str) -> None:
        """Make a task that waits for a human ready again."""
        self.store.transition(task_id, State.WAITING_HUMAN, State.READY, "retry asked for")
        self.report(f"{task_id}: {State.READY} (retry asked for)")

    def recover(self) -> list[str]:
        """Finish or discard what an earlier harness left, and say what was done.

        It may itself be killed at any point and called again. A run whose folders or
        containers cannot be handled is left as it is, named in the result and in
        `unrecovered`, and the others go on. Errors of the store or a recorder are raised.
        """
        self.unrecovered = {}
        done: list[str] = []
        known = set()
        for task in self.store.tasks():
            for run in self.store.runs(task.id):
                known.add(run.id)
                try:
                    if run.ended_at is None:
                        self._resume(self.store.task(task.id), run.id, run.turns)
                        state = self.store.task(task.id).state
                        done.append(f"{task.id}: recovered run {run.id}, the task is {state}")
                    else:
                        done += self._sweep(task, run.id)
                except (WorkspaceError, DockerError, OSError) as error:
                    reason = redact(str(error), self.secrets)
                    done.append(
                        f"{task.id}: run {run.id} could not be recovered and is left as it "
                        f"is: {reason}"
                    )
                    if self.store.run(run.id).ended_at is None:
                        self.unrecovered[task.id] = reason
            done += self._settle(task.id)
        for kind in ("clones", "judges"):
            folder = self.data / kind
            if folder.is_dir():
                done += [
                    f"unknown folder, left as it is: {path}"
                    for path in sorted(folder.iterdir()) if path.name not in known
                ]
        return done

    # One method per state.

    def _drive(self, run: _Run) -> None:
        self._prepare(run)
        self._work(run)
        while True:
            problems, failing = self._check(run)
            if not problems and not failing:
                break
            self._repair(run, problems, failing)
        self._commit(run)

    def _prepare(self, run: _Run) -> None:
        task = run.task
        check_branch_free(self.repo, task.branch)  # before any tokens are spent
        run.workspace = Workspace.create(self.repo, self.data, run.id, task.base_commit)
        run.contract = load_contract(run.workspace.judge, task.base_commit, task.contract)
        limits = TaskLimits(**task.limits)
        asked = TaskFile(
            id=task.id, title=task.title, contract=task.contract, prompt=task.prompt,
            limits=limits,
        )
        run.limits = run_limits(asked, run.contract)

    def _work(self, run: _Run) -> None:
        self._stop_if_cancelled(run)
        self._move(run, State.WORKING, "the worker starts")
        run.deadline = self.clock() + run.limits.minutes * 60
        model = run.project.models.coder
        spec = WorkerSpec(run.id, run.workspace.clone, WORK_DIR, model, run.limits)
        try:
            run.session = self.worker.start(spec, self._handlers(run))
        except WorkerError as error:
            self._raise_fatal(run)
            self._stop_if_cancelled(run)
            raise _End(State.READY, f"the worker did not start: {error}") from error
        self._raise_fatal(run)
        self._turn(run, self._first_prompt(run))

    def _check(self, run: _Run) -> tuple[list[gate.Problem], list[CheckResult]]:
        """Judge the submission: return what is wrong and the checks that did not pass."""
        self._move(run, State.CHECKING, "the harness checks the work")
        self._stop_if_cancelled(run)
        run.checked = self.store.latest_receipt(run.id)
        problems = gate.verify(run.checked, run.workspace, run.contract)
        results = self._run_checks(run) if run.checked else []
        self._stop_if_cancelled(run)
        for result in results:
            if result.status == CheckStatus.ERROR:
                raise _End(
                    State.READY,
                    f"the check {result.name!r} could not be run: {result.summary}",
                )
        return problems, [r for r in results if r.status != CheckStatus.PASSED]

    def _repair(
        self, run: _Run, problems: list[gate.Problem], failing: list[CheckResult]
    ) -> None:
        wrong = [problem.text for problem in problems]
        wrong += [f"check {result.name!r} {result.status}" for result in failing]
        summary = "; ".join(wrong)
        allowed = run.project.repairs.checks
        if self.store.run(run.id).check_repairs >= allowed:
            verdict = (
                "still not right after the repair" if allowed
                else "not right, and the project allows no repair"
            )
            raise _End(State.REJECTED, f"{verdict}: {summary}")
        if spent := self._spent_limit(run):
            raise _End(State.REJECTED, f"{spent}, so there is no repair of: {summary}")
        self._move(run, State.WORKING, f"one repair: {summary}")
        self._turn(run, gate.repair_prompt(problems, failing))

    def _commit(self, run: _Run) -> None:
        self._stop_if_cancelled(run)
        plan = run.workspace.commit_plan(
            run.checked.tree, f"{run.task.title}\n\n{run.checked.summary}", run.id,
            run.task.id,
        )
        self.store.set_commit_plan(run.id, plan)
        self._move(run, State.COMMITTING, "the work passed")
        self._publish(run)

    def _publish(self, run: _Run) -> None:
        """Commit the stored plan; doing it again gives the same commit."""
        try:
            run.workspace.commit(self.store.commit_plan(run.id), run.task.branch)
        except BranchTaken as error:
            raise _End(State.REJECTED, str(error)) from error

    # The end of a run.

    def _outcome(self, run: _Run, steps: Callable[[_Run], None]) -> _End:
        """Do the steps and return how the run ends."""
        try:
            steps(run)
        except _End as end:
            return end
        except (ContractError, UnsuitableBase, BranchTaken) as error:
            return _End(State.REJECTED, str(error))
        except (WorkspaceError, WorkerError) as error:
            if run.state == State.COMMITTING:
                raise  # the only ways from here are the commit and a taken branch
            return _End(State.READY, f"the run was interrupted: {error}")
        return _End(State.ACCEPTED, f"committed to {run.task.branch}")

    # Save first, then end the run, then delete: a kill before the transition leaves a
    # running state with its folders, one after it an ended run with a marked judge, which
    # `_sweep` removes. An ended run without the mark is a clone that is kept on purpose.
    def _end(self, run: _Run, end: _End) -> None:
        if run.session is not None:
            run.session.close()
            run.session = None
        self.stop_containers(run.id)
        workspace = Workspace(self.repo, self.data, run.id, run.task.base_commit)
        reason = redact(end.reason, self.secrets)[:_MAX_REASON]  # no cut secret
        saved = True
        if workspace.judge.is_dir():
            try:
                if run.state != State.PREPARING:  # else no worker has run
                    workspace = Workspace.reopen(
                        self.repo, self.data, run.id, run.task.base_commit
                    )
                    if end.state != State.ACCEPTED and (ref := workspace.salvage()):
                        reason += f"; the work is saved at {ref}"
                    logs = self.data / "runs" / run.id / "logs"
                    _remove_copy(logs)  # an earlier, killed run of this step may have left one
                    report = workspace.copy_logs(_LOG_PARTS, logs, self.secrets)
                    self._record(run, "logs", asdict(report))
                workspace.mark_saved()
            except (WorkspaceError, OSError) as error:
                saved = False
                reason += f"; the clone is kept at {workspace.clone} ({error})"
        if end.state == State.ACCEPTED and self.store.cancel_requested(run.task.id):
            reason += "; the cancel request came too late and was ignored"
        self._move(run, end.state, reason)
        if saved:
            try:
                workspace.remove()
            except WorkspaceError as error:
                self._record(run, "cleanup.failed", str(error))
                self.report(f"{run.task.id}: not removed, will be tried again: {error}")

    # Recovery.

    def _resume(self, task: Task, run_id: str, turns: int) -> None:
        """Bring a run that has no end to one, according to the state it was left in."""
        with self._recorder(run_id) as recorder:
            run = _Run(task, run_id, task.state, recorder, turns=turns)
            with self._stopping_on_failure(run):
                self._record(run, "recovery", {"state": task.state})
                self.stop_containers(run_id)
                self._end(run, self._outcome(run, self._recovery_steps))

    def _recovery_steps(self, run: _Run) -> None:
        task = run.task
        if run.state == State.COMMITTING:
            run.workspace = Workspace(self.repo, self.data, run.id, task.base_commit)
            if not run.workspace.judge.is_dir():
                raise _End(State.REJECTED, "the workspace is gone, the commit is unknown")
            run.workspace = Workspace.reopen(self.repo, self.data, run.id, task.base_commit)
            self._publish(run)
            return
        self._stop_if_cancelled(run)
        interrupted = _End(State.READY, f"the harness stopped while {run.state}")
        if run.state != State.CHECKING:
            raise interrupted
        run.workspace = Workspace.reopen(self.repo, self.data, run.id, task.base_commit)
        run.contract = load_contract(run.workspace.judge, task.base_commit, task.contract)
        run.checked = self.store.latest_receipt(run.id)
        if (
            run.checked is None
            or run.checked.outcome != "done"
            or gate.verify(run.checked, run.workspace, run.contract)
        ):
            raise interrupted
        results = self._run_checks(run)
        self._stop_if_cancelled(run)
        if any(result.status != CheckStatus.PASSED for result in results):
            raise interrupted
        self._commit(run)

    def _sweep(self, task: Task, run_id: str) -> list[str]:
        """Remove what is left of an ended run, unless it is kept on purpose."""
        workspace = Workspace(self.repo, self.data, run_id, task.base_commit)
        if not (workspace.clone.exists() or workspace.judge.exists()):
            return []
        try:
            workspace.remove()
        except NotSaved:
            return [f"{task.id}: the clone of run {run_id} is kept at {workspace.clone}"]
        except WorkspaceError as error:
            return [f"{task.id}: run {run_id} could not be removed: {error}"]
        return [f"{task.id}: removed the folders of the ended run {run_id}"]

    def _settle(self, task_id: str) -> list[str]:
        """Apply what is due to a task without a run: a cancel, or too many interruptions."""
        task = self.store.task(task_id)
        if task.state not in (State.READY, State.WAITING_HUMAN, State.WAITING_QUOTA):
            return []
        if self.store.cancel_requested(task_id):
            to_state, reason = State.CANCELLED, "cancelled"
        elif task.state == State.READY:
            interrupted = []
            for event in reversed(self.store.events(task_id)):
                if event.from_state == State.WAITING_HUMAN:
                    break  # a human has looked: count anew
                # A wait for quota is no interruption, neither is its end.
                if event.to_state == State.READY and event.from_state != State.WAITING_QUOTA:
                    interrupted.append(event.reason)
            if len(interrupted) < MAX_INTERRUPTED:
                return []
            to_state = State.WAITING_HUMAN
            reason = (
                f"{MAX_INTERRUPTED} runs in a row were interrupted; the last: "
                f"{interrupted[0]}"
            )
        else:
            return []
        self._shift(task_id, task.state, to_state, reason)
        return [f"{task_id}: {to_state}: {reason}"]

    # The worker.

    def _first_prompt(self, run: _Run) -> str:
        contract = run.contract
        checks = "\n".join(
            f"- {check.name}: {' '.join(check.command)}" for check in contract.checks
        )
        protected = ", ".join([".harness/**", *contract.protected])
        return (
            f"{run.task.title}\n\n{run.task.prompt}\n\n"
            "Rules:\n"
            f"- Work in {WORK_DIR}.\n"
            "- Do not commit: the harness commits.\n"
            f"- Do not change these protected paths: {protected}\n"
            "- When you are done, or cannot do the task, call the submit tool with "
            f"contract_version {contract.version}.\n"
            "- The harness then runs these checks, which must pass:\n"
            f"{checks}"
        )

    def _spent_limit(self, run: _Run) -> str | None:
        """Say which limit of the run leaves no room for another turn."""
        if run.deadline - self.clock() <= 0:
            return _LIMIT_REASONS[StopReason.TIME_LIMIT]
        if run.turns >= run.limits.turns:
            return _LIMIT_REASONS[StopReason.TURN_LIMIT]
        if self._tokens_left(run) <= 0:
            return _LIMIT_REASONS[StopReason.TOKEN_LIMIT]
        return None

    def _tokens_left(self, run: _Run) -> int:
        return run.limits.tokens - self.store.usage_totals(run.id).total

    def _turn(self, run: _Run, text: str) -> None:
        """Prompt the worker once. Returns only if it finished and claims to be done."""
        self._stop_if_cancelled(run)
        if spent := self._spent_limit(run):
            raise _End(State.REJECTED, spent)
        self._record(run, "prompt", {"text": text})
        run.prompts += 1
        self._count(run, Usage(), complete=False)  # state before step
        run.prompting = True
        try:
            result = run.session.prompt(
                text,
                seconds=run.deadline - self.clock(),
                turns=run.limits.turns - run.turns,
                tokens=self._tokens_left(run),
            )
        except WorkerError as error:
            self._raise_fatal(run)
            state = State.REJECTED if run.answered else State.READY
            raise _End(state, f"the worker failed: {error}") from error
        finally:
            run.prompting = False
        self._raise_fatal(run)
        cut_off = result.stop_reason in (StopReason.DIED, StopReason.PROTOCOL_ERROR)
        self._count(run, result.usage, cost=result.cost, complete=not cut_off)
        run.turns = min(run.turns + result.turns, run.limits.turns)
        self._record(run, "turn", asdict(result))
        self._stop_if_cancelled(run)
        stop = result.stop_reason
        if stop == StopReason.CANCELLED:
            raise _End(State.CANCELLED, "cancelled")
        if stop == StopReason.PLAN_LIMIT:
            raise _End(State.WAITING_QUOTA, "the plan limit was reached")
        if stop in _LIMIT_REASONS:
            raise _End(State.REJECTED, _LIMIT_REASONS[stop])
        if stop == StopReason.DIED and not run.answered:
            raise _End(State.READY, "the worker died before it answered")
        if stop != StopReason.FINISHED:
            raise _End(State.REJECTED, f"the worker ended with: {stop}")
        run.answered = True
        receipt = self.store.latest_receipt(run.id)
        if receipt is not None and receipt.outcome == "blocked":
            raise _End(State.REJECTED, f"the worker is blocked: {receipt.summary}")

    def _count(
        self, run: _Run, usage: Usage, *, cost: float | None = None, complete: bool
    ) -> None:
        """Store what the current turn has used so far, in place of what was stored."""
        self.store.add_usage(
            run.id, turn=run.prompts, input_tokens=usage.input, output_tokens=usage.output,
            cache_read=usage.cache_read, cache_write=usage.cache_write,
            model=run.project.models.coder, cost=cost, complete=complete,
        )

    def _handlers(self, run: _Run) -> Handlers:
        def guarded(call: Callable[..., Any], *args: Any) -> Any:
            # The worker adapter turns an error of a handler into an answer, so a lost
            # record is kept here and raised when the adapter has returned.
            try:
                return call(*args)
            except (StoreError, RecorderError, OSError) as error:
                run.fatal = error
                raise

        def permission(name: str, tool_input: dict) -> bool:
            run.answered |= run.prompting
            allowed = decide(name, tool_input, workspace_root=WORK_DIR, in_container=True)
            self._record(
                run, "permission", {"tool": name, "input": tool_input, "allowed": allowed}
            )
            return allowed

        def submit(arguments: Any) -> dict:
            run.answered |= run.prompting
            self._record(run, "submit.arguments", arguments)
            result = gate.submit(arguments, run.workspace, run.contract)
            if isinstance(result, gate.Accepted):
                fields = asdict(result)
                fields["summary"] = redact(result.summary, self.secrets)
                fields["files"] = [redact(name, self.secrets) for name in result.files]
                self.store.add_receipt(run.id, **fields)
                answer = {"accepted": True}
            else:
                answer = {"accepted": False, "violations": result.violations}
            self._record(run, "submit.answer", answer)
            return answer

        def record(kind: str, data: Any) -> None:
            run.answered |= run.prompting and kind == "acp.received"
            guarded(self._record, run, kind, data)

        return Handlers(
            permission=lambda name, tool_input: guarded(permission, name, tool_input),
            submit=lambda arguments: guarded(submit, arguments),
            record=record,
            usage=lambda usage: guarded(partial(self._count, run, usage, complete=False)),
            cancelled=lambda: (
                run.fatal is not None or self.store.cancel_requested(run.task.id)
            ),
        )

    # Small things.

    def _run_checks(self, run: _Run) -> list[CheckResult]:
        number = 1 + self.store.run(run.id).check_repairs
        results = run_checks(
            self.check_runner(run.id), run.workspace, run.checked.tree, run.contract,
            self.data / "runs" / run.id / f"checks-{number}",
        )
        for result in results:
            self._record(run, "check", asdict(result) | {"output_path": str(result.output_path)})
        return results

    def _move(self, run: _Run, to_state: State, reason: str) -> None:
        """Change the state of the run's task. The transcript is on disk before."""
        reason = redact(reason, self.secrets)
        self._record(run, "state", {"from": run.state, "to": to_state, "reason": reason})
        run.recorder.sync()
        repairs = run.project.repairs.checks if run.project else 0
        self.store.transition(
            run.task.id, run.state, to_state, reason, turns=run.turns, repairs=repairs
        )
        run.state = to_state
        self.report(f"{run.task.id}: {to_state} ({reason})")

    def _stop_if_cancelled(self, run: _Run) -> None:
        if self.store.cancel_requested(run.task.id):
            raise _End(State.CANCELLED, "cancelled")

    def _raise_fatal(self, run: _Run) -> None:
        if run.fatal is not None:
            raise run.fatal

    def _recorder(self, run_id: str) -> Recorder:
        return Recorder(self.data / "runs", run_id, self.secrets)

    def _record(self, run: _Run, kind: str, data: Any) -> None:
        if (
            kind == "acp.received"
            and isinstance(data, dict)
            and data.get("method") in ("session/update", "_claude/sdkMessage")
            and run.recorder.path.stat().st_size > MAX_TRANSCRIPT_BYTES
        ):
            if not run.dropped:
                run.dropped = True
                run.recorder.write("transcript.full", "session updates are dropped from here")
            return
        run.recorder.write(kind, data)

    @contextlib.contextmanager
    def _stopping_on_failure(self, run: _Run) -> Iterator[None]:
        """On any error or signal, stop the worker and leave the state for `recover`."""
        try:
            yield
        except BaseException:
            if run.session is not None:
                with contextlib.suppress(Exception):
                    run.session.close()
            with contextlib.suppress(Exception):
                self.stop_containers(run.id)
            raise


def _remove_copy(folder: Path) -> None:
    """Delete our copy of the logs, without following a link."""
    if folder.is_symlink() or folder.is_file():
        folder.unlink()
    elif folder.is_dir():
        shutil.rmtree(folder)  # it follows no link
