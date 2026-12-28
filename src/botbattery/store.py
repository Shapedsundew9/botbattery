"""SQLite state of the harness: tasks, runs, events, receipts, commit plans and usage.

Every change is one transaction and is on disk when the call returns. A task changes state
only through `Store.transition`, which also opens and closes its run, so a crash can never
leave a final task with an open run or a working task without one.
"""

import contextlib
import fcntl
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import astuple, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Self


class State(StrEnum):
    """State of a task."""

    READY = "ready"
    PREPARING = "preparing"
    WORKING = "working"
    CHECKING = "checking"
    REVIEWING = "reviewing"
    COMMITTING = "committing"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    WAITING_HUMAN = "waiting_human"
    WAITING_QUOTA = "waiting_quota"  # parked until the plan has quota again


class Role(StrEnum):
    """What the worker of a run does."""

    CODER = "coder"
    REVIEWER = "reviewer"


class PhaseState(StrEnum):
    """State of a phase."""

    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_HUMAN = "waiting_human"
    FINISHING = "finishing"  # its branch is being created
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class Verdict(StrEnum):
    """How a run ended."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"


TRANSITIONS: dict[State, frozenset[State]] = {
    State.READY: frozenset(
        {State.PREPARING, State.CANCELLED, State.WAITING_HUMAN, State.WAITING_QUOTA}
    ),
    State.PREPARING: frozenset(
        {State.WORKING, State.READY, State.REJECTED, State.CANCELLED}
    ),
    State.WORKING: frozenset(
        {
            State.CHECKING,
            State.READY,
            State.CANCELLED,
            State.WAITING_QUOTA,
            State.WAITING_HUMAN,
        }
    ),
    State.CHECKING: frozenset(
        {
            State.REVIEWING,
            # Without a review. The engine decides: only if the contract of the task's
            # base commit says `ai_review = false`.
            State.COMMITTING,
            State.WORKING,  # a repair
            State.READY,
            State.REJECTED,
            State.CANCELLED,
            State.WAITING_HUMAN,
        }
    ),
    State.REVIEWING: frozenset(
        {
            State.COMMITTING,
            State.WORKING,  # a repair
            State.READY,
            State.REJECTED,
            State.CANCELLED,
            State.WAITING_HUMAN,
            State.WAITING_QUOTA,
        }
    ),
    State.COMMITTING: frozenset({State.ACCEPTED, State.REJECTED}),
    State.WAITING_HUMAN: frozenset({State.READY, State.CANCELLED}),
    State.WAITING_QUOTA: frozenset({State.READY, State.CANCELLED}),
}
FINAL_STATES = frozenset({State.ACCEPTED, State.REJECTED, State.CANCELLED})

# The state a task moves to when its run ends with a verdict, and the reverse.
_STATE_AFTER = {
    Verdict.ACCEPTED: State.ACCEPTED,
    Verdict.REJECTED: State.REJECTED,
    Verdict.INTERRUPTED: State.READY,
    Verdict.CANCELLED: State.CANCELLED,
}
_VERDICT_OF = {state: verdict for verdict, state in _STATE_AFTER.items()}

# A run that is refused from one of these states waits for a human.
_REFUSED_WAITS = frozenset({State.WORKING, State.CHECKING, State.REVIEWING})

PHASE_TRANSITIONS: dict[PhaseState, frozenset[PhaseState]] = {
    PhaseState.RUNNING: frozenset(
        {
            PhaseState.WAITING_APPROVAL,
            PhaseState.WAITING_HUMAN,
            PhaseState.FINISHING,
            PhaseState.REJECTED,
        }
    ),
    PhaseState.WAITING_APPROVAL: frozenset({PhaseState.RUNNING}),
    PhaseState.WAITING_HUMAN: frozenset({PhaseState.RUNNING}),
    PhaseState.FINISHING: frozenset({PhaseState.ACCEPTED, PhaseState.WAITING_HUMAN}),
}

_APPLICATION_ID = 0x626F7462  # "botb": marks a database file as ours
_SCHEMA_VERSION = 10
_BUSY_SECONDS = 5.0
_CANCEL_BUSY_SECONDS = 2.0
_HEADER_BYTES = 100  # SQLite overwrites a shorter file as if it were empty

# Version 1. Never change it: a change is a new step in `_STEPS`.
_SCHEMA = (
    """CREATE TABLE tasks (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        base_commit TEXT NOT NULL,
        contract TEXT NOT NULL,
        prompt TEXT NOT NULL,
        branch TEXT NOT NULL,
        limits TEXT NOT NULL,
        state TEXT NOT NULL,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks (id),
        started_at TEXT NOT NULL,
        ended_at TEXT,
        verdict TEXT,
        reason TEXT,
        repair_used INTEGER NOT NULL DEFAULT 0,
        turns INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE UNIQUE INDEX one_open_run ON runs (task_id) WHERE ended_at IS NULL",
    """CREATE TRIGGER runs_are_kept BEFORE DELETE ON runs
        BEGIN SELECT RAISE(ABORT, 'runs are never deleted'); END""",
    """CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks (id),
        run_id TEXT REFERENCES runs (id),
        time TEXT NOT NULL,
        from_state TEXT NOT NULL,
        to_state TEXT NOT NULL,
        reason TEXT NOT NULL
    )""",
    """CREATE TABLE receipts (
        id INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs (id),
        time TEXT NOT NULL,
        tree TEXT NOT NULL,
        base TEXT NOT NULL,
        outcome TEXT NOT NULL,
        summary TEXT NOT NULL,
        files TEXT NOT NULL,
        contract_version TEXT NOT NULL
    )""",
    """CREATE TRIGGER receipts_are_fixed BEFORE UPDATE ON receipts
        BEGIN SELECT RAISE(ABORT, 'receipts are never changed'); END""",
    """CREATE TRIGGER receipts_are_kept BEFORE DELETE ON receipts
        BEGIN SELECT RAISE(ABORT, 'receipts are never deleted'); END""",
    """CREATE TABLE commit_plans (
        run_id TEXT PRIMARY KEY REFERENCES runs (id),
        fields TEXT NOT NULL
    )""",
    """CREATE TABLE usage (
        id INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs (id),
        turn INTEGER NOT NULL,
        input_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL,
        cache_read INTEGER NOT NULL,
        cache_write INTEGER NOT NULL,
        model TEXT NOT NULL
    )""",
    f"PRAGMA application_id = {_APPLICATION_ID}",
    "PRAGMA user_version = 1",
)

