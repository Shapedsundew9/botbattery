"""The state machine: drive one task to its end, and finish what a killed harness left.

The state is written first, then the step it describes is done, and every step may be done
again. So after a kill the stored state says what may be half done, and `Engine.recover`
repeats or discards it.
"""

import contextlib
import json
import shutil
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Any

from botbattery import gate, review
from botbattery.checks import CheckResult, CheckRunner, CheckStatus, run_checks
from botbattery.containers import DockerError, clean_output
from botbattery.contract import (
    Contract,
    ContractError,
    Limits,
    TaskFile,
    TaskLimits,
    load_contract,
    read_committed,
    run_limits,
)
from botbattery.project import Project, ProjectError, load_project
from botbattery.quota import Reading, format_reading
from botbattery.recorder import Recorder, RecorderError, redact
from botbattery.store import (
    FINAL_STATES,
    Receipt,
    Review,
    Role,
    Run,
    State,
    Store,
    StoreError,
    Task,
    Verdict,
)
from botbattery.worker import (
    Handlers,
    StopReason,
    TurnResult,
    Usage,
    Worker,
    WorkerError,
    WorkerSession,
    WorkerSpec,
    refuse_all,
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
MAX_SCRIPT_BYTES = 1024 * 1024  # of a script that is a worker
_MAX_REASON = 2000
_WAIT_SLICE = 2.0  # seconds of one sleep while parked, so that a cancel is seen soon
_IDLE_SECONDS = 3600  # a coder's session between turns, beyond checks and reviews
# A refused run of these states waits for a human; a repair could have helped.
_JUDGED_STATES = (State.WORKING, State.CHECKING, State.REVIEWING)
_RUNNING_STATES = (State.PREPARING, *_JUDGED_STATES)
# Far more of a diff than a prompt holds: `review` shortens its lines after the secrets are
# removed, so what is read is several times what is shown.
_DIFF_READ = 5 * review.MAX_DIFF
_LIMIT_REASONS = {
    StopReason.TIME_LIMIT: "the run reached its time limit",
    StopReason.TURN_LIMIT: "the run reached its turn limit",
    StopReason.TOKEN_LIMIT: "the run reached its token limit",
}


class EngineError(Exception):
    """The engine was asked to do something that does not fit the task's state."""


class _End(Exception):
    """A run is over: the state its task goes to, and why. READY means interrupted.

    ``interrupted`` gives that verdict to a run whose task waits for a human.
    """

    def __init__(self, state: State, reason: str, *, interrupted: bool = False) -> None:
        super().__init__(reason)
        self.state, self.reason, self.interrupted = state, reason, interrupted


@dataclass(frozen=True)
class Built:
    """What the engine has of one kind of worker."""

    worker: Worker
    read_quota: Callable[[float, float], Reading] | None  # None: it has no quota
    decide: Callable[..., bool] = refuse_all  # if its tool calls are allowed


@dataclass
class _Run:
    """What the engine holds of a run it is working on, a coder's or a review."""

    task: Task
    id: str
    state: State  # of the task
    recorder: Recorder
    role: Role = Role.CODER
    model: str = ""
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
    checked: Receipt | None = None  # the submission whose tree is checked and reviewed
    fatal: Exception | None = None  # a lost record inside a handler
    dropped: bool = False  # the transcript is full
    commit: str | None = None  # of the accepted work
    script: str | None = None  # the script that does the coder's work, if one does


class Engine:
    """Run tasks of one repository. The caller holds the store's lock."""

    def __init__(
        self,
        store: Store,
        repo: Path,
        data: Path,
        workers: Mapping[str, Built],
        check_runner: Callable[[str], CheckRunner],
        *,
        stop_containers: Callable[[str], None],
        sleep: Callable[[float], None] = time.sleep,
        secrets: Sequence[str] = (),
        report: Callable[[str], None] = lambda line: None,
        clock: Callable[[], float] = time.monotonic,
        log_parts: Mapping[str, Sequence[str]] = {},
        version: str | None = None,
    ) -> None:
        """``workers`` are by kind. ``check_runner`` and ``stop_containers`` are given a run ID.

        ``secrets`` are removed from all that is recorded or stored. ``report`` gets one
        line for each change of state and each reading of the quota that is not ok.
        A ``read_quota`` is given the five-hour and the week threshold. ``clock`` counts the
        seconds of a run and of a wait, which is made of calls of ``sleep``. ``log_parts`` names
        by kind, also of kinds that were not built, the folder of the clone that holds the logs.
        ``version`` is that of the code that runs, and is recorded with each run.
        """
        self.store, self.repo, self.data = store, Path(repo), Path(data)
        self.workers, self.check_runner = dict(workers), check_runner
        self.stop_containers, self.sleep = stop_containers, sleep
        self.secrets, self.report, self.clock = list(secrets), report, clock
        self.log_parts = dict(log_parts)
        self.version = version
        self.unrecovered: dict[str, str] = {}  # task ID: why `recover` left its run open

    def run_task(self, task_id: str) -> State:
        """Run a ready or parked task and return the state it is in afterwards.

        It returns only when a run has ended otherwise than by the plan limit, or the
        task was cancelled. While the plan has too little quota, the task is parked in
        waiting_quota and this waits, without end. READY means that the run was
        interrupted and may be tried again. A task that is final or waits for a human is
        not touched. Call `recover` first. Raises ProjectError, or EngineError for a kind
        of worker that was not built, before anything is changed.
        """
        task = self.store.task(task_id)
        project = None
        if task.state not in (*FINAL_STATES, State.WAITING_HUMAN):
            if task.state not in (State.READY, State.WAITING_QUOTA):
                raise EngineError(f"task {task_id} is {task.state}: recover first")
            project = load_project(self.repo, task.base_commit).for_task(task.worker)
            for kind in project.kinds():
                if kind not in self.workers:
                    raise EngineError(
                        f"task {task_id} needs a worker of kind {kind!r}, which was not built"
                    )
        self._settle(task_id)
        task = self.store.task(task_id)
        if task.state in FINAL_STATES or task.state == State.WAITING_HUMAN:
            return task.state
        roles = self._quota_roles(task)
        limit_hit = False
        while self._wait_for_quota(task_id, project, roles, pause=limit_hit):
            self._attempt(task, project)
            self._settle(task_id)
            if self.store.task(task_id).state != State.WAITING_QUOTA:
                break
            limit_hit = True  # the reading may not show the limit: do not spin
        return self.store.task(task_id).state

    def _attempt(self, task: Task, project: Project) -> None:
        """Make one run of a ready task."""
        coder = project.worker(Role.CODER)
        model = None if coder.script is not None else task.coder_model or coder.model
        run_id = self.store.start_run(
            task.id, model=model, kind=coder.kind, botbattery=self.version,
            script=coder.script,
        )
        with self._recorder(run_id) as recorder:
            run = _Run(
                task, run_id, State.PREPARING, recorder, model=model or "",
                project=project, script=coder.script,
            )
            with self._stopping_on_failure(run):
                self._record(run, "state", {"from": State.READY, "to": State.PREPARING})
                self.report(f"{task.id}: {State.PREPARING}")
                self._end(run, self._outcome(run, self._drive))

    def _quota_roles(self, task: Task) -> tuple[Role, ...]:
        """Return the roles whose quota a run of the task needs."""
        try:
            contract = load_contract(self.repo, task.base_commit, task.contract)
        except ContractError:  # the run rejects the task
            return Role.CODER, Role.REVIEWER
        return (Role.CODER, Role.REVIEWER) if contract.ai_review else (Role.CODER,)

    def _wait_for_quota(
        self, task_id: str, project: Project, roles: Sequence[Role], *, pause: bool
    ) -> bool:
        """Wait until a run of the task may start and it is ready. False if cancelled.

        With ``pause``, one interval passes before the first reading.
        """
        interval = project.quota.interval_seconds
        if pause:
            self._pause(task_id, interval)
        while not self.store.cancel_requested(task_id):
            ok, text = self._read_quota(task_id, project, roles)
            if self.store.cancel_requested(task_id):
                break
            state = self.store.task(task_id).state
            if ok:
                if state == State.WAITING_QUOTA:
                    self._shift(task_id, state, State.READY, f"there is quota again: {text}")
                return True
            if state == State.READY:
                self._shift(task_id, state, State.WAITING_QUOTA, text)
            else:  # parked already: no new event
                self.report(f"{task_id}: {state} ({redact(text, self.secrets)})")
            self._pause(task_id, interval)
        self._settle(task_id)
        return False

    def _read_quota(
        self, task_id: str, project: Project, roles: Sequence[Role]
    ) -> tuple[bool, str]:
        """Read the quota of each kind that fills ``roles``, up to the first that is not ok.

        Return whether all are ok, and the text of the one that is not, or of all. A cancel
        ends the reading too. A kind without a quota is left out.
        """
        filled = [project.worker(role) for role in roles]
        kinds = list(dict.fromkeys(worker.kind for worker in filled))
        texts = []
        for kind in kinds:
            if texts and self.store.cancel_requested(task_id):
                break
            if (read_quota := self.workers[kind].read_quota) is None:
                continue
            same = [worker for worker in filled if worker.kind == kind]
            reading = read_quota(
                max(worker.five_hour for worker in same), max(worker.week for worker in same)
            )
            text = format_reading(reading)
            if len(project.kinds()) > 1:
                text = f"{kind}: {text}"
            if reading.status != "ok":
                return False, text
            texts.append(text)
        return True, "; ".join(texts)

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
            done += self._recover_task(task, known)
        for kind in ("clones", "judges"):
            folder = self.data / kind
            if folder.is_dir():
                done += [
                    f"unknown folder, left as it is: {path}"
                    for path in sorted(folder.iterdir()) if path.name not in known
                ]
        return done

    def _recover_task(self, task: Task, known: set[str]) -> list[str]:
        """Recover the runs of one task and add their IDs to ``known``."""
        done: list[str] = []
        runs = self.store.runs(task.id)
        known.update(run.id for run in runs)
        # A review comes first: it works in a copy of its coder's workspace.
        for run in runs:
            if run.role == Role.REVIEWER and run.ended_at is None:
                try:
                    self._recover_review(task, run)
                except (WorkspaceError, DockerError, OSError) as error:
                    return [self._unrecovered(task, run.id, error)]
                done.append(f"{task.id}: ended the review {run.id}, which was interrupted")
        for run in self.store.runs(task.id):
            try:
                if run.ended_at is None:
                    self._resume(self.store.task(task.id), run)
                    state = self.store.task(task.id).state
                    done.append(f"{task.id}: recovered run {run.id}, the task is {state}")
                else:
                    done += self._sweep(task, run.id)
            except (WorkspaceError, DockerError, OSError) as error:
                done.append(self._unrecovered(task, run.id, error))
        known.update(run.id for run in self.store.runs(task.id))  # reviews started now
        return done + self._settle(task.id)

    def _unrecovered(self, task: Task, run_id: str, error: Exception) -> str:
        """Note a run that cannot be recovered and return the line that says so."""
        reason = redact(str(error), self.secrets)
        if self.store.run(run_id).ended_at is None:
            self.unrecovered[task.id] = reason
        return (
            f"{task.id}: run {run_id} could not be recovered and is left as it is: {reason}"
        )

    # One method per state.

    def _drive(self, run: _Run) -> None:
        self._prepare(run)
        self._work(run)
        while True:
            problems, failing = self._check(run)
            if problems or failing:
                self._repair(run, problems, failing)
                continue
            if not run.contract.ai_review:
                break
            answer = self._judge(run)
            if answer.answer == "approve":
                break
            self._repair_after_review(run, answer)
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
        if run.script is not None:  # the clone holds the same file, and that one is run
            read_committed(
                run.workspace.judge, task.base_commit, run.script, "script",
                limit=MAX_SCRIPT_BYTES,
            )

    def _work(self, run: _Run) -> None:
        self._stop_if_cancelled(run)
        self._move(run, State.WORKING, "the worker starts")
        run.deadline = self.clock() + run.limits.minutes * 60
        spec = WorkerSpec(
            run.id, run.workspace.clone, WORK_DIR, run.model, run.limits,
            idle_seconds=self._idle_seconds(run), message=run.contract.message,
            script=run.script,
        )
        try:
            worker = self.workers[run.project.worker(Role.CODER).kind].worker
            run.session = worker.start(spec, self._handlers(run))
        except WorkerError as error:
            self._raise_fatal(run)
            self._stop_if_cancelled(run)
            raise _End(State.READY, f"the worker did not start: {error}") from error
        self._raise_fatal(run)
        self._record_image(run)
        self._turn(run, self._first_prompt(run))

    def _record_image(self, run: _Run) -> None:
        """Store what the started worker of a run runs in, if its session says it."""
        if image := getattr(run.session, "image", None):
            self.store.set_image(run.id, image)

    def _idle_seconds(self, run: _Run) -> int:
        """Return how long the coder's session may wait for checks and reviews."""
        repairs, contract = run.project.repairs, run.contract
        checks = sum(2 * (check.timeout_seconds + 60) for check in contract.checks)
        reviews = (1 + repairs.review) * 2 * (contract.limits.minutes * 60 + 120)
        return _IDLE_SECONDS + (1 + repairs.checks + repairs.review) * checks + reviews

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
        if run.script is not None:  # the same script on the same input would do the same
            raise _End(State.REJECTED, f"not right, and a script makes no repair: {summary}")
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

    def _repair_after_review(self, run: _Run, answer: Review) -> None:
        objection = f"review {answer.run_id} asks for changes"
        if run.script is not None:
            raise _End(State.REJECTED, f"{objection}, and a script makes no repair")
        allowed = run.project.repairs.review
        if self.store.run(run.id).review_repairs >= allowed:
            verdict = (
                "still, after the repair" if allowed else "and the project allows no repair"
            )
            raise _End(State.REJECTED, f"{objection} {verdict}")
        if spent := self._spent_limit(run):
            raise _End(State.REJECTED, f"{spent}, so there is no repair: {objection}")
        self._move(run, State.WORKING, f"one repair: {objection}")
        self._turn(run, review.repair_prompt(answer.findings))

    def _commit(self, run: _Run) -> None:
        self._stop_if_cancelled(run)
        plan = run.workspace.commit_plan(
            run.checked.tree, f"{run.task.title}\n\n{run.checked.summary}", run.id,
            run.task.id,
        )
        self.store.set_commit_plan(run.id, plan)
        reason = (
            "the work passed" if run.contract.ai_review
            else "the checks passed; the contract asks for no AI review"
        )
        self._move(run, State.COMMITTING, reason)
        self._publish(run)

    def _publish(self, run: _Run) -> None:
        """Commit the stored plan; doing it again gives the same commit."""
        try:
            plan = self.store.commit_plan(run.id)
            run.commit = run.workspace.commit(plan, run.task.branch)
        except BranchTaken as error:
            raise _End(State.REJECTED, str(error)) from error

    # The review.

    def _judge(self, run: _Run) -> Review:
        """Have the checked tree reviewed; a review without an answer is replaced once."""
        if run.state != State.REVIEWING:
            self._move(run, State.REVIEWING, "a reviewer judges the work")
        start = self.clock()
        for last in (False, True):
            self._stop_if_cancelled(run)
            review_id, verdict, reason, stop = self._one_review(run)
            if verdict == Verdict.ACCEPTED:
                run.deadline += self.clock() - start  # the coder waited, it did not work
                return self.store.latest_review(review_id)
            if verdict == Verdict.CANCELLED:
                raise _End(State.CANCELLED, "cancelled")
            if stop == StopReason.PLAN_LIMIT:
                raise self._plan_limit(run)
            text = f"review {review_id}: {reason}"
            if verdict == Verdict.REJECTED:
                raise _End(State.REJECTED, text)
            if last:
                raise _End(State.READY, f"two reviews gave no answer; {text}")
        raise AssertionError("unreachable")

    def _one_review(self, run: _Run) -> tuple[str, Verdict, str, StopReason | None]:
        """Make one reviewer's run, from its start to the removal of its folders."""
        model = run.project.worker(Role.REVIEWER).model
        review_id = self.store.start_review(
            run.id, model=model, kind=run.project.worker(Role.REVIEWER).kind,
            botbattery=self.version,
        )
        with self._recorder(review_id) as recorder:
            judge = _Run(
                run.task, review_id, State.REVIEWING, recorder, Role.REVIEWER, model,
                run.project, contract=run.contract, limits=run.contract.limits,
                checked=run.checked,
            )
            with self._stopping_on_failure(judge):
                self._record(
                    judge, "review.start", {"judged_run": run.id, "tree": run.checked.tree}
                )
                self.report(f"{run.task.id}: review {review_id} starts")
                stop, failure = None, ""
                try:
                    stop = self._ask(run, judge)
                except (WorkspaceError, WorkerError) as error:
                    failure = str(error)
                verdict, reason = self._review_verdict(judge, stop, failure)
                self._close_review(judge, verdict, reason)
        return review_id, verdict, reason, stop

    def _ask(self, run: _Run, judge: _Run) -> StopReason:
        """Start a reviewer on a copy of the checked tree and prompt it once."""
        commit = run.workspace.review_commit(run.checked.tree)
        judge.workspace = Workspace.create(run.workspace.judge, self.data, judge.id, commit)
        spec = WorkerSpec(
            judge.id, judge.workspace.clone, WORK_DIR, judge.model, judge.limits,
            role=Role.REVIEWER,
        )
        judge.deadline = self.clock() + judge.limits.minutes * 60
        try:
            worker = self.workers[run.project.worker(Role.REVIEWER).kind].worker
            judge.session = worker.start(spec, self._handlers(judge))
        finally:
            self._raise_fatal(judge)
        self._record_image(judge)
        text = self._review_prompt(run)
        if self.store.cancel_requested(run.task.id):
            return StopReason.CANCELLED
        return self._prompt(judge, text).stop_reason

    def _review_verdict(
        self, judge: _Run, stop: StopReason | None, failure: str
    ) -> tuple[Verdict, str]:
        """Say how a review ends. ``stop`` is None if ``failure`` kept it from ending."""
        if self.store.cancel_requested(judge.task.id):
            return Verdict.CANCELLED, "cancelled"
        if stop == StopReason.PLAN_LIMIT:
            return Verdict.INTERRUPTED, "the plan limit was reached"
        if stop in _LIMIT_REASONS:
            return Verdict.REJECTED, _LIMIT_REASONS[stop]
        answer = self.store.latest_review(judge.id)
        if stop == StopReason.FINISHED and answer:
            return Verdict.ACCEPTED, f"the reviewer answered: {answer.answer}"
        return Verdict.INTERRUPTED, f"the reviewer gave no answer: {failure or stop}"

    def _close_review(self, judge: _Run, verdict: Verdict, reason: str) -> None:
        """Stop the reviewer, keep its logs, end its run and remove its folders."""
        if judge.session is not None:
            judge.session.close()
            judge.session = None
        self.stop_containers(judge.id)
        # Only the paths are needed: nothing but the logs is read from the clone.
        workspace = Workspace(self.repo, self.data, judge.id, judge.task.base_commit)
        reason = redact(reason, self.secrets)[:_MAX_REASON]
        saved = True
        if workspace.judge.is_dir():
            try:
                if workspace.clone.is_dir():
                    self._save_logs(judge, workspace)
                workspace.mark_saved()
            except (WorkspaceError, OSError) as error:
                saved = False
                reason += f"; the clone is kept at {workspace.clone} ({error})"
        answer = self.store.latest_review(judge.id)
        self._record(
            judge, "review.end",
            {"verdict": verdict, "reason": reason, "answer": answer and answer.answer},
        )
        judge.recorder.sync()
        self.store.end_review(judge.id, verdict, reason, turns=judge.turns)
        said = f"{verdict} ({reason})"
        if verdict == Verdict.ACCEPTED:
            said = f"{answer.answer}, {len(answer.findings)} findings"
        self.report(f"{judge.task.id}: review {judge.id}: {said}")
        if saved:
            self._remove(judge, workspace)

    def _review_prompt(self, run: _Run) -> str:
        """Return the reviewer's brief, without secrets."""

        def clean(text: str) -> str:
            return redact(text, self.secrets)

        def diff(old: str) -> tuple[str, bool]:
            text, cut = run.workspace.diff(old, run.checked.tree, _DIFF_READ)
            return clean(text), cut

        contract, findings, since = run.contract, None, None
        if previous := self.store.last_answered_review(run.id):
            findings = [self._redacted(finding) for finding in previous.findings]
            since = diff(previous.tree)
        return review.review_prompt(
            title=clean(run.task.title),
            prompt=clean(run.task.prompt),
            protected=[clean(path) for path in (".harness/**", *contract.protected)],
            checks=[
                (clean(check.name), clean(" ".join(check.command))) for check in contract.checks
            ],
            files=[clean(name) for name in run.workspace.changed_files(run.checked.tree)],
            diff=diff(run.task.base_commit),
            summary=clean(run.checked.summary),
            findings=findings,
            since=since,
            message=self._redacted_message(run.checked.message),
        )

    def _redacted_message(self, message: dict[str, Any]) -> dict[str, Any]:
        """Return the message without secrets in its texts, those of lists included."""

        def clean(value: Any) -> Any:
            if isinstance(value, list):
                return [clean(item) for item in value]
            return redact(value, self.secrets) if isinstance(value, str) else value

        return {name: clean(value) for name, value in message.items()}

    def _redacted(self, finding: dict[str, Any]) -> dict[str, Any]:
        return finding | {
            name: redact(finding[name], self.secrets)
            for name in ("file", "text") if finding[name] is not None
        }

    def _plan_limit(self, run: _Run) -> _End:
        """Say how a run ends at the plan limit: parked, or for a human after too many."""
        rounds = 1
        for event in reversed(self.store.events(run.task.id)):
            if event.from_state == State.WAITING_HUMAN or (
                event.to_state == State.READY and event.from_state in _RUNNING_STATES
            ):
                break
            # A wait because of a reading has no run and does not count.
            rounds += event.to_state == State.WAITING_QUOTA and event.run_id is not None
        if rounds < run.project.quota.plan_limit_rounds:
            return _End(State.WAITING_QUOTA, "the plan limit was reached")
        return _End(
            State.WAITING_HUMAN, f"the plan limit ended {rounds} runs in a row",
            interrupted=True,
        )

    # The end of a run.

    def _outcome(self, run: _Run, steps: Callable[[_Run], None]) -> _End:
        """Do the steps and return how the run ends."""
        try:
            steps(run)
        except _End as end:
            if end.state == State.REJECTED and run.state in _JUDGED_STATES:
                return _End(State.WAITING_HUMAN, end.reason)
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
        # Cleaned first: a character that is removed later may split a secret.
        reason = redact(clean_output(end.reason), self.secrets)[:_MAX_REASON]  # no cut secret
        saved, ref = True, None
        if workspace.judge.is_dir():
            try:
                if run.state != State.PREPARING:  # else no worker has run
                    workspace = Workspace.reopen(
                        self.repo, self.data, run.id, run.task.base_commit
                    )
                    if end.state != State.ACCEPTED and (ref := workspace.salvage()):
                        reason += f"; the work is saved at {ref}"
                    self._save_logs(run, workspace)
                workspace.mark_saved()
            except (WorkspaceError, OSError) as error:
                saved = False
                reason += f"; the clone is kept at {workspace.clone} ({error})"
        if end.state == State.ACCEPTED and self.store.cancel_requested(run.task.id):
            reason += "; the cancel request came too late and was ignored"
        self._move(run, end.state, reason, interrupted=end.interrupted)
        if end.state in (State.REJECTED, State.WAITING_HUMAN):
            self._say_what_was_refused(run, ref)
        if saved:
            self._remove(run, workspace)

    def _say_what_was_refused(self, run: _Run, ref: str | None) -> None:
        """Report what the last review asked for, and how to see the saved work."""
        if answer := self.store.last_answered_review(run.id):
            self.report(f"{run.task.id}: review {answer.run_id} asked for:")
            for finding in answer.findings:
                line = clean_output(review.finding_line(finding))  # may split a secret
                self.report(redact(f"- {line}", self.secrets))
        if ref:
            self.report(f"{run.task.id}: see the saved work with: git show {ref}")

    def _save_logs(self, run: _Run, workspace: Workspace) -> None:
        project = run.project
        if project is None:  # in recovery: read only to learn the kind
            try:
                project = load_project(self.repo, run.task.base_commit).for_task(run.task.worker)
            except ProjectError as error:
                self._record(run, "logs", {"skipped": str(error)})
                return
        kind = project.worker(run.role).kind
        parts = self.log_parts.get(kind)
        if not parts:
            self._record(run, "logs", {"skipped": f"no folder of logs is known of kind {kind!r}"})
            return
        logs = self.data / "runs" / run.id / "logs"
        _remove_copy(logs)  # an earlier, killed run of this step may have left one
        report = workspace.copy_logs(parts, logs, self.secrets)
        self._record(run, "logs", asdict(report))

    def _remove(self, run: _Run, workspace: Workspace) -> None:
        try:
            workspace.remove()
        except WorkspaceError as error:
            self._record(run, "cleanup.failed", str(error))
            self.report(f"{run.task.id}: not removed, will be tried again: {error}")

    # Recovery.

    def _recover_review(self, task: Task, run: Run) -> None:
        """End a review that has no end: its reviewer is gone with the harness."""
        with self._recorder(run.id) as recorder:
            judge = _Run(
                task, run.id, State.REVIEWING, recorder, Role.REVIEWER, run.model,
                turns=run.turns,
            )
            with self._stopping_on_failure(judge):
                self._record(judge, "recovery", {"state": task.state})
                self._close_review(
                    judge, Verdict.INTERRUPTED, "the harness stopped during the review"
                )

    def _resume(self, task: Task, stored: Run) -> None:
        """Bring a run that has no end to one, according to the state it was left in."""
        with self._recorder(stored.id) as recorder:
            run = _Run(
                task, stored.id, task.state, recorder, model=stored.model or "",
                turns=stored.turns, script=stored.script,
            )
            with self._stopping_on_failure(run):
                self._record(run, "recovery", {"state": task.state})
                self.stop_containers(run.id)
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
        if run.state not in (State.CHECKING, State.REVIEWING):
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
        try:
            project = load_project(run.workspace.judge, task.base_commit)
            run.project = project.for_task(task.worker)
        except ProjectError as error:
            raise interrupted from error
        kind = run.project.worker(Role.REVIEWER).kind
        # built for another task, with another project file
        if run.contract.ai_review and kind not in self.workers:
            reason = f"{interrupted.reason}, and no worker of kind {kind!r} was built"
            raise _End(State.READY, reason)
        if run.state == State.CHECKING:
            results = self._run_checks(run)
            self._stop_if_cancelled(run)
            if any(result.status != CheckStatus.PASSED for result in results):
                raise interrupted
        if run.contract.ai_review and self._judge(run).answer != "approve":
            raise _End(
                State.READY,
                "the reviewer asks for changes, and the coder's session is gone",
            )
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
        if run.script is not None:
            task = run.task
            return json.dumps({
                "version": 1, "task": task.id, "title": task.title, "prompt": task.prompt,
                "contract": task.contract, "contract_version": contract.version,
            })
        checks = "\n".join(
            f"- {check.name}: {' '.join(check.command)}" for check in contract.checks
        )
        protected = ", ".join([".harness/**", *contract.protected])
        message = (
            "- In `message` of submit, give the fields that its schema describes.\n"
            if contract.message else ""
        )
        no_change = (
            "" if contract.files_must_change else
            "- This task may be done without changing a file. If you change none, "
            "files_changed is an empty list.\n"
        )
        return (
            f"{run.task.title}\n\n{run.task.prompt}\n\n"
            "Rules:\n"
            f"- Work in {WORK_DIR}.\n"
            "- Do not commit: the harness commits.\n"
            f"- Do not change these protected paths: {protected}\n"
            "- When you are done, or cannot do the task, call the submit tool with "
            f"contract_version {contract.version}.\n"
            "- In `decisions` of submit, name each choice the task did not settle, and why.\n"
            f"{message}"
            f"{no_change}"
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
        """Prompt the coder once. Returns only if it finished and claims to be done."""
        self._stop_if_cancelled(run)
        if spent := self._spent_limit(run):
            raise _End(State.REJECTED, spent)
        try:
            result = self._prompt(run, text)
        except WorkerError as error:
            state = State.REJECTED if run.answered else State.READY
            raise _End(state, f"the worker failed: {error}") from error
        self._stop_if_cancelled(run)
        stop = result.stop_reason
        if stop == StopReason.CANCELLED:
            raise _End(State.CANCELLED, "cancelled")
        if stop == StopReason.PLAN_LIMIT:
            raise self._plan_limit(run)
        if stop in _LIMIT_REASONS:
            raise _End(State.REJECTED, _LIMIT_REASONS[stop])
        if stop == StopReason.FAILED:
            raise _End(State.REJECTED, f"the worker failed: {result.text}")
        if stop == StopReason.DIED and not run.answered:
            raise _End(State.READY, "the worker died before it answered")
        if stop != StopReason.FINISHED:
            raise _End(State.REJECTED, f"the worker ended with: {stop}")
        run.answered = True
        receipt = self.store.latest_receipt(run.id)
        if receipt is not None and receipt.outcome == "blocked":
            raise _End(State.REJECTED, f"the worker is blocked: {receipt.summary}")

    def _prompt(self, run: _Run, text: str) -> TurnResult:
        """Prompt the run's session within its limits, and record and count the turn."""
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
        except WorkerError:
            self._raise_fatal(run)
            raise
        finally:
            run.prompting = False
        self._raise_fatal(run)
        cut_off = result.stop_reason in (StopReason.DIED, StopReason.PROTOCOL_ERROR)
        if result.usage is not None:
            self._count(
                run, result.usage, cost=result.cost,
                complete=result.complete and not cut_off,
            )
        run.turns = min(run.turns + result.turns, run.limits.turns)
        self._record(run, "turn", asdict(result))
        return result

    def _count(
        self, run: _Run, usage: Usage, *, cost: float | None = None, complete: bool
    ) -> None:
        """Store what the current turn has used so far, in place of what was stored."""
        if run.script is not None:
            return  # a script uses no tokens
        self.store.add_usage(
            run.id, turn=run.prompts, input_tokens=usage.input, output_tokens=usage.output,
            cache_read=usage.cache_read, cache_write=usage.cache_write,
            model=run.model, cost=cost, complete=complete,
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
            decide = self.workers[run.project.worker(run.role).kind].decide
            allowed = decide(name, tool_input, workspace_root=WORK_DIR, in_container=True)
            self._record(
                run, "permission", {"tool": name, "input": tool_input, "allowed": allowed}
            )
            return allowed

        def submit(arguments: Any) -> dict:
            run.answered |= run.prompting
            self._record(run, "submit.arguments", arguments)
            take = self._take_work if run.role == Role.CODER else self._take_review
            result = take(run, arguments)
            if isinstance(result, gate.Refused):
                answer = {"accepted": False, "violations": result.violations}
            else:
                answer = {"accepted": True}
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

    def _take_work(self, run: _Run, arguments: Any) -> gate.Accepted | gate.Refused:
        """Judge a coder's submission and store its receipt."""
        result = gate.submit(arguments, run.workspace, run.contract)
        if isinstance(result, gate.Accepted):
            fields = asdict(result)
            fields["summary"] = redact(result.summary, self.secrets)
            fields["files"] = [redact(name, self.secrets) for name in result.files]
            fields["decisions"] = [redact(text, self.secrets) for text in result.decisions]
            fields["message"] = self._redacted_message(result.message)
            self.store.add_receipt(run.id, **fields)
        return result

    def _take_review(self, run: _Run, arguments: Any) -> review.Answer | gate.Refused:
        """Judge a reviewer's submission and store it."""
        result = review.submit(arguments)
        if isinstance(result, review.Answer):
            findings = [self._redacted(finding) for finding in result.findings]
            self.store.add_review(
                run.id, tree=run.checked.tree, answer=result.answer, findings=findings
            )
        return result

    # Small things.

    def _run_checks(self, run: _Run) -> list[CheckResult]:
        stored = self.store.run(run.id)
        number = 1 + stored.check_repairs + stored.review_repairs
        results = run_checks(
            self.check_runner(run.id), run.workspace, run.checked.tree, run.contract,
            self.data / "runs" / run.id / f"checks-{number}",
        )
        for result in results:
            self._record(run, "check", asdict(result) | {"output_path": str(result.output_path)})
        return results

    def _move(
        self, run: _Run, to_state: State, reason: str, *, interrupted: bool = False
    ) -> None:
        """Change the state of the run's task. The transcript is on disk before."""
        reason = redact(reason, self.secrets)
        self._record(run, "state", {"from": run.state, "to": to_state, "reason": reason})
        run.recorder.sync()
        repairs = 0
        if run.project:  # the allowance of what is repaired now
            allowed = run.project.repairs
            repairs = allowed.review if run.state == State.REVIEWING else allowed.checks
        self.store.transition(
            run.task.id, run.state, to_state, reason, turns=run.turns, repairs=repairs,
            interrupted=interrupted, commit=run.commit if to_state == State.ACCEPTED else None,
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
            # ACP keeps the names that start with `_` for extensions.
            and isinstance(method := data.get("method"), str)
            and (method == "session/update" or method.startswith("_"))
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