# Step n, counted from 1, brings version n to n + 1.
_STEPS: tuple[tuple[str, ...], ...] = (
    (
        "ALTER TABLE runs ADD COLUMN role TEXT NOT NULL DEFAULT 'coder'",
        "ALTER TABLE runs ADD COLUMN model TEXT",
        "UPDATE runs SET model = (SELECT model FROM usage WHERE usage.run_id = runs.id"
        " ORDER BY usage.id DESC LIMIT 1)",
        "ALTER TABLE runs RENAME COLUMN repair_used TO check_repairs",
        "ALTER TABLE usage ADD COLUMN cost REAL",  # USD, null if unknown
        "ALTER TABLE usage ADD COLUMN complete INTEGER NOT NULL DEFAULT 1",
        "CREATE UNIQUE INDEX one_row_per_turn ON usage (run_id, turn)",
    ),
    (
        # A coder's run and the review of its work are open together.
        "DROP INDEX one_open_run",
        "CREATE UNIQUE INDEX one_open_run ON runs (task_id, role) WHERE ended_at IS NULL",
        "ALTER TABLE runs ADD COLUMN review_repairs INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE runs ADD COLUMN judged_run TEXT REFERENCES runs (id)",
        """CREATE TABLE reviews (
            id INTEGER PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs (id),
            time TEXT NOT NULL,
            tree TEXT NOT NULL,
            answer TEXT NOT NULL,
            findings TEXT NOT NULL
        )""",
        """CREATE TRIGGER reviews_are_fixed BEFORE UPDATE ON reviews
            BEGIN SELECT RAISE(ABORT, 'reviews are never changed'); END""",
        """CREATE TRIGGER reviews_are_kept BEFORE DELETE ON reviews
            BEGIN SELECT RAISE(ABORT, 'reviews are never deleted'); END""",
    ),
    (
        "ALTER TABLE tasks ADD COLUMN commit_id TEXT",  # null until accepted
        "ALTER TABLE receipts ADD COLUMN decisions TEXT NOT NULL DEFAULT '[]'",
        """CREATE TABLE phases (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            path TEXT NOT NULL,
            base_commit TEXT NOT NULL,
            approval TEXT NOT NULL,
            branch TEXT NOT NULL,
            state TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            approved INTEGER NOT NULL DEFAULT 0,
            starts INTEGER NOT NULL DEFAULT 1,
            continues INTEGER NOT NULL DEFAULT 0,
            commit_id TEXT,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE phase_tasks (
            phase_id TEXT NOT NULL REFERENCES phases (id),
            position INTEGER NOT NULL,
            task_id TEXT NOT NULL UNIQUE,
            PRIMARY KEY (phase_id, position)
        )""",
        """CREATE TABLE phase_events (
            id INTEGER PRIMARY KEY,
            phase_id TEXT NOT NULL REFERENCES phases (id),
            time TEXT NOT NULL,
            from_state TEXT NOT NULL,
            to_state TEXT NOT NULL,
            reason TEXT NOT NULL
        )""",
        """CREATE TABLE phase_checks (
            id INTEGER PRIMARY KEY,
            phase_id TEXT NOT NULL REFERENCES phases (id),
            round INTEGER NOT NULL,
            commit_id TEXT NOT NULL,
            name TEXT NOT NULL,
            status TEXT NOT NULL,
            exit_code INTEGER,
            seconds REAL NOT NULL,
            summary TEXT NOT NULL,
            time TEXT NOT NULL
        )""",
    ),
    (
        # The ledger of token use.
        """CREATE TABLE sources (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            role TEXT NOT NULL,
            parent TEXT REFERENCES sources (id)
        )""",
        """CREATE TABLE shares (
            source_id TEXT NOT NULL REFERENCES sources (id),
            since TEXT NOT NULL,
            until TEXT NOT NULL,
            package TEXT NOT NULL,
            PRIMARY KEY (source_id, since, package)
        )""",
        """CREATE TABLE requests (
            source_id TEXT NOT NULL REFERENCES sources (id),
            number INTEGER NOT NULL,
            time TEXT NOT NULL,
            model TEXT NOT NULL,
            input INTEGER NOT NULL,
            cache_read INTEGER NOT NULL,
            write_5m INTEGER NOT NULL,
            write_1h INTEGER NOT NULL,
            output INTEGER NOT NULL,
            cost REAL,
            PRIMARY KEY (source_id, number)
        )""",
        """CREATE TABLE outputs (
            source_id TEXT NOT NULL REFERENCES sources (id),
            number INTEGER NOT NULL,
            part INTEGER NOT NULL,
            request INTEGER NOT NULL,
            tool TEXT NOT NULL,
            characters INTEGER NOT NULL,
            path TEXT,
            files INTEGER NOT NULL,
            PRIMARY KEY (source_id, number, part)
        )""",
    ),
    (
        # A task that runs another task again, with another model for the coder.
        "ALTER TABLE tasks ADD COLUMN rerun_of TEXT REFERENCES tasks (id)",
        "ALTER TABLE tasks ADD COLUMN coder_model TEXT",
    ),
    (
        # What a run ran on. NULL: not recorded, as for all runs before this step.
        "ALTER TABLE runs ADD COLUMN kind TEXT",
        "ALTER TABLE runs ADD COLUMN image TEXT",
        "ALTER TABLE runs ADD COLUMN botbattery TEXT",
    ),
    ("ALTER TABLE receipts ADD COLUMN message TEXT NOT NULL DEFAULT '{}'",),
    # The worker that a task names. NULL: that of the role, as for all tasks before.
    ("ALTER TABLE tasks ADD COLUMN worker TEXT",),
    # The script of a run of a script, which has no model. NULL: no script.
    ("ALTER TABLE runs ADD COLUMN script TEXT",),
)


class StoreError(Exception):
    """The database could not be opened, read or written."""


class HarnessRunning(StoreError):
    """Another harness process holds the lock."""


class UnknownTask(StoreError):
    """There is no task with this ID."""


class UnknownRun(StoreError):
    """There is no run with this ID."""


class TaskConflict(StoreError):
    """A task with this ID exists with other content, or the ID is taken."""


class UnknownPhase(StoreError):
    """There is no phase with this ID."""


class WrongState(StoreError):
    """The task or run is not in the state the caller expected."""


class BadTransition(StoreError):
    """This change of state is not allowed."""


@dataclass(frozen=True)
class Task:
    """A task as stored."""

    id: str
    title: str
    base_commit: str
    contract: str
    prompt: str
    branch: str
    limits: dict[str, Any]
    state: State
    created_at: str
    commit_id: str | None = None  # of the accepted work
    rerun_of: str | None = None  # the task that this one runs again
    coder_model: str | None = None  # None: that of the project
    worker: str | None = None  # its name; None: that of `roles.coder`


@dataclass(frozen=True)
class Phase:
    """A phase as stored."""

    id: str
    title: str
    path: str  # of the phase file, from the repository root
    base_commit: str
    approval: str
    branch: str
    state: PhaseState
    reason: str
    approved: int  # packages the user let pass
    starts: int
    continues: int
    commit_id: str | None
    created_at: str


@dataclass(frozen=True)
class PhaseCheck:
    """One exit check that ran."""

    round: int
    commit_id: str
    name: str
    status: str
    exit_code: int | None
    seconds: float
    summary: str
    time: str


@dataclass(frozen=True)
class Run:
    """One attempt at a task. It is open while `ended_at` is None."""

    id: str
    task_id: str
    started_at: str
    ended_at: str | None
    verdict: Verdict | None
    reason: str | None
    check_repairs: int
    turns: int
    role: Role
    model: str | None
    review_repairs: int
    judged_run: str | None  # of a review: the coder's run that it judges
    kind: str | None  # of the worker
    image: str | None  # the ID of the image of its container
    botbattery: str | None  # the version of the code that ran it
    script: str | None  # of a script's run, which has no model


@dataclass(frozen=True)
class Event:
    """One change of state of a task."""

    time: str
    run_id: str | None
    from_state: State
    to_state: State
    reason: str


@dataclass(frozen=True)
class Receipt:
    """What one submission of a run held."""

    run_id: str
    time: str
    tree: str
    base: str
    outcome: str
    summary: str
    files: list[str]
    contract_version: str
    decisions: list[str] = field(default_factory=list)
    message: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Review:
    """What one accepted submission of a reviewer held."""

    run_id: str
    time: str
    tree: str
    answer: str
    findings: list[dict[str, Any]]


@dataclass(frozen=True)
class Usage:
    """Token totals and cost of a run.

    ``cost`` is in USD, None when unknown. ``complete`` is False if counts may be missing.
    """

    input_tokens: int
    output_tokens: int
    cache_read: int
    cache_write: int
    cost: float | None = 0.0
    complete: bool = True

    @property
    def total(self) -> int:
        """Return the four token counts together."""
        return self.input_tokens + self.output_tokens + self.cache_read + self.cache_write


@dataclass(frozen=True)
class Source:
    """A log whose token use is in the ledger: a session, a subagent or a run."""

    id: str
    kind: str
    role: str
    parent: str | None


@dataclass(frozen=True)
class Share:
    """A package that shares the cost of a source in ``since <= time < until``."""

    source_id: str
    since: str
    until: str
    package: str


@dataclass(frozen=True)
class LedgerRequest:
    """One request of a source. ``cost`` is in USD, None if the model has no price."""

    number: int
    time: str
    model: str
    input: int
    cache_read: int
    write_5m: int
    write_1h: int
    output: int
    cost: float | None


@dataclass(frozen=True)
class ToolOutput:
    """The result of a tool, or the share of one of the files that its call named."""

    number: int
    part: int
    request: int
    tool: str
    characters: int
    path: str | None
    files: int


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _storable(text: str) -> str:
    """Escape lone surrogates, which SQLite cannot hold; worker text may have them."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


@contextlib.contextmanager
def _database_errors() -> Iterator[None]:
    try:
        yield
    except (sqlite3.Error, OverflowError, UnicodeError) as error:
        raise StoreError(f"database error: {error}") from error


@contextlib.contextmanager
def _transaction(db: sqlite3.Connection) -> Iterator[None]:
    """Run the block as one write transaction: all of it is committed, or nothing."""
    with _database_errors():
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
            db.execute("COMMIT")
        finally:
            if db.in_transaction:
                db.execute("ROLLBACK")


def _connect(path: Path, mode: str, timeout: float = _BUSY_SECONDS) -> sqlite3.Connection:
    """Open the database file with an SQLite URI mode: ro, rw or rwc."""
    with _database_errors():
        db = sqlite3.connect(
            f"{path.as_uri()}?mode={mode}",
            uri=True,
            timeout=timeout,
            isolation_level=None,  # transactions are begun explicitly
        )
    db.row_factory = sqlite3.Row
    return db


def _version(db: sqlite3.Connection, path: Path) -> int:
    """Return the schema version of our database, 0 for a blank one; refuse all else."""
    with _database_errors():
        application = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        objects = db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
    if application == _APPLICATION_ID:
        if not 1 <= version <= _SCHEMA_VERSION:
            age = "newer" if version > _SCHEMA_VERSION else "older"
            raise StoreError(
                f"{path} has schema version {version}, {age} than the supported"
                f" version {_SCHEMA_VERSION}"
            )
        return version
    if application == 0 and version == 0 and objects == 0:
        return 0
    raise StoreError(f"{path} is not a harness database; it was left unchanged")


def _open_existing(
    path: Path, mode: str, timeout: float = _BUSY_SECONDS
) -> sqlite3.Connection:
    """Open a database of the current version; never create or upgrade one."""
    db = _connect(path, mode, timeout)
    try:
        version = _version(db, path)
        if not version:
            raise StoreError(f"{path} holds no harness database yet")
        if version < _SCHEMA_VERSION:
            raise StoreError(
                f"{path} has schema version {version}, older than the supported version"
                f" {_SCHEMA_VERSION}; the next `botbattery run` upgrades it"
            )
    except StoreError:
        db.close()
        raise
    return db


def _sync(path: Path) -> None:
    """Put a file, or the entries of a folder, on disk."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _backup(db: sqlite3.Connection, path: Path, version: int) -> None:
    """Copy the database to `<name>.v<version>.bak`, which is always whole if there.

    SQLite's backup interface also copies what is only in the WAL file so far.
    """
    target = path.with_name(f"{path.name}.v{version}.bak")
    partial = path.with_name(f"{target.name}.part")
    try:
        for suffix in ("", "-journal", "-wal", "-shm"):  # of an earlier, killed backup
            Path(f"{partial}{suffix}").unlink(missing_ok=True)
        with contextlib.closing(sqlite3.connect(partial)) as copy:
            db.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")  # one file, without a WAL
        _sync(partial)
        os.replace(partial, target)
        _sync(path.parent)
    except (sqlite3.Error, OSError) as error:
        raise StoreError(
            f"cannot write the backup {target}, so nothing is upgraded: {error}"
        ) from error


def _bring_up_to_date(db: sqlite3.Connection, path: Path) -> None:
    """Create or upgrade the database, in one transaction. The caller holds the lock."""
    with _database_errors():
        version = _version(db, path)
    if version == _SCHEMA_VERSION:
        return
    if version:
        _backup(db, path, version)
    with _transaction(db):
        if not version:
            for statement in _SCHEMA:
                db.execute(statement)
        for step in _STEPS[max(version, 1) - 1 :]:
            for statement in step:
                db.execute(statement)
        db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


def _lock(path: Path) -> int:
    """Take the single-harness lock and return its file descriptor.

    The kernel drops the lock when the process dies. `os.open` makes the descriptor
    close-on-exec, so programs started by the harness do not keep it.
    """
    try:
        descriptor = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as error:
        raise StoreError(f"cannot open the lock file of {path}: {error}") from error
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        os.close(descriptor)
        raise HarnessRunning(f"another harness is using {path}") from error
    except OSError as error:
        os.close(descriptor)
        raise StoreError(f"cannot lock {path}: {error}") from error
    return descriptor


def request_cancel(path: Path | str, task_id: str) -> bool:
    """Ask the harness to cancel a task; works from another process while it runs.

    Return False if the task is already final, so there is nothing to cancel.
    """
    path = Path(path).resolve()
    db = _open_existing(path, "rw", _CANCEL_BUSY_SECONDS)
    try:
        with _transaction(db):
            row = db.execute(
                "SELECT state FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise UnknownTask(f"no task {task_id!r}")
            if row["state"] in FINAL_STATES:
                return False
            db.execute("UPDATE tasks SET cancel_requested = 1 WHERE id = ?", (task_id,))
        return True
    finally:
        db.close()


class Store:
    """The harness database. Use `open` or `open_readonly`, then `close`."""

    def __init__(self, db: sqlite3.Connection, lock: int | None) -> None:
        self._db = db
        self._lock_descriptor = lock

    @classmethod
    def open(cls, path: Path | str) -> Self:
        """Open for the harness: take the lock, create or upgrade the database if needed.

        An upgrade first writes a backup of the old database next to the file.
        """
        path = Path(path).resolve()
        lock = _lock(path)
        try:
            # Look at an existing file read-only first, so a foreign one is not changed.
            size = path.stat().st_size if path.exists() else 0
            if 0 < size < _HEADER_BYTES:
                raise StoreError(
                    f"{path} is not a harness database; it was left unchanged"
                )
            if size:
                probe = _connect(path, "ro")
                try:
                    _version(probe, path)
                finally:
                    probe.close()
            db = _connect(path, "rwc")
            try:
                with _database_errors():
                    # WAL lets `status` read while the harness writes, without either
                    # blocking the other. FULL syncs the log on every commit.
                    db.execute("PRAGMA journal_mode = WAL")
                    db.execute("PRAGMA synchronous = FULL")
                    db.execute("PRAGMA foreign_keys = ON")
                _bring_up_to_date(db, path)
            except BaseException:
                db.close()
                raise
        except BaseException:
            os.close(lock)
            raise
        return cls(db, lock)

    @classmethod
    def open_readonly(cls, path: Path | str) -> Self:
        """Open to read only: no lock, and it works while a harness runs."""
        return cls(_open_existing(Path(path).resolve(), "ro"), None)

    def close(self) -> None:
        """Close the database and release the lock. Safe to call twice."""
        with _database_errors():
            self._db.close()
        if self._lock_descriptor is not None:
            # Unlock explicitly: a child forked without exec shares the descriptor and
            # would keep the lock. What remains: if the harness dies without `close`,
            # such a child holds the lock until it ends, and a `close` in the child
            # releases the lock of the harness.
            fcntl.flock(self._lock_descriptor, fcntl.LOCK_UN)
            os.close(self._lock_descriptor)
            self._lock_descriptor = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _rows(self, query: str, *values: object) -> list[sqlite3.Row]:
        with _database_errors():
            return self._db.execute(query, values).fetchall()

    def _write(self, query: str, *values: object) -> None:
        with _transaction(self._db):
            self._db.execute(query, values)

    def add_task(
        self,
        task_id: str,
        *,
        title: str,
        base_commit: str,
        contract: str,
        prompt: str,
        branch: str,
        limits: dict[str, Any],
        phase: str | None = None,
        rerun_of: str | None = None,
        coder_model: str | None = None,
        worker: str | None = None,
    ) -> Task:
        """Add a task in state ready.

        The same ID with the same content returns the existing task; other content
        raises `TaskConflict`. So does a new ID that is a phase's, or that a phase
        holds for one of its packages, unless ``phase`` names that phase.
        """
        content = (
            title,
            base_commit,
            contract,
            prompt,
            branch,
            json.dumps(limits, sort_keys=True),
            rerun_of,
            coder_model,
            worker,
        )
        with _transaction(self._db):
            row = self._db.execute(
                "SELECT title, base_commit, contract, prompt, branch, limits, rerun_of,"
                " coder_model, worker FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                if self._db.execute(
                    "SELECT 1 FROM phases WHERE id = ?", (task_id,)
                ).fetchone():
                    raise TaskConflict(f"{task_id!r} is the ID of a phase")
                held = self._db.execute(
                    "SELECT phase_id FROM phase_tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
                if held and held[0] != phase:
                    raise TaskConflict(
                        f"task {task_id!r} is a package of phase {held[0]!r}, which has"
                        " not started it yet"
                    )
                self._db.execute(
                    "INSERT INTO tasks (id, title, base_commit, contract, prompt,"
                    " branch, limits, rerun_of, coder_model, worker, state, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (task_id, *content, State.READY, _now()),
                )
            elif tuple(row) != content:
                raise TaskConflict(f"task {task_id!r} exists with other content")
        return self.task(task_id)

    def task(self, task_id: str) -> Task:
        """Return one task."""
        rows = self._rows("SELECT * FROM tasks WHERE id = ?", task_id)
        if not rows:
            raise UnknownTask(f"no task {task_id!r}")
        return self._to_task(rows[0])

    def tasks(self) -> list[Task]:
        """Return all tasks, oldest first."""
        return [self._to_task(row) for row in self._rows("SELECT * FROM tasks ORDER BY rowid")]

    @staticmethod
    def _to_task(row: sqlite3.Row) -> Task:
        fields = dict(row)
        del fields["cancel_requested"]
        fields["limits"] = json.loads(fields["limits"])
        fields["state"] = State(fields["state"])
        return Task(**fields)

    def cancel_requested(self, task_id: str) -> bool:
        """Return whether someone asked to cancel this task."""
        rows = self._rows("SELECT cancel_requested FROM tasks WHERE id = ?", task_id)
        if not rows:
            raise UnknownTask(f"no task {task_id!r}")
        return bool(rows[0][0])

    def transition(
        self,
        task_id: str,
        from_state: State,
        to_state: State,
        reason: str,
        *,
        turns: int | None = None,
        repairs: int = 1,
        model: str | None = None,
        kind: str | None = None,
        botbattery: str | None = None,
        script: str | None = None,
        interrupted: bool = False,
        commit: str | None = None,
    ) -> str | None:
        """Change the state of a task, with its open runs, in one transaction.

        The run meant here is the coder's. Moving to preparing starts it, with
        ``model``, ``kind`` and ``botbattery``. Moving to ready, accepted, rejected, cancelled, waiting_quota or
        waiting_human ends it, if there is one, and an open review with it. For
        waiting_human its verdict is rejected, or interrupted if ``interrupted``.
        Moving from checking or reviewing back to working uses one repair of that
        cause; the run may have ``repairs`` of them. `turns` sets its turn count.
        ``commit`` is stored as the commit of the task's work.

        Return the ID of the run concerned, or None if the task has no open run.
        Raise `WrongState` or `BadTransition` and change nothing otherwise.
        """
        reason = _storable(reason)
        with _transaction(self._db):
            row = self._db.execute(
                "SELECT state FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise UnknownTask(f"no task {task_id!r}")
            if row["state"] != from_state:
                raise WrongState(
                    f"task {task_id!r} is {row['state']}, not {from_state}"
                )
            if to_state not in TRANSITIONS.get(from_state, ()):
                raise BadTransition(f"{from_state} to {to_state} is not allowed")
            run = self._db.execute(
                "SELECT id, check_repairs, review_repairs FROM runs"
                " WHERE task_id = ? AND ended_at IS NULL AND role = ?",
                (task_id, Role.CODER),
            ).fetchone()
            run_id = run["id"] if run else None
            now = _now()
            if to_state == State.PREPARING:
                run_id = f"run-{secrets.token_hex(6)}"
                self._db.execute(
                    "INSERT INTO runs (id, task_id, started_at, model, kind, botbattery,"
                    " script) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (run_id, task_id, now, *(
                        None if value is None else _storable(value)
                        for value in (model, kind, botbattery, script)
                    )),
                )
            if to_state == State.WORKING and from_state != State.PREPARING:
                column = (
                    "review_repairs" if from_state == State.REVIEWING else "check_repairs"
                )
                if run[column] >= repairs:
                    raise BadTransition(f"run {run_id} has already used its repairs")
                self._db.execute(
                    f"UPDATE runs SET {column} = {column} + 1 WHERE id = ?", (run_id,)
                )
            if turns is not None:
                if run_id is None:
                    raise BadTransition(f"task {task_id!r} has no run to count turns")
                self._db.execute(
                    "UPDATE runs SET turns = ? WHERE id = ?", (turns, run_id)
                )
            verdict = _VERDICT_OF.get(to_state)
            if to_state == State.WAITING_QUOTA:
                verdict = Verdict.INTERRUPTED  # a run that hit the plan limit
            if to_state == State.WAITING_HUMAN:
                verdict = Verdict.INTERRUPTED if interrupted else Verdict.REJECTED
            if verdict:
                review = (
                    Verdict.CANCELLED if to_state == State.CANCELLED
                    else Verdict.INTERRUPTED
                )
                self._db.execute(
                    "UPDATE runs SET ended_at = ?, reason = ?,"
                    " verdict = CASE role WHEN ? THEN ? ELSE ? END"
                    " WHERE task_id = ? AND ended_at IS NULL",
                    (now, reason, Role.CODER, verdict, review, task_id),
                )
            self._db.execute(
                "UPDATE tasks SET state = ?,"
                " cancel_requested = cancel_requested AND ?,"
                " commit_id = coalesce(?, commit_id) WHERE id = ?",
                (to_state, to_state not in FINAL_STATES, commit, task_id),
            )
            self._db.execute(
                "INSERT INTO events (task_id, run_id, time, from_state, to_state,"
                " reason) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, run_id, now, from_state, to_state, reason),
            )
        return run_id

    def start_run(
        self,
        task_id: str,
        reason: str = "run started",
        *,
        model: str | None = None,
        kind: str | None = None,
        botbattery: str | None = None,
        script: str | None = None,
    ) -> str:
        """Start a run of a ready task (ready to preparing) and return its ID."""
        return self.transition(
            task_id, State.READY, State.PREPARING, reason,
            model=model, kind=kind, botbattery=botbattery, script=script,
        )

    def set_image(self, run_id: str, image: str) -> None:
        """Record the image that the worker of an open run was started from."""
        with _transaction(self._db):
            row = self._db.execute(
                "SELECT ended_at FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise UnknownRun(f"no run {run_id!r}")
            if row["ended_at"] is not None:
                raise WrongState(f"run {run_id} has already ended")
            self._db.execute(
                "UPDATE runs SET image = ? WHERE id = ?", (_storable(image), run_id)
            )

    def end_run(self, run_id: str, verdict: Verdict, reason: str) -> None:
        """End a coder's open run and move its task to the state that fits the verdict.

        Work that is refused while worked on, checked or reviewed waits for a human.
        """
        run = self.run(run_id)
        if run.role != Role.CODER:
            raise WrongState(f"run {run_id} is a review: it ends with end_review")
        if run.ended_at is not None:
            raise WrongState(f"run {run_id} has already ended")
        state = self.task(run.task_id).state
        to_state = _STATE_AFTER[verdict]
        if verdict == Verdict.REJECTED and state in _REFUSED_WAITS:
            to_state = State.WAITING_HUMAN
        self.transition(run.task_id, state, to_state, reason)

    def start_review(
        self,
        coder_run_id: str,
        *,
        model: str,
        kind: str | None = None,
        botbattery: str | None = None,
    ) -> str:
        """Start a reviewer's run that judges a coder's open run and return its ID.

        The task must be reviewing and have no open review.
        """
        run_id = f"run-{secrets.token_hex(6)}"
        with _transaction(self._db):
            row = self._db.execute(
                "SELECT task_id, state FROM runs JOIN tasks ON tasks.id = task_id"
                " WHERE runs.id = ? AND role = ? AND ended_at IS NULL",
                (coder_run_id, Role.CODER),
            ).fetchone()
            if row is None or row["state"] != State.REVIEWING:
                raise WrongState(f"run {coder_run_id} is not waiting for a review")
            if self._db.execute(
                "SELECT 1 FROM runs WHERE task_id = ? AND role = ? AND ended_at IS NULL",
                (row["task_id"], Role.REVIEWER),
            ).fetchone():
                raise WrongState(f"run {coder_run_id} has an open review")
            self._db.execute(
                "INSERT INTO runs (id, task_id, started_at, role, model, judged_run,"
                " kind, botbattery) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, row["task_id"], _now(), Role.REVIEWER, _storable(model),
                 coder_run_id, *(
                     None if value is None else _storable(value)
                     for value in (kind, botbattery)
                 )),
            )
        return run_id

    def _require_open_review(self, run_id: str) -> None:
        """Raise unless ``run_id`` is an open reviewer's run; inside a transaction."""
        if not self._db.execute(
            "SELECT 1 FROM runs WHERE id = ? AND role = ? AND ended_at IS NULL",
            (run_id, Role.REVIEWER),
        ).fetchone():
            raise WrongState(f"run {run_id} is not an open review")

    def add_review(
        self, run_id: str, *, tree: str, answer: str, findings: list[dict[str, Any]]
    ) -> None:
        """Record one submission of an open review. It is never changed."""
        with _transaction(self._db):
            self._require_open_review(run_id)
            self._db.execute(
                "INSERT INTO reviews (run_id, time, tree, answer, findings)"
                " VALUES (?, ?, ?, ?, ?)",
                (run_id, _now(), tree, answer, json.dumps(findings)),
            )

    def end_review(
        self, run_id: str, verdict: Verdict, reason: str, *, turns: int | None = None
    ) -> None:
        """End an open review. The state of its task does not change."""
        with _transaction(self._db):
            self._require_open_review(run_id)
            self._db.execute(
                "UPDATE runs SET ended_at = ?, verdict = ?, reason = ?,"
                " turns = coalesce(?, turns) WHERE id = ?",
                (_now(), verdict, _storable(reason), turns, run_id),
            )

    def latest_review(self, run_id: str) -> Review | None:
        """Return the newest submission of a review, or None."""
        rows = self._rows(
            "SELECT run_id, time, tree, answer, findings FROM reviews"
            " WHERE run_id = ? ORDER BY id DESC LIMIT 1",
            run_id,
        )
        return self._to_review(rows[0]) if rows else None

    def last_answered_review(self, coder_run_id: str) -> Review | None:
        """Return the newest request for changes that a finished review of a run made."""
        rows = self._rows(
            "SELECT run_id, time, tree, answer, findings FROM reviews"
            # Of each review, only the newest submission counts.
            " WHERE id IN (SELECT max(id) FROM reviews GROUP BY run_id)"
            " AND answer = 'changes' AND run_id IN (SELECT id FROM runs"
            " WHERE judged_run = ? AND ended_at IS NOT NULL AND verdict = ?)"
            " ORDER BY id DESC LIMIT 1",
            coder_run_id,
            Verdict.ACCEPTED,
        )
        return self._to_review(rows[0]) if rows else None

    @staticmethod
    def _to_review(row: sqlite3.Row) -> Review:
        fields = dict(row)
        fields["findings"] = json.loads(fields["findings"])
        return Review(**fields)

    def run(self, run_id: str) -> Run:
        """Return one run."""
        rows = self._rows("SELECT * FROM runs WHERE id = ?", run_id)
        if not rows:
            raise UnknownRun(f"no run {run_id!r}")
        return self._to_run(rows[0])

    def runs(self, task_id: str) -> list[Run]:
        """Return the runs of a task, oldest first."""
        rows = self._rows("SELECT * FROM runs WHERE task_id = ? ORDER BY rowid", task_id)
        return [self._to_run(row) for row in rows]

    @staticmethod
    def _to_run(row: sqlite3.Row) -> Run:
        fields = dict(row)
        fields["role"] = Role(fields["role"])
        if fields["verdict"] is not None:
            fields["verdict"] = Verdict(fields["verdict"])
        return Run(**fields)

    def interrupted_runs(self, task_id: str) -> int:
        """Return how many runs of a task ended as interrupted."""
        return self._rows(
            "SELECT count(*) FROM runs WHERE task_id = ? AND verdict = ?",
            task_id,
            Verdict.INTERRUPTED,
        )[0][0]

    def events(self, task_id: str) -> list[Event]:
        """Return the changes of state of a task, oldest first."""
        rows = self._rows(
            "SELECT time, run_id, from_state, to_state, reason FROM events"
            " WHERE task_id = ? ORDER BY id",
            task_id,
        )
        return [
            Event(
                row["time"],
                row["run_id"],
                State(row["from_state"]),
                State(row["to_state"]),
                row["reason"],
            )
            for row in rows
        ]

    def add_receipt(
        self,
        run_id: str,
        *,
        tree: str,
        base: str,
        outcome: str,
        summary: str,
        files: list[str],
        contract_version: str,
        decisions: Sequence[str] = (),
        message: Mapping[str, Any] = {},
    ) -> None:
        """Record one submission. A receipt is never changed."""
        self._write(
            "INSERT INTO receipts (run_id, time, tree, base, outcome, summary, files,"
            " contract_version, decisions, message) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            run_id,
            _now(),
            tree,
            base,
            _storable(outcome),
            _storable(summary),
            json.dumps(files),
            contract_version,
            json.dumps([_storable(decision) for decision in decisions]),
            json.dumps(dict(message)),  # ASCII, so lone surrogates are kept
        )

    def latest_receipt(self, run_id: str) -> Receipt | None:
        """Return the newest receipt of a run, or None."""
        rows = self._rows(
            "SELECT run_id, time, tree, base, outcome, summary, files,"
            " contract_version, decisions, message FROM receipts WHERE run_id = ?"
            " ORDER BY id DESC LIMIT 1",
            run_id,
        )
        if not rows:
            return None
        fields = dict(rows[0])
        fields["files"] = json.loads(fields["files"])
        fields["decisions"] = json.loads(fields["decisions"])
        fields["message"] = json.loads(fields["message"])
        return Receipt(**fields)

    def set_commit_plan(self, run_id: str, fields: dict[str, Any]) -> None:
        """Record what will be committed, before the commit is made."""
        self._write(
            "INSERT INTO commit_plans (run_id, fields) VALUES (?, ?)"
            " ON CONFLICT (run_id) DO UPDATE SET fields = excluded.fields",
            run_id,
            json.dumps(fields),
        )

    def commit_plan(self, run_id: str) -> dict[str, Any] | None:
        """Return the commit plan of a run, or None."""
        rows = self._rows("SELECT fields FROM commit_plans WHERE run_id = ?", run_id)
        return json.loads(rows[0][0]) if rows else None

    def add_usage(
        self,
        run_id: str,
        *,
        turn: int,
        input_tokens: int,
        output_tokens: int,
        cache_read: int,
        cache_write: int,
        model: str,
        cost: float | None = None,
        complete: bool = True,
    ) -> None:
        """Record what one turn of a run used; a row of the same turn is replaced."""
        self._write(
            "INSERT INTO usage (run_id, turn, input_tokens, output_tokens, cache_read,"
            " cache_write, model, cost, complete) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (run_id, turn) DO UPDATE SET"
            " input_tokens = excluded.input_tokens,"
            " output_tokens = excluded.output_tokens, cache_read = excluded.cache_read,"
            " cache_write = excluded.cache_write, model = excluded.model,"
            " cost = excluded.cost, complete = excluded.complete",
            run_id,
            turn,
            input_tokens,
            output_tokens,
            cache_read,
            cache_write,
            _storable(model),
            cost,
            complete,
        )

    def usage_totals(self, run_id: str) -> Usage:
        """Return the totals of a run. One unknown cost makes the total cost unknown."""
        row = self._rows(
            "SELECT coalesce(sum(input_tokens), 0), coalesce(sum(output_tokens), 0),"
            " coalesce(sum(cache_read), 0), coalesce(sum(cache_write), 0),"
            " CASE WHEN count(cost) < count(*) THEN NULL"
            " ELSE coalesce(sum(cost), 0.0) END, coalesce(min(complete), 1)"
            " FROM usage WHERE run_id = ?",
            run_id,
        )[0]
        return Usage(*row[:5], complete=bool(row[5]))

    def known_cost(self, run_id: str) -> float:
        """Return the sum of the costs of a run that are known."""
        return self._rows(
            "SELECT coalesce(sum(cost), 0.0) FROM usage WHERE run_id = ?", run_id
        )[0][0]

    # Phases.

    def create_phase(
        self,
        phase_id: str,
        *,
        title: str,
        path: str,
        base_commit: str,
        approval: str,
        branch: str,
        task_ids: Sequence[str],
    ) -> Phase:
        """Add a running phase and hold the IDs of its packages for it.

        Raises `TaskConflict` if one of the IDs is used by a task, a phase or a phase's
        package.
        """
        with _transaction(self._db):
            for name in (phase_id, *task_ids):
                if self._db.execute(
                    "SELECT 1 FROM tasks WHERE id = ?1 UNION ALL"
                    " SELECT 1 FROM phases WHERE id = ?1 UNION ALL"
                    " SELECT 1 FROM phase_tasks WHERE task_id = ?1",
                    (name,),
                ).fetchone():
                    raise TaskConflict(f"the ID {name!r} is taken: use a new one")
            self._db.execute(
                "INSERT INTO phases (id, title, path, base_commit, approval, branch, state,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (phase_id, _storable(title), path, base_commit, approval, branch,
                 PhaseState.RUNNING, _now()),
            )
            self._db.executemany(
                "INSERT INTO phase_tasks (phase_id, position, task_id) VALUES (?, ?, ?)",
                [(phase_id, position, task) for position, task in enumerate(task_ids)],
            )
        return self.phase(phase_id)

    def phase(self, phase_id: str) -> Phase:
        """Return one phase."""
        rows = self._rows("SELECT * FROM phases WHERE id = ?", phase_id)
        if not rows:
            raise UnknownPhase(f"no phase {phase_id!r}")
        fields = dict(rows[0])
        fields["state"] = PhaseState(fields["state"])
        return Phase(**fields)

    def phase_task_ids(self, phase_id: str) -> list[str]:
        """Return the IDs of the packages of a phase, in order."""
        rows = self._rows(
            "SELECT task_id FROM phase_tasks WHERE phase_id = ? ORDER BY position", phase_id
        )
        return [row[0] for row in rows]

    def phase_transition(
        self,
        phase_id: str,
        from_state: PhaseState,
        to_state: PhaseState,
        reason: str,
        *,
        commit: str | None = None,
        approve: bool = False,
        continued: bool = False,
    ) -> None:
        """Change the state of a phase and record the event, in one transaction.

        ``commit`` is stored as the commit of the phase, ``approve`` lets one more
        package pass and ``continued`` counts a continuation.
        """
        reason = _storable(reason)
        with _transaction(self._db):
            row = self._db.execute(
                "SELECT state FROM phases WHERE id = ?", (phase_id,)
            ).fetchone()
            if row is None:
                raise UnknownPhase(f"no phase {phase_id!r}")
            if row["state"] != from_state:
                raise WrongState(f"phase {phase_id!r} is {row['state']}, not {from_state}")
            if to_state not in PHASE_TRANSITIONS.get(from_state, ()):
                raise BadTransition(f"{from_state} to {to_state} is not allowed")
            self._db.execute(
                "UPDATE phases SET state = ?, reason = ?,"
                " commit_id = coalesce(?, commit_id), approved = approved + ?,"
                " continues = continues + ? WHERE id = ?",
                (to_state, reason, commit, approve, continued, phase_id),
            )
            self._db.execute(
                "INSERT INTO phase_events (phase_id, time, from_state, to_state, reason)"
                " VALUES (?, ?, ?, ?, ?)",
                (phase_id, _now(), from_state, to_state, reason),
            )

    def count_start(self, phase_id: str) -> None:
        """Count one more start of a phase."""
        self._write("UPDATE phases SET starts = starts + 1 WHERE id = ?", phase_id)

    def add_phase_checks(
        self, phase_id: str, commit: str, results: Sequence[dict[str, Any]]
    ) -> None:
        """Record one round of exit checks, numbered after the last one.

        Each result has name, status, exit_code, seconds and summary.
        """
        with _transaction(self._db):
            number = self._db.execute(
                "SELECT coalesce(max(round), 0) + 1 FROM phase_checks WHERE phase_id = ?",
                (phase_id,),
            ).fetchone()[0]
            now = _now()
            self._db.executemany(
                "INSERT INTO phase_checks (phase_id, round, commit_id, name, status,"
                " exit_code, seconds, summary, time) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (phase_id, number, commit, _storable(result["name"]), result["status"],
                     result["exit_code"], result["seconds"], _storable(result["summary"]), now)
                    for result in results
                ],
            )

    def phase_checks(self, phase_id: str) -> list[PhaseCheck]:
        """Return the exit checks of every round, in order."""
        rows = self._rows(
            "SELECT round, commit_id, name, status, exit_code, seconds, summary, time"
            " FROM phase_checks WHERE phase_id = ? ORDER BY id",
            phase_id,
        )
        return [PhaseCheck(**dict(row)) for row in rows]

    # The ledger.

    def import_source(
        self, source: Source, requests: Sequence[LedgerRequest], outputs: Sequence[ToolOutput]
    ) -> None:
        """Replace the requests and outputs of a source; its shares stay."""
        with _transaction(self._db):
            self._put_source(source, requests, outputs)

    def set_shares(
        self, source_id: str, since: str, until: str, packages: Sequence[str]
    ) -> None:
        """Set the packages of a period. Raise `StoreError` if another period overlaps."""
        with _transaction(self._db):
            self._put_shares(source_id, since, until, packages)

    def import_session(
        self,
        sources: Sequence[tuple[Source, Sequence[LedgerRequest], Sequence[ToolOutput]]],
        since: str,
        until: str,
        packages: Sequence[str],
    ) -> None:
        """Import all sources and set the shares of the first, in one transaction."""
        with _transaction(self._db):
            for source, requests, outputs in sources:
                self._put_source(source, requests, outputs)
            self._put_shares(sources[0][0].id, since, until, packages)

    def _put_source(
        self, source: Source, requests: Sequence[LedgerRequest], outputs: Sequence[ToolOutput]
    ) -> None:
        self._db.execute(
            "INSERT INTO sources (id, kind, role, parent) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (id) DO UPDATE SET kind = excluded.kind, role = excluded.role,"
            " parent = excluded.parent",
            astuple(source),
        )
        self._db.execute("DELETE FROM requests WHERE source_id = ?", (source.id,))
        self._db.execute("DELETE FROM outputs WHERE source_id = ?", (source.id,))
        self._db.executemany(
            "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(source.id, *astuple(request)) for request in requests],
        )
        self._db.executemany(
            "INSERT INTO outputs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(source.id, *astuple(output)) for output in outputs],
        )

    def _put_shares(
        self, source_id: str, since: str, until: str, packages: Sequence[str]
    ) -> None:
        other = self._db.execute(
            "SELECT since, until FROM shares WHERE source_id = ? AND since < ? AND until > ?"
            " AND NOT (since = ? AND until = ?) ORDER BY since",
            (source_id, until, since, since, until),
        ).fetchone()
        if other:
            raise StoreError(
                f"the period overlaps the one from {other['since']} to {other['until']}"
                f" of {source_id}"
            )
        self._db.execute(
            "DELETE FROM shares WHERE source_id = ? AND since = ? AND until = ?",
            (source_id, since, until),
        )
        self._db.executemany(
            "INSERT INTO shares VALUES (?, ?, ?, ?)",
            [(source_id, since, until, package) for package in dict.fromkeys(packages)],
        )

    def sources(self) -> list[Source]:
        """Return all sources of the ledger, ordered by ID."""
        return [Source(**dict(row)) for row in self._rows("SELECT * FROM sources ORDER BY id")]

    def shares(self) -> list[Share]:
        """Return all shares, ordered by source, start and package."""
        rows = self._rows("SELECT * FROM shares ORDER BY source_id, since, package")
        return [Share(**dict(row)) for row in rows]

    def requests(self, source_id: str) -> list[LedgerRequest]:
        """Return the requests of a source by number."""
        rows = self._rows(
            "SELECT number, time, model, input, cache_read, write_5m, write_1h, output, cost"
            " FROM requests WHERE source_id = ? ORDER BY number",
            source_id,
        )
        return [LedgerRequest(**dict(row)) for row in rows]

    def outputs(self, source_id: str) -> list[ToolOutput]:
        """Return the results of tools of a source by number and part."""
        rows = self._rows(
            "SELECT number, part, request, tool, characters, path, files"
            " FROM outputs WHERE source_id = ? ORDER BY number, part",
            source_id,
        )
        return [ToolOutput(**dict(row)) for row in rows]
