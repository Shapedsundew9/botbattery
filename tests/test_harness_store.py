"""Tests for the harness store."""

import contextlib
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from botbattery import store as store_module
from botbattery.store import (
    BadTransition,
    HarnessRunning,
    Role,
    State,
    Store,
    StoreError,
    TaskConflict,
    UnknownTask,
    Usage,
    Verdict,
    WrongState,
    request_cancel,
    PhaseState,
    UnknownPhase,
)

TASK = {
    "title": "t",
    "base_commit": "abc",
    "contract": "python",
    "prompt": "do it",
    "branch": "task/1",
    "limits": {"turns": 5, "minutes": 10},
}
# How to bring a new task into each state.
PATHS = {
    State.READY: [],
    State.PREPARING: [State.PREPARING],
    State.WORKING: [State.PREPARING, State.WORKING],
    State.CHECKING: [State.PREPARING, State.WORKING, State.CHECKING],
    State.REVIEWING: [State.PREPARING, State.WORKING, State.CHECKING, State.REVIEWING],
    State.COMMITTING: [
        State.PREPARING,
        State.WORKING,
        State.CHECKING,
        State.REVIEWING,
        State.COMMITTING,
    ],
    State.WAITING_HUMAN: [State.WAITING_HUMAN],
    State.WAITING_QUOTA: [State.WAITING_QUOTA],
    State.REJECTED: [State.PREPARING, State.REJECTED],
    State.CANCELLED: [State.CANCELLED],
}
PATHS[State.ACCEPTED] = [*PATHS[State.COMMITTING], State.ACCEPTED]

# The allowed pairs as the brief states them, written again on purpose.
ALLOWED = {
    "ready": "preparing cancelled waiting_human waiting_quota",
    "preparing": "working ready rejected cancelled",
    "working": "checking ready cancelled waiting_quota waiting_human",
    "checking": "reviewing committing working ready rejected cancelled waiting_human",
    "reviewing": "committing working ready rejected cancelled waiting_human waiting_quota",
    "committing": "accepted rejected",
    "waiting_human": "ready cancelled",
    "waiting_quota": "ready cancelled",
}


def advance(store: Store, task_id: str, state: State) -> None:
    for step in PATHS[state]:
        store.transition(task_id, store.task(task_id).state, step, "setup")


def snapshot(store: Store, task_id: str = "a") -> tuple:
    return store.task(task_id), store.runs(task_id), store.events(task_id)


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "state.db"

    def open_store(self) -> Store:
        store = Store.open(self.path)
        self.addCleanup(store.close)
        return store

    def store_with_task(self, state: State = State.READY) -> Store:
        store = self.open_store()
        store.add_task("a", **TASK)
        advance(store, "a", state)
        return store


class TransitionTests(StoreTestCase):
    def test_every_pair_is_allowed_or_refused_as_specified(self):
        store = self.open_store()
        for source in PATHS:
            for target in State:
                with self.subTest(source=source, target=target):
                    task_id = f"{source}-{target}"
                    store.add_task(task_id, **TASK)
                    advance(store, task_id, source)
                    before = snapshot(store, task_id)
                    if target in ALLOWED.get(source, "").split():
                        store.transition(task_id, source, target, "why")
                        self.assertEqual(store.task(task_id).state, target)
                        event = store.events(task_id)[-1]
                        self.assertEqual(
                            (event.from_state, event.to_state, event.reason),
                            (source, target, "why"),
                        )
                    else:
                        with self.assertRaises(BadTransition):
                            store.transition(task_id, source, target, "why")
                        self.assertEqual(snapshot(store, task_id), before)

    def test_waiting_quota_from_working_ends_the_run_as_interrupted(self):
        store = self.store_with_task(State.WORKING)
        store.transition("a", State.WORKING, State.WAITING_QUOTA, "plan limit", turns=2)
        (run,) = store.runs("a")
        self.assertEqual((run.verdict, run.reason, run.turns), (Verdict.INTERRUPTED, "plan limit", 2))
        self.assertIsNotNone(run.ended_at)
        store.transition("a", State.WAITING_QUOTA, State.READY, "quota")
        self.assertEqual(store.runs("a"), [run])

    def test_a_run_has_as_many_repairs_as_asked_for(self):
        for repairs in (0, 2):
            with self.subTest(repairs):
                store = self.open_store()
                task_id = f"r{repairs}"
                store.add_task(task_id, **TASK)
                advance(store, task_id, State.CHECKING)
                for _ in range(repairs):
                    store.transition(task_id, State.CHECKING, State.WORKING, "r", repairs=repairs)
                    store.transition(task_id, State.WORKING, State.CHECKING, "again")
                with self.assertRaises(BadTransition):
                    store.transition(task_id, State.CHECKING, State.WORKING, "r", repairs=repairs)
                self.assertEqual(store.runs(task_id)[0].check_repairs, repairs)
                store.close()

    def test_a_run_has_a_role_and_a_model(self):
        store = self.store_with_task()
        run = store.run(store.start_run("a", model="m1"))
        self.assertEqual((run.role, run.model), (Role.CODER, "m1"))

    def test_wrong_from_state_changes_nothing(self):
        store = self.store_with_task(State.WORKING)
        before = snapshot(store)
        with self.assertRaises(WrongState):
            store.transition("a", State.CHECKING, State.REVIEWING, "why")
        self.assertEqual(snapshot(store), before)

    def test_unknown_task(self):
        store = self.open_store()
        with self.assertRaises(UnknownTask):
            store.transition("nope", State.READY, State.PREPARING, "why")

    def test_a_run_has_one_repair(self):
        store = self.store_with_task(State.CHECKING)
        run_id = store.runs("a")[0].id
        self.assertEqual(store.run(run_id).check_repairs, 0)
        store.transition("a", State.CHECKING, State.WORKING, "repair", turns=3)
        self.assertEqual(
            (store.run(run_id).check_repairs, store.run(run_id).turns), (1, 3)
        )
        store.transition("a", State.WORKING, State.CHECKING, "again")
        with self.assertRaises(BadTransition):
            store.transition("a", State.CHECKING, State.WORKING, "repair")
        self.assertEqual(store.task("a").state, State.CHECKING)

    def test_turns_without_a_run_are_refused(self):
        store = self.store_with_task()
        with self.assertRaises(BadTransition):
            store.transition("a", State.READY, State.CANCELLED, "why", turns=1)
        self.assertEqual(store.task("a").state, State.READY)


class RunTests(StoreTestCase):
    def test_start_and_end_run(self):
        store = self.store_with_task()
        run_id = store.start_run("a")
        self.assertRegex(run_id, r"^[a-z0-9-]{1,32}$")
        self.assertEqual(store.task("a").state, State.PREPARING)
        self.assertIsNone(store.run(run_id).ended_at)
        store.end_run(run_id, Verdict.INTERRUPTED, "crash")
        self.assertEqual(store.task("a").state, State.READY)
        run = store.run(run_id)
        self.assertEqual((run.verdict, run.reason), (Verdict.INTERRUPTED, "crash"))
        self.assertEqual(store.interrupted_runs("a"), 1)
        second = store.start_run("a")
        self.assertNotEqual(second, run_id)
        store.end_run(second, Verdict.REJECTED, "bad")
        self.assertEqual(store.task("a").state, State.REJECTED)
        self.assertEqual(store.interrupted_runs("a"), 1)
        self.assertEqual([run.id for run in store.runs("a")], [run_id, second])

    def test_end_run_refuses_an_ended_run_and_a_wrong_verdict(self):
        store = self.store_with_task(State.COMMITTING)
        run_id = store.runs("a")[0].id
        with self.assertRaises(BadTransition):
            store.end_run(run_id, Verdict.CANCELLED, "too late")
        store.end_run(run_id, Verdict.ACCEPTED, "ok")
        with self.assertRaises(WrongState):
            store.end_run(run_id, Verdict.REJECTED, "again")
        self.assertEqual(store.run(run_id).verdict, Verdict.ACCEPTED)

    def test_start_run_needs_a_ready_task(self):
        store = self.store_with_task(State.WORKING)
        with self.assertRaises(WrongState):
            store.start_run("a")
        self.assertEqual(len(store.runs("a")), 1)

    def test_a_failure_inside_a_transaction_changes_nothing(self):
        store = self.store_with_task()
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        # The event is the last write of a transition, after task and run.
        break_events = (
            "CREATE TRIGGER broken BEFORE INSERT ON events"
            " BEGIN SELECT RAISE(ABORT, 'broken'); END"
        )
        other.execute(break_events)
        with self.assertRaises(StoreError):
            store.start_run("a")
        self.assertEqual((store.task("a").state, store.runs("a")), (State.READY, []))
        other.execute("DROP TRIGGER broken")
        run_id = store.start_run("a")
        other.execute(break_events)
        before = snapshot(store)
        with self.assertRaises(StoreError):
            store.end_run(run_id, Verdict.REJECTED, "bad")
        self.assertEqual(snapshot(store), before)

    def test_receipts_plan_and_usage(self):
        store = self.store_with_task(State.CHECKING)
        run_id = store.runs("a")[0].id
        self.assertIsNone(store.latest_receipt(run_id))
        self.assertIsNone(store.commit_plan(run_id))
        receipt = {
            "tree": "t1",
            "base": "abc",
            "outcome": "done",
            "summary": "first",
            "files": ["a.py", "bad\udcff"],
            "contract_version": "1",
        }
        store.add_receipt(run_id, **receipt)
        store.add_receipt(run_id, **receipt | {"tree": "t2", "summary": "x\ud800"})
        latest = store.latest_receipt(run_id)
        self.assertEqual((latest.tree, latest.summary), ("t2", "x\\ud800"))
        self.assertEqual(latest.files, ["a.py", "bad\udcff"])

        store.set_commit_plan(run_id, {"tree": "t2"})
        self.assertEqual(store.commit_plan(run_id), {"tree": "t2"})

        self.assertEqual(store.usage_totals(run_id), Usage(0, 0, 0, 0))
        for turn in (1, 2):
            store.add_usage(
                run_id,
                turn=turn,
                input_tokens=10,
                output_tokens=20,
                cache_read=30,
                cache_write=40,
                model="m",
            )
        self.assertEqual(store.usage_totals(run_id), Usage(20, 40, 60, 80, cost=None))
        self.assertEqual(store.usage_totals(run_id).total, 200)

    def test_a_row_of_the_same_turn_is_replaced_and_cost_is_summed(self):
        store = self.store_with_task(State.WORKING)
        run_id = store.runs("a")[0].id
        row = {"input_tokens": 1, "output_tokens": 2, "cache_read": 3, "cache_write": 4,
               "model": "m"}
        store.add_usage(run_id, turn=1, **row, complete=False)
        self.assertEqual(store.usage_totals(run_id), Usage(1, 2, 3, 4, None, False))
        store.add_usage(run_id, turn=1, **row, cost=0.25)
        self.assertEqual(store.usage_totals(run_id), Usage(1, 2, 3, 4, 0.25, True))
        store.add_usage(run_id, turn=2, **row, cost=0.5)
        self.assertEqual(store.usage_totals(run_id), Usage(2, 4, 6, 8, 0.75, True))
        store.add_usage(run_id, turn=3, **row, complete=False)
        self.assertEqual(store.usage_totals(run_id), Usage(3, 6, 9, 12, None, False))

    def test_receipts_cannot_be_changed_and_runs_cannot_be_deleted(self):
        store = self.store_with_task(State.CHECKING)
        store.add_receipt(
            store.runs("a")[0].id,
            tree="t",
            base="b",
            outcome="done",
            summary="s",
            files=[],
            contract_version="1",
        )
        other = sqlite3.connect(self.path)
        self.addCleanup(other.close)
        for statement, message in (
            ("UPDATE receipts SET tree = 'x'", "receipts are never changed"),
            ("DELETE FROM receipts", "receipts are never deleted"),
            ("DELETE FROM runs", "runs are never deleted"),
        ):
            with self.subTest(statement):
                with self.assertRaisesRegex(sqlite3.IntegrityError, message):
                    other.execute(statement)

    def test_the_database_refuses_a_second_open_run(self):
        self.store_with_task(State.WORKING)
        other = sqlite3.connect(self.path)
        self.addCleanup(other.close)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "UNIQUE.*runs.task_id"):
            other.execute(
                "INSERT INTO runs (id, task_id, started_at) VALUES ('r2', 'a', 'now')"
            )

    def test_writes_for_an_unknown_run_or_of_too_large_numbers_raise(self):
        store = self.store_with_task(State.WORKING)
        with self.assertRaises(StoreError):
            store.set_commit_plan("run-none", {})
        with self.assertRaises(StoreError):
            store.transition("a", State.WORKING, State.CHECKING, "x", turns=2**70)
        self.assertEqual(store.task("a").state, State.WORKING)


class TaskTests(StoreTestCase):
    def test_commits_are_synced_to_a_write_ahead_log(self):
        db = self.open_store()._db
        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)  # FULL

    def test_same_content_returns_the_task_and_other_content_raises(self):
        store = self.open_store()
        first = store.add_task("a", **TASK)
        reordered = TASK | {"limits": {"minutes": 10, "turns": 5}}
        self.assertEqual(store.add_task("a", **reordered), first)
        with self.assertRaises(TaskConflict):
            store.add_task("a", **TASK | {"prompt": "other"})
        self.assertEqual(store.tasks(), [first])
        self.assertEqual(first.limits, TASK["limits"])

    def test_state_survives_closing(self):
        with Store.open(self.path) as store:
            store.add_task("a", **TASK)
            advance(store, "a", State.WORKING)
            expected = snapshot(store)
        self.assertEqual(snapshot(self.open_store()), expected)


class CancelTests(StoreTestCase):
    def test_status_and_cancel_work_while_the_lock_is_held(self):
        store = self.store_with_task(State.WORKING)
        self.assertFalse(store.cancel_requested("a"))
        self.assertTrue(request_cancel(self.path, "a"))
        self.assertTrue(store.cancel_requested("a"))
        with Store.open_readonly(self.path) as status:
            self.assertEqual(status.task("a").state, State.WORKING)
            self.assertTrue(status.cancel_requested("a"))

    def test_cancel_waits_for_a_write_in_progress(self):
        self.store_with_task()
        other = sqlite3.connect(
            self.path, isolation_level=None, check_same_thread=False
        )
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        release = threading.Timer(0.2, other.execute, ["COMMIT"])
        release.start()
        self.addCleanup(release.join)
        self.assertTrue(request_cancel(self.path, "a"))

    def test_flag_stays_until_the_task_is_final(self):
        store = self.store_with_task(State.WORKING)
        request_cancel(self.path, "a")
        store.transition("a", State.WORKING, State.READY, "interrupted")
        self.assertTrue(store.cancel_requested("a"))
        store.transition("a", State.READY, State.CANCELLED, "asked")
        self.assertFalse(store.cancel_requested("a"))
        self.assertFalse(request_cancel(self.path, "a"))
        self.assertFalse(store.cancel_requested("a"))

    def test_cancel_of_unknown_task_or_missing_database(self):
        with self.assertRaises(StoreError):
            request_cancel(self.path, "a")
        self.assertFalse(self.path.exists())
        self.open_store()
        with self.assertRaises(UnknownTask):
            request_cancel(self.path, "a")


class FailureTests(StoreTestCase):
    def test_readonly_store_cannot_write(self):
        self.store_with_task().close()
        with Store.open_readonly(self.path) as status:
            with self.assertRaises(StoreError):
                status.start_run("a")
            self.assertEqual(status.task("a").state, State.READY)

    def test_readonly_open_of_a_missing_database(self):
        with self.assertRaises(StoreError):
            Store.open_readonly(self.path)
        self.assertEqual(list(self.folder.iterdir()), [])

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_read_only_database_file(self):
        self.store_with_task().close()
        self.path.chmod(0o400)
        with self.assertRaises(StoreError):
            with Store.open(self.path) as store:
                store.start_run("a")
        with Store.open_readonly(self.path) as status:
            self.assertEqual(status.task("a").state, State.READY)

    def test_full_disk(self):
        store = self.store_with_task()
        # SQLite reports "database or disk is full" when it may not grow.
        pages = store._db.execute("PRAGMA page_count").fetchone()[0]
        store._db.execute(f"PRAGMA max_page_count = {pages}")
        with self.assertRaisesRegex(StoreError, "full"):
            store.start_run("a", "x" * 100_000)
        self.assertEqual((store.task("a").state, store.runs("a")), (State.READY, []))

    def test_missing_folder(self):
        with self.assertRaises(StoreError):
            Store.open(self.folder / "missing" / "state.db")

    def test_closed_database(self):
        store = self.store_with_task()
        store.close()
        with self.assertRaises(StoreError):
            store.start_run("a")
        with self.assertRaises(StoreError):
            store.task("a")
        self.assertEqual(self.open_store().task("a").state, State.READY)

    def test_a_short_foreign_file_is_not_changed(self):
        for content in (b"x", b"n" * 99):
            with self.subTest(length=len(content)):
                self.path.write_bytes(content)
                with self.assertRaisesRegex(StoreError, "not a harness database"):
                    Store.open(self.path)
                self.assertEqual(self.path.read_bytes(), content)

    def test_foreign_and_other_version_files_are_not_changed(self):
        def database(*statements: str) -> None:
            db = sqlite3.connect(self.path, isolation_level=None)
            for statement in statements:
                db.execute(statement)
            db.close()

        def newer() -> None:
            Store.open(self.path).close()
            database("PRAGMA user_version = 11")

        def older() -> None:
            Store.open(self.path).close()
            database("PRAGMA user_version = 0")

        cases = {
            "not a harness database": lambda: database("CREATE TABLE t (x)"),
            "database error": lambda: self.path.write_text("not a database " * 100),
            "newer": newer,
            "older": older,
        }
        for message, make in cases.items():
            with self.subTest(message):
                self.path.unlink(missing_ok=True)
                make()
                content = self.path.read_bytes()
                for opener in (Store.open, Store.open_readonly):
                    with self.assertRaisesRegex(StoreError, message):
                        opener(self.path)
                self.assertEqual(self.path.read_bytes(), content)


# A database of version 1, written out so that later changes of the code do not change it.
VERSION_1 = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, base_commit TEXT NOT NULL,
    contract TEXT NOT NULL, prompt TEXT NOT NULL, branch TEXT NOT NULL,
    limits TEXT NOT NULL, state TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE runs (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks (id),
    started_at TEXT NOT NULL, ended_at TEXT, verdict TEXT, reason TEXT,
    repair_used INTEGER NOT NULL DEFAULT 0, turns INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX one_open_run ON runs (task_id) WHERE ended_at IS NULL;
CREATE TRIGGER runs_are_kept BEFORE DELETE ON runs
    BEGIN SELECT RAISE(ABORT, 'runs are never deleted'); END;
CREATE TABLE events (
    id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks (id),
    run_id TEXT REFERENCES runs (id), time TEXT NOT NULL, from_state TEXT NOT NULL,
    to_state TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE receipts (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs (id), time TEXT NOT NULL,
    tree TEXT NOT NULL, base TEXT NOT NULL, outcome TEXT NOT NULL, summary TEXT NOT NULL,
    files TEXT NOT NULL, contract_version TEXT NOT NULL);
CREATE TRIGGER receipts_are_fixed BEFORE UPDATE ON receipts
    BEGIN SELECT RAISE(ABORT, 'receipts are never changed'); END;
CREATE TRIGGER receipts_are_kept BEFORE DELETE ON receipts
    BEGIN SELECT RAISE(ABORT, 'receipts are never deleted'); END;
CREATE TABLE commit_plans (run_id TEXT PRIMARY KEY REFERENCES runs (id), fields TEXT NOT NULL);
CREATE TABLE usage (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs (id), turn INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read INTEGER NOT NULL,
    cache_write INTEGER NOT NULL, model TEXT NOT NULL);
PRAGMA application_id = 1651471458;
PRAGMA user_version = 1;
INSERT INTO tasks VALUES ('a', 't', 'abc', 'python', 'do it', 'task/1', '{"turns": 5}',
    'accepted', 0, '2026-01-01T00:00:00+00:00');
INSERT INTO runs VALUES ('run-1', 'a', 't0', 't1', 'accepted', 'ok', 1, 7);
INSERT INTO events VALUES (1, 'a', 'run-1', 't0', 'ready', 'preparing', 'r1');
INSERT INTO events VALUES (2, 'a', 'run-1', 't0', 'preparing', 'working', 'r2');
INSERT INTO events VALUES (3, 'a', 'run-1', 't0', 'working', 'checking', 'r3');
INSERT INTO events VALUES (4, 'a', 'run-1', 't0', 'checking', 'committing', 'r4');
INSERT INTO events VALUES (5, 'a', 'run-1', 't1', 'committing', 'accepted', 'r5');
INSERT INTO receipts VALUES (1, 'run-1', 't0', 'tree', 'abc', 'done', 's', '["a"]', '1');
INSERT INTO commit_plans VALUES ('run-1', '{"tree": "tree"}');
INSERT INTO usage VALUES (1, 'run-1', 1, 10, 20, 30, 40, 'old-model');
"""
TABLES = ("tasks", "runs", "events", "receipts", "commit_plans", "usage")


def contents(path: Path) -> dict[str, list[tuple]]:
    with contextlib.closing(sqlite3.connect(path)) as db:
        return {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in TABLES}


def schema(path: Path) -> tuple:
    with contextlib.closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name")
        # Without white space, in which the literal SQL below differs from the code's.
        objects = [(kind, name, "".join((sql or "").split())) for kind, name, sql in rows]
        columns = [db.execute(f"PRAGMA table_info({name})").fetchall() for name in TABLES]
        return objects, columns, db.execute("PRAGMA user_version").fetchone()


def make_version_1(path: Path) -> None:
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(VERSION_1)


class UpgradeTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        make_version_1(self.path)
        self.backup = self.folder / "state.db.v1.bak"
        self.old = contents(self.path)

    def assert_old(self, path):
        self.assertEqual(schema(path)[2], (1,))
        self.assertEqual(contents(path), self.old)

    def assert_upgraded(self):
        store = self.open_store()
        (run,) = store.runs("a")
        self.assertEqual(
            (run.verdict, run.reason, run.check_repairs, run.turns, run.role, run.model),
            (Verdict.ACCEPTED, "ok", 1, 7, Role.CODER, "old-model"),
        )
        self.assertEqual(store.task("a").state, State.ACCEPTED)
        self.assertEqual([e.reason for e in store.events("a")], ["r1", "r2", "r3", "r4", "r5"])
        self.assertEqual(store.latest_receipt("run-1").files, ["a"])
        self.assertEqual(store.commit_plan("run-1"), {"tree": "tree"})
        self.assertEqual(store.usage_totals("run-1"), Usage(10, 20, 30, 40, None, True))
        store.close()

    def test_every_value_is_kept_and_the_backup_is_the_old_database(self):
        self.backup.write_text("an earlier one is replaced")
        self.assert_upgraded()
        self.assert_old(self.backup)
        self.assertEqual(
            sorted(path.name for path in self.folder.iterdir() if "bak" in path.name),
            [self.backup.name],
        )

    def test_what_is_only_in_the_wal_file_is_in_the_backup(self):
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)  # an open connection keeps the WAL from the file
        other.execute("PRAGMA wal_autocheckpoint = 0")
        other.execute("UPDATE tasks SET title = 'only in the wal'")
        self.assertNotIn(b"only in the wal", self.path.read_bytes())
        self.open_store().close()
        self.assertEqual(contents(self.backup)["tasks"][0][1], "only in the wal")

    def test_new_and_upgraded_are_the_same(self):
        self.open_store().close()
        Store.open(self.folder / "new.db").close()
        self.assertEqual(schema(self.path), schema(self.folder / "new.db"))

    def test_readonly_and_cancel_do_not_upgrade(self):
        content = self.path.read_bytes()
        for call in (Store.open_readonly, lambda path: request_cancel(path, "a")):
            with self.assertRaisesRegex(StoreError, "next `botbattery run` upgrades it"):
                call(self.path)
        self.assertEqual(self.path.read_bytes(), content)
        self.assertFalse(self.backup.exists())

    def test_without_a_backup_nothing_is_upgraded(self):
        self.backup.mkdir()  # the rename onto it fails
        with self.assertRaisesRegex(StoreError, "nothing is upgraded"):
            Store.open(self.path)
        self.assert_old(self.path)
        self.backup.rmdir()
        self.assert_upgraded()

    def test_a_failing_statement_leaves_the_old_version(self):
        for number, step in enumerate(store_module._STEPS):
            with self.subTest(step=number):
                broken = list(store_module._STEPS)
                broken[number] = step[:3] + ("SELECT * FROM missing",) + step[3:]
                with mock.patch.object(store_module, "_STEPS", tuple(broken)):
                    with self.assertRaises(StoreError):
                        Store.open(self.path)
                self.assert_old(self.path)
        self.assert_upgraded()

    def test_a_kill_at_any_moment_leaves_a_whole_database(self):
        # The child dies when a statement with this text starts, or after the upgrade.
        cases = {"before": "BEGIN IMMEDIATE", "inside": "one_row_per_turn", "after": None}
        code = textwrap.dedent("""
            import os, signal, sys
            from botbattery import store
            path, text = sys.argv[1], sys.argv[2]
            real = store._connect
            def connect(*args, **kwargs):
                db = real(*args, **kwargs)
                db.set_trace_callback(
                    lambda sql: text and text in sql and os.kill(os.getpid(), signal.SIGKILL))
                return db
            store._connect = connect
            opened = store.Store.open(path)
            os.kill(os.getpid(), signal.SIGKILL)
        """)
        for name, text in cases.items():
            with self.subTest(name):
                for file in self.folder.iterdir():
                    file.unlink()
                make_version_1(self.path)
                done = subprocess.run(
                    [sys.executable, "-c", code, str(self.path), text or ""], timeout=30
                )
                self.assertEqual(done.returncode, -signal.SIGKILL)
                self.assertEqual(schema(self.path)[2], (10,) if name == "after" else (1,))
                if name != "after":
                    self.assertEqual(contents(self.path), self.old)
                self.assert_old(self.backup)
                self.assert_upgraded()


def make_version_2(path: Path) -> None:
    """A database of version 2: version 1 and the first step, written out."""
    make_version_1(path)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript("""
            ALTER TABLE runs ADD COLUMN role TEXT NOT NULL DEFAULT 'coder';
            ALTER TABLE runs ADD COLUMN model TEXT;
            UPDATE runs SET model = 'old-model';
            ALTER TABLE runs RENAME COLUMN repair_used TO check_repairs;
            ALTER TABLE usage ADD COLUMN cost REAL;
            ALTER TABLE usage ADD COLUMN complete INTEGER NOT NULL DEFAULT 1;
            CREATE UNIQUE INDEX one_row_per_turn ON usage (run_id, turn);
            PRAGMA user_version = 2;
        """)


class SecondUpgradeTests(StoreTestCase):
    def test_version_2_keeps_every_value_and_gets_the_schema_of_a_new_file(self):
        make_version_2(self.path)
        old = contents(self.path)
        store = self.open_store()
        (run,) = store.runs("a")
        self.assertEqual(
            (run.verdict, run.check_repairs, run.turns, run.role, run.model,
             run.review_repairs, run.judged_run),
            (Verdict.ACCEPTED, 1, 7, Role.CODER, "old-model", 0, None),
        )
        store.close()
        new = contents(self.path)
        self.assertEqual(new.pop("runs"), [(*row, 0, None, None, None, None, None) for row in old.pop("runs")])
        self.assertEqual(new.pop("tasks"), [(*row, None, None, None, None) for row in old.pop("tasks")])
        self.assertEqual(new.pop("receipts"), [(*row, "[]", "{}") for row in old.pop("receipts")])
        self.assertEqual(new, old)
        self.assertEqual(schema(self.folder / "state.db.v2.bak")[2], (2,))
        Store.open(self.folder / "new.db").close()
        self.assertEqual(schema(self.path), schema(self.folder / "new.db"))


def make_version_3(path: Path) -> None:
    """A database of version 3: version 2 and the second step, written out."""
    make_version_2(path)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript("""
            DROP INDEX one_open_run;
            CREATE UNIQUE INDEX one_open_run ON runs (task_id, role) WHERE ended_at IS NULL;
            ALTER TABLE runs ADD COLUMN review_repairs INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE runs ADD COLUMN judged_run TEXT REFERENCES runs (id);
            CREATE TABLE reviews (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs (id),
                time TEXT NOT NULL, tree TEXT NOT NULL, answer TEXT NOT NULL,
                findings TEXT NOT NULL);
            CREATE TRIGGER reviews_are_fixed BEFORE UPDATE ON reviews
                BEGIN SELECT RAISE(ABORT, 'reviews are never changed'); END;
            CREATE TRIGGER reviews_are_kept BEFORE DELETE ON reviews
                BEGIN SELECT RAISE(ABORT, 'reviews are never deleted'); END;
            INSERT INTO reviews VALUES (1, 'run-1', 't0', 'tree', 'approve', '[]');
            PRAGMA user_version = 3;
        """)


class ThirdUpgradeTests(StoreTestCase):
    def test_version_3_keeps_every_value_and_gets_the_schema_of_a_new_file(self):
        make_version_3(self.path)
        old = contents(self.path)
        store = self.open_store()
        self.assertIsNone(store.task("a").commit_id)
        self.assertEqual(store.latest_receipt("run-1").decisions, [])
        self.assertEqual(store.latest_review("run-1").answer, "approve")
        store.close()
        new = contents(self.path)
        self.assertEqual(new.pop("runs"), [(*row, None, None, None, None) for row in old.pop("runs")])
        self.assertEqual(new.pop("tasks"), [(*row, None, None, None, None) for row in old.pop("tasks")])
        self.assertEqual(new.pop("receipts"), [(*row, "[]", "{}") for row in old.pop("receipts")])
        self.assertEqual(new, old)
        self.assertEqual(schema(self.folder / "state.db.v3.bak")[2], (3,))
        Store.open(self.folder / "new.db").close()
        self.assertEqual(schema(self.path), schema(self.folder / "new.db"))


def make_version_4(path: Path) -> None:
    """A database of version 4: version 3 and the third step, written out."""
    make_version_3(path)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript("""
            ALTER TABLE tasks ADD COLUMN commit_id TEXT;
            ALTER TABLE receipts ADD COLUMN decisions TEXT NOT NULL DEFAULT '[]';
            CREATE TABLE phases (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, path TEXT NOT NULL,
                base_commit TEXT NOT NULL, approval TEXT NOT NULL, branch TEXT NOT NULL,
                state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
                approved INTEGER NOT NULL DEFAULT 0, starts INTEGER NOT NULL DEFAULT 1,
                continues INTEGER NOT NULL DEFAULT 0, commit_id TEXT,
                created_at TEXT NOT NULL);
            CREATE TABLE phase_tasks (
                phase_id TEXT NOT NULL REFERENCES phases (id), position INTEGER NOT NULL,
                task_id TEXT NOT NULL UNIQUE, PRIMARY KEY (phase_id, position));
            CREATE TABLE phase_events (
                id INTEGER PRIMARY KEY, phase_id TEXT NOT NULL REFERENCES phases (id),
                time TEXT NOT NULL, from_state TEXT NOT NULL, to_state TEXT NOT NULL,
                reason TEXT NOT NULL);
            CREATE TABLE phase_checks (
                id INTEGER PRIMARY KEY, phase_id TEXT NOT NULL REFERENCES phases (id),
                round INTEGER NOT NULL, commit_id TEXT NOT NULL, name TEXT NOT NULL,
                status TEXT NOT NULL, exit_code INTEGER, seconds REAL NOT NULL,
                summary TEXT NOT NULL, time TEXT NOT NULL);
            INSERT INTO phases VALUES ('p', 't', 'p.toml', 'abc', 'auto', 'b', 'running', '',
                0, 1, 0, NULL, 't0');
            INSERT INTO phase_tasks VALUES ('p', 0, 'a');
            INSERT INTO phase_events VALUES (1, 'p', 't0', 'running', 'running', 'r');
            INSERT INTO phase_checks VALUES (1, 'p', 1, 'c', 'unit', 'passed', 0, 1.5, 's', 't0');
            PRAGMA user_version = 4;
        """)


class FourthUpgradeTests(StoreTestCase):
    def test_version_4_keeps_every_value_and_gets_the_schema_of_a_new_file(self):
        make_version_4(self.path)
        tables = (*TABLES, "reviews", "phases", "phase_tasks", "phase_events", "phase_checks")

        def values(path):
            with contextlib.closing(sqlite3.connect(path)) as db:
                return {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in tables}

        old = values(self.path)
        store = self.open_store()
        self.assertEqual(store.sources(), [])
        store.close()
        new = values(self.path)
        self.assertEqual(new.pop("tasks"), [(*row, None, None, None) for row in old["tasks"]])
        self.assertEqual(new.pop("runs"), [(*row, None, None, None, None) for row in old["runs"]])
        self.assertEqual(new.pop("receipts"), [(*row, "{}") for row in old["receipts"]])
        self.assertEqual(
            new, {name: rows for name, rows in old.items()
                  if name not in ("tasks", "runs", "receipts")}
        )
        backup = self.folder / "state.db.v4.bak"
        self.assertEqual(schema(backup)[2], (4,))
        self.assertEqual(values(backup), old)
        Store.open(self.folder / "new.db").close()
        self.assertEqual(schema(self.path), schema(self.folder / "new.db"))


def make_version_5(path: Path) -> None:
    """A database of version 5: version 4 and the fourth step, written out."""
    make_version_4(path)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript("""
            CREATE TABLE sources (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, role TEXT NOT NULL,
                parent TEXT REFERENCES sources (id));
            CREATE TABLE shares (
                source_id TEXT NOT NULL REFERENCES sources (id), since TEXT NOT NULL,
                until TEXT NOT NULL, package TEXT NOT NULL,
                PRIMARY KEY (source_id, since, package));
            CREATE TABLE requests (
                source_id TEXT NOT NULL REFERENCES sources (id), number INTEGER NOT NULL,
                time TEXT NOT NULL, model TEXT NOT NULL, input INTEGER NOT NULL,
                cache_read INTEGER NOT NULL, write_5m INTEGER NOT NULL,
                write_1h INTEGER NOT NULL, output INTEGER NOT NULL, cost REAL,
                PRIMARY KEY (source_id, number));
            CREATE TABLE outputs (
                source_id TEXT NOT NULL REFERENCES sources (id), number INTEGER NOT NULL,
                part INTEGER NOT NULL, request INTEGER NOT NULL, tool TEXT NOT NULL,
                characters INTEGER NOT NULL, path TEXT, files INTEGER NOT NULL,
                PRIMARY KEY (source_id, number, part));
            INSERT INTO sources VALUES ('s', 'run', 'coder', NULL);
            INSERT INTO shares VALUES ('s', '0', '9', 'a');
            INSERT INTO requests VALUES ('s', 1, 't0', 'm', 1, 2, 3, 4, 5, 0.5);
            INSERT INTO outputs VALUES ('s', 1, 1, 1, 'Read', 7, 'f', 1);
            PRAGMA user_version = 5;
        """)


class FifthUpgradeTests(StoreTestCase):
    def test_version_5_keeps_every_value_and_gets_the_schema_of_a_new_file(self):
        make_version_5(self.path)
        tables = (
            *TABLES, "reviews", "phases", "phase_tasks", "phase_events", "phase_checks",
            "sources", "shares", "requests", "outputs",
        )

        def values(path):
            with contextlib.closing(sqlite3.connect(path)) as db:
                return {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in tables}

        old = values(self.path)
        store = self.open_store()
        self.assertEqual({(t.rerun_of, t.coder_model) for t in store.tasks()}, {(None, None)})
        store.close()
        new = values(self.path)
        self.assertEqual(new.pop("tasks"), [(*row, None, None, None) for row in old["tasks"]])
        self.assertEqual(new.pop("runs"), [(*row, None, None, None, None) for row in old["runs"]])
        self.assertEqual(new.pop("receipts"), [(*row, "{}") for row in old["receipts"]])
        self.assertEqual(
            new, {name: rows for name, rows in old.items()
                  if name not in ("tasks", "runs", "receipts")}
        )
        backup = self.folder / "state.db.v5.bak"
        self.assertEqual(schema(backup)[2], (5,))
        self.assertEqual(values(backup), old)
        Store.open(self.folder / "new.db").close()
        self.assertEqual(schema(self.path), schema(self.folder / "new.db"))


class RerunStoreTests(StoreTestCase):
    def test_another_coder_model_is_a_conflict(self):
        store = self.store_with_task()
        added = store.add_task("b", **TASK, rerun_of="a", coder_model="x")
        self.assertEqual(store.add_task("b", **TASK, rerun_of="a", coder_model="x"), added)
        with self.assertRaisesRegex(TaskConflict, "other content"):
            store.add_task("b", **TASK, rerun_of="a", coder_model="y")


class PhaseStoreTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.store = self.open_store()
        self.create("p", ["a", "b"])

    def create(self, phase_id, task_ids):
        return self.store.create_phase(
            phase_id, title="t", path="p.toml", base_commit="c", approval="phase",
            branch=f"botbattery/{phase_id}", task_ids=task_ids,
        )

    def add(self, task_id, **more):
        return self.store.add_task(
            task_id, title="t", base_commit="c", contract="code", prompt="x",
            branch="b", limits={}, **more,
        )

    def test_ids_are_taken_and_held(self):
        self.add("other")
        for phase_id, ids in (("p", ["x"]), ("a", ["x"]), ("other", ["x"]),
                              ("q", ["other"]), ("q", ["p"]), ("q", ["b"])):
            with self.subTest(phase_id=phase_id, ids=ids):
                with self.assertRaises(TaskConflict):
                    self.create(phase_id, ids)
        for task_id, more in (("p", {}), ("a", {}), ("a", {"phase": "q"})):
            with self.subTest(task_id=task_id, more=more), self.assertRaises(TaskConflict):
                self.add(task_id, **more)
        self.add("a", phase="p")
        self.assertEqual(self.add("a").id, "a")  # once added, as any task
        self.assertEqual(self.store.phase_task_ids("p"), ["a", "b"])

    def test_only_the_allowed_moves(self):
        allowed = {
            "running": {"waiting_approval", "waiting_human", "finishing", "rejected"},
            "waiting_approval": {"running"},
            "waiting_human": {"running"},
            "finishing": {"accepted", "waiting_human"},
        }
        for from_state in PhaseState:
            for to_state in PhaseState:
                expected = to_state in allowed.get(from_state, ())
                self.assertEqual(
                    to_state in store_module.PHASE_TRANSITIONS.get(from_state, ()), expected
                )
        with self.assertRaises(BadTransition):
            self.store.phase_transition("p", PhaseState.RUNNING, PhaseState.ACCEPTED, "r")
        with self.assertRaises(WrongState):
            self.store.phase_transition("p", PhaseState.FINISHING, PhaseState.ACCEPTED, "r")
        self.assertEqual(self.store.phase("p").state, PhaseState.RUNNING)
        with self.assertRaises(UnknownPhase):
            self.store.phase("none")


class ReviewStoreTests(StoreTestCase):
    def reviewing(self):
        """Return a store whose task is in review, and the coder's run."""
        store = self.store_with_task(State.REVIEWING)
        return store, store.runs("a")[0].id

    def add(self, store, run_id, answer="approve", tree="t"):
        store.add_review(run_id, tree=tree, answer=answer, findings=[{"text": answer}])

    def everything(self, store, run_id):
        return snapshot(store), store.latest_review(run_id)

    def test_a_review_is_a_run_of_its_own_beside_the_coders(self):
        store, coder = self.reviewing()
        events = store.events("a")
        run_id = store.start_review(coder, model="r")
        run = store.run(run_id)
        self.assertEqual(
            (run.role, run.model, run.judged_run, run.ended_at),
            (Role.REVIEWER, "r", coder, None),
        )
        self.assertIsNone(store.run(coder).ended_at)
        self.assertEqual(store.events("a"), events)
        self.assertIsNone(store.latest_review(run_id))
        self.add(store, run_id, "changes")
        self.add(store, run_id)
        latest = store.latest_review(run_id)
        self.assertEqual(
            (latest.run_id, latest.tree, latest.answer, latest.findings),
            (run_id, "t", "approve", [{"text": "approve"}]),
        )
        store.end_review(run_id, Verdict.ACCEPTED, "ok", turns=4)
        run = store.run(run_id)
        self.assertEqual((run.verdict, run.reason, run.turns), (Verdict.ACCEPTED, "ok", 4))
        self.assertEqual(store.task("a").state, State.REVIEWING)

    def test_transition_acts_on_the_coders_run_only(self):
        store, coder = self.reviewing()
        run_id = store.start_review(coder, model="r")
        store.transition("a", State.REVIEWING, State.WORKING, "repair", turns=3)
        self.assertEqual((store.run(coder).turns, store.run(run_id).turns), (3, 0))
        self.assertEqual(
            (store.run(coder).review_repairs, store.run(coder).check_repairs), (1, 0)
        )
        self.assertIsNone(store.run(run_id).ended_at)

    def test_each_cause_has_its_own_repairs(self):
        store, coder = self.reviewing()
        store.transition("a", State.REVIEWING, State.WORKING, "r", repairs=1)
        store.transition("a", State.WORKING, State.CHECKING, "again")
        store.transition("a", State.CHECKING, State.WORKING, "r", repairs=1)
        store.transition("a", State.WORKING, State.CHECKING, "again")
        store.transition("a", State.CHECKING, State.REVIEWING, "again")
        with self.assertRaises(BadTransition):
            store.transition("a", State.REVIEWING, State.WORKING, "r", repairs=1)

    def test_what_ends_the_coders_run_ends_the_open_review(self):
        cases = {
            State.READY: Verdict.INTERRUPTED,
            State.CANCELLED: Verdict.CANCELLED,
            State.REJECTED: Verdict.INTERRUPTED,
            State.WAITING_QUOTA: Verdict.INTERRUPTED,
            State.WAITING_HUMAN: Verdict.INTERRUPTED,
        }
        store = self.open_store()
        for target, expected in cases.items():
            with self.subTest(target):
                store.add_task(target, **TASK)
                advance(store, target, State.REVIEWING)
                coder = store.runs(target)[0].id
                run_id = store.start_review(coder, model="r")
                store.transition(target, State.REVIEWING, target, "why")
                run = store.run(run_id)
                self.assertEqual((run.verdict, run.reason), (expected, "why"))
                self.assertIsNotNone(store.run(coder).ended_at)

    def test_the_review_can_end_before_its_coder(self):
        store, coder = self.reviewing()
        run_id = store.start_review(coder, model="r")
        store.end_review(run_id, Verdict.REJECTED, "limit")
        store.transition("a", State.REVIEWING, State.WAITING_HUMAN, "why")
        self.assertEqual(store.run(run_id).reason, "limit")
        self.assertEqual(store.run(coder).verdict, Verdict.REJECTED)

    def test_a_wait_for_a_human_can_be_called_interrupted(self):
        store, coder = self.reviewing()
        store.transition("a", State.REVIEWING, State.WAITING_HUMAN, "why", interrupted=True)
        self.assertEqual(store.run(coder).verdict, Verdict.INTERRUPTED)

    def test_end_run_refused_work_waits_for_a_human(self):
        store = self.open_store()
        for state, expected in [
            (State.PREPARING, State.REJECTED), (State.WORKING, State.WAITING_HUMAN),
            (State.CHECKING, State.WAITING_HUMAN), (State.REVIEWING, State.WAITING_HUMAN),
            (State.COMMITTING, State.REJECTED),
        ]:
            with self.subTest(state):
                store.add_task(state, **TASK)
                advance(store, state, state)
                run_id = store.runs(state)[0].id
                store.end_run(run_id, Verdict.REJECTED, "bad")
                self.assertEqual(store.task(state).state, expected)
                self.assertEqual(store.run(run_id).verdict, Verdict.REJECTED)

    def test_a_second_open_review_or_coders_run_is_refused(self):
        store, coder = self.reviewing()
        store.start_review(coder, model="r")
        before = snapshot(store)
        with self.assertRaises(WrongState):
            store.start_review(coder, model="r")
        self.assertEqual(snapshot(store), before)
        other = sqlite3.connect(self.path)
        self.addCleanup(other.close)
        for role in ("coder", "reviewer"):
            with self.subTest(role), self.assertRaisesRegex(sqlite3.IntegrityError, "UNIQUE"):
                other.execute(
                    "INSERT INTO runs (id, task_id, started_at, role)"
                    " VALUES ('r2', 'a', 'now', ?)", (role,)
                )

    def test_reviews_cannot_be_changed_or_deleted(self):
        store, coder = self.reviewing()
        self.add(store, store.start_review(coder, model="r"))
        other = sqlite3.connect(self.path)
        self.addCleanup(other.close)
        for statement in ("UPDATE reviews SET tree = 'x'", "DELETE FROM reviews"):
            with self.subTest(statement):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "reviews are never"):
                    other.execute(statement)

    def test_calls_in_a_wrong_state_change_nothing(self):
        store = self.store_with_task(State.CHECKING)
        coder = store.runs("a")[0].id
        with self.assertRaises(WrongState):
            store.start_review(coder, model="r")  # not reviewing yet
        store.transition("a", State.CHECKING, State.REVIEWING, "r")
        ended = store.start_review(coder, model="r")
        store.end_review(ended, Verdict.INTERRUPTED, "gone")
        before = self.everything(store, ended)
        calls = {
            "a review of a review": lambda: store.start_review(ended, model="r"),
            "add to an ended review": lambda: self.add(store, ended),
            "add to a coder": lambda: self.add(store, coder),
            "add to no run": lambda: self.add(store, "run-none"),
            "end twice": lambda: store.end_review(ended, Verdict.ACCEPTED, "x"),
            "end a coder": lambda: store.end_review(coder, Verdict.ACCEPTED, "x"),
            "end_run of a review": lambda: store.end_run(ended, Verdict.ACCEPTED, "x"),
        }
        for name, call in calls.items():
            with self.subTest(name):
                with self.assertRaises(WrongState):
                    call()
                self.assertEqual(self.everything(store, ended), before)
        store.transition("a", State.REVIEWING, State.READY, "over")
        with self.assertRaises(WrongState):
            store.start_review(coder, model="r")

    def test_the_last_answered_review_of_a_run(self):
        store, coder = self.reviewing()
        self.assertIsNone(store.last_answered_review(coder))

        def review(verdict, *answers):
            run_id = store.start_review(coder, model="r")
            for answer in answers:
                self.add(store, run_id, answer, tree=run_id)
            store.end_review(run_id, verdict, "r")
            return run_id

        first = review(Verdict.ACCEPTED, "changes")
        review(Verdict.ACCEPTED, "changes", "approve")  # its newest counts
        review(Verdict.INTERRUPTED, "changes")
        open_run = store.start_review(coder, model="r")
        self.add(store, open_run, "changes")
        self.assertEqual(store.last_answered_review(coder).run_id, first)
        self.assertIsNone(store.last_answered_review("run-none"))


class ProcessTests(StoreTestCase):
    def child(self, body: str, stderr: int | None = None) -> subprocess.Popen:
        code = "import os, signal, subprocess, sys, time\n"
        code += "from botbattery.store import *\n"
        code += f"store = Store.open({str(self.path)!r})\n"
        code += textwrap.dedent(body)
        process = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.kill)
        return process

    def test_second_harness_is_refused(self):
        self.open_store()
        with self.assertRaises(HarnessRunning):
            Store.open(self.path)
        process = self.child("", stderr=subprocess.PIPE)
        _, errors = process.communicate(timeout=10)
        self.assertIn("HarnessRunning", errors)

    def test_killed_harness_leaves_no_lock_and_keeps_its_state(self):
        process = self.child(
            f"""
            store.add_task("a", **{TASK!r})
            run_id = store.start_run("a")
            print(run_id, flush=True)
            time.sleep(30)
            """
        )
        run_id = process.stdout.readline().strip()
        with self.assertRaises(HarnessRunning):
            Store.open(self.path)
        process.send_signal(signal.SIGKILL)
        process.wait(10)
        store = self.open_store()
        self.assertEqual(store.task("a").state, State.PREPARING)
        self.assertIsNone(store.run(run_id).ended_at)

    def test_close_releases_the_lock_that_a_forked_child_shares(self):
        store = self.open_store()
        pid = os.fork()
        if pid == 0:
            time.sleep(30)
            os._exit(0)
        self.addCleanup(os.waitpid, pid, 0)
        self.addCleanup(self.kill, pid)
        store.close()
        self.open_store()

    def test_a_living_child_of_the_harness_does_not_keep_the_lock(self):
        process = self.child(
            """
            sleeper = subprocess.Popen(
                ["sleep", "30"], close_fds=False, stdout=subprocess.DEVNULL
            )
            print(sleeper.pid, flush=True)
            os._exit(0)
            """
        )
        pid = int(process.stdout.readline())
        self.addCleanup(self.kill, pid)
        process.wait(10)
        os.kill(pid, 0)  # still alive
        self.open_store()

    @staticmethod
    def kill(pid: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)

    def test_a_crash_after_any_call_leaves_task_and_run_consistent(self):
        calls = [
            f"store.add_task('a', **{TASK!r})",
            "run = store.start_run('a')",
            "store.transition('a', State.PREPARING, State.WORKING, 'r')",
            "store.transition('a', State.WORKING, State.CHECKING, 'r')",
            "store.transition('a', State.CHECKING, State.REVIEWING, 'r')",
            "store.transition('a', State.REVIEWING, State.COMMITTING, 'r')",
            "store.set_commit_plan(run, {'tree': 't'})",
            "store.end_run(run, Verdict.ACCEPTED, 'r')",
        ]
        for count in range(1, len(calls) + 1):
            with self.subTest(calls[count - 1]):
                for file in self.folder.iterdir():
                    file.unlink()
                script = "\n".join(calls[:count])
                script += "\nos.kill(os.getpid(), signal.SIGKILL)\n"
                self.assertEqual(self.child(script).wait(10), -signal.SIGKILL)
                with Store.open(self.path) as store:
                    runs = store.runs("a")
                    is_open = [run for run in runs if run.ended_at is None]
                    idle = store.task("a").state in (State.READY, State.ACCEPTED)
                    self.assertEqual(len(is_open), 0 if idle else 1)
                    self.assertEqual(len(runs), 0 if count == 1 else 1)


def make_version_6(path: Path) -> None:
    """A database of version 6: version 5 and the fifth step, written out."""
    make_version_5(path)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript("""
            ALTER TABLE tasks ADD COLUMN rerun_of TEXT REFERENCES tasks (id);
            ALTER TABLE tasks ADD COLUMN coder_model TEXT;
            PRAGMA user_version = 6;
        """)


class SixthUpgradeTests(StoreTestCase):
    def test_version_6_keeps_every_value_and_gets_the_schema_of_a_new_file(self):
        make_version_6(self.path)
        tables = (
            *TABLES, "reviews", "phases", "phase_tasks", "phase_events", "phase_checks",
            "sources", "shares", "requests", "outputs",
        )

        def values(path):
            with contextlib.closing(sqlite3.connect(path)) as db:
                return {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in tables}

        old = values(self.path)
        store = self.open_store()
        self.assertEqual(
            [(run.kind, run.image, run.botbattery) for run in store.runs("a")],
            [(None, None, None)],
        )
        store.close()
        new = values(self.path)
        self.assertEqual(new.pop("tasks"), [(*row, None) for row in old["tasks"]])
        self.assertEqual(new.pop("runs"), [(*row, None, None, None, None) for row in old["runs"]])
        self.assertEqual(new.pop("receipts"), [(*row, "{}") for row in old["receipts"]])
        self.assertEqual(
            new, {name: rows for name, rows in old.items()
                  if name not in ("tasks", "runs", "receipts")}
        )
        backup = self.folder / "state.db.v6.bak"
        self.assertEqual(schema(backup)[2], (6,))
        self.assertEqual(values(backup), old)
        Store.open(self.folder / "new.db").close()
        self.assertEqual(schema(self.path), schema(self.folder / "new.db"))


def make_version_7(path: Path) -> None:
    """A database of version 7: version 6 and the sixth step, written out."""
    make_version_6(path)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript("""
            ALTER TABLE runs ADD COLUMN kind TEXT;
            ALTER TABLE runs ADD COLUMN image TEXT;
            ALTER TABLE runs ADD COLUMN botbattery TEXT;
            PRAGMA user_version = 7;
        """)


class SeventhUpgradeTests(StoreTestCase):
    def test_version_7_keeps_every_value_and_gets_the_schema_of_a_new_file(self):
        make_version_7(self.path)
        tables = (
            *TABLES, "reviews", "phases", "phase_tasks", "phase_events", "phase_checks",
            "sources", "shares", "requests", "outputs",
        )

        def values(path):
            with contextlib.closing(sqlite3.connect(path)) as db:
                return {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in tables}

        old = values(self.path)
        store = self.open_store()
        self.assertEqual(store.latest_receipt("run-1").message, {})
        store.close()
        new = values(self.path)
        self.assertEqual(new.pop("receipts"), [(*row, "{}") for row in old["receipts"]])
        self.assertEqual(new.pop("tasks"), [(*row, None) for row in old["tasks"]])
        self.assertEqual(new.pop("runs"), [(*row, None) for row in old["runs"]])
        self.assertEqual(
            new, {name: rows for name, rows in old.items()
                  if name not in ("tasks", "runs", "receipts")}
        )
        self.assertEqual(values(self.folder / "state.db.v7.bak"), old)
        Store.open(self.folder / "new.db").close()
        self.assertEqual(schema(self.path), schema(self.folder / "new.db"))


def make_version_8(path: Path) -> None:
    """A database of version 8: version 7 and the seventh step, written out."""
    make_version_7(path)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript("""
            ALTER TABLE receipts ADD COLUMN message TEXT NOT NULL DEFAULT '{}';
            PRAGMA user_version = 8;
        """)


class EighthUpgradeTests(StoreTestCase):
    def test_version_8_keeps_every_value_and_gets_the_schema_of_a_new_file(self):
        make_version_8(self.path)
        tables = (
            *TABLES, "reviews", "phases", "phase_tasks", "phase_events", "phase_checks",
            "sources", "shares", "requests", "outputs",
        )

        def values(path):
            with contextlib.closing(sqlite3.connect(path)) as db:
                return {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in tables}

        old = values(self.path)
        store = self.open_store()
        self.assertEqual({task.worker for task in store.tasks()}, {None})
        store.close()
        new = values(self.path)
        self.assertEqual(new.pop("tasks"), [(*row, None) for row in old["tasks"]])
        self.assertEqual(new.pop("runs"), [(*row, None) for row in old["runs"]])
        self.assertEqual(
            new, {name: rows for name, rows in old.items() if name not in ("tasks", "runs")}
        )
        backup = self.folder / "state.db.v8.bak"
        self.assertEqual(schema(backup)[2], (8,))
        self.assertEqual(values(backup), old)
        Store.open(self.folder / "new.db").close()
        self.assertEqual(schema(self.path), schema(self.folder / "new.db"))


def make_version_9(path: Path) -> None:
    """A database of version 9: version 8 and the eighth step, written out."""
    make_version_8(path)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript("""
            ALTER TABLE tasks ADD COLUMN worker TEXT;
            PRAGMA user_version = 9;
        """)


class NinthUpgradeTests(StoreTestCase):
    def test_version_9_keeps_every_value_and_gets_the_schema_of_a_new_file(self):
        make_version_9(self.path)
        tables = (
            *TABLES, "reviews", "phases", "phase_tasks", "phase_events", "phase_checks",
            "sources", "shares", "requests", "outputs",
        )

        def values(path):
            with contextlib.closing(sqlite3.connect(path)) as db:
                return {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in tables}

        old = values(self.path)
        store = self.open_store()
        runs = [run for task in store.tasks() for run in store.runs(task.id)]
        self.assertTrue(runs)
        self.assertEqual({run.script for run in runs}, {None})
        store.close()
        new = values(self.path)
        self.assertEqual(new.pop("runs"), [(*row, None) for row in old["runs"]])
        self.assertEqual(new, {name: rows for name, rows in old.items() if name != "runs"})
        backup = self.folder / "state.db.v9.bak"
        self.assertEqual(schema(backup)[2], (9,))
        self.assertEqual(values(backup), old)
        Store.open(self.folder / "new.db").close()
        self.assertEqual(schema(self.path), schema(self.folder / "new.db"))


class ScriptStoreTests(StoreTestCase):
    def test_the_script_of_a_run_is_kept_and_it_has_no_model(self):
        store = self.store_with_task()
        run_id = store.start_run("a", kind="python", script="tools/measure.py")
        store.close()
        run = self.open_store().run(run_id)
        self.assertEqual((run.script, run.model), ("tools/measure.py", None))


class WorkerStoreTests(StoreTestCase):
    def test_the_worker_is_kept_after_the_store_is_opened_again(self):
        store = self.store_with_task()
        store.add_task("b", **TASK, worker="beta")
        store.close()
        self.assertEqual(self.open_store().task("b").worker, "beta")

    def conflict(self, first, second):
        store = self.store_with_task()
        added = store.add_task("b", **TASK, worker=first)
        self.assertEqual(store.add_task("b", **TASK, worker=first), added)
        with self.assertRaisesRegex(TaskConflict, "other content"):
            store.add_task("b", **TASK, worker=second)

    def test_another_worker_is_a_conflict(self):
        self.conflict("alpha", "beta")

    def test_a_worker_and_then_none_is_a_conflict(self):
        self.conflict("alpha", None)

    def test_none_and_then_a_worker_is_a_conflict(self):
        self.conflict(None, "alpha")


class MessageStoreTests(StoreTestCase):
    def test_a_message_comes_back_as_it_was(self):
        store = self.store_with_task()
        run_id = store.start_run("a")
        message = {"s": [["a", []], "\ud800", "é\n"], "n": 1.5, "b": False}
        receipt = dict(
            tree="t", base="b", outcome="done", summary="s", files=[], contract_version="1"
        )
        store.add_receipt(run_id, **receipt, message=message)
        self.assertEqual(store.latest_receipt(run_id).message, message)
        store.add_receipt(run_id, **receipt)
        self.assertEqual(store.latest_receipt(run_id).message, {})


class RanOnStoreTests(StoreTestCase):
    def reviewing(self, **values):
        store = self.store_with_task()
        run_id = store.start_run("a", **values)
        for state in (State.WORKING, State.CHECKING, State.REVIEWING):
            store.transition("a", store.task("a").state, state, "r")
        return store, run_id

    def recorded(self, store, run_id):
        run = store.run(run_id)
        return run.kind, run.image, run.botbattery

    def test_both_runs_with_the_new_values(self):
        store, run_id = self.reviewing(kind="k", botbattery="1+a")
        review_id = store.start_review(run_id, model="r", kind="l", botbattery="1+b")
        self.assertEqual(self.recorded(store, run_id), ("k", None, "1+a"))
        self.assertEqual(self.recorded(store, review_id), ("l", None, "1+b"))

    def test_both_runs_without_them(self):
        store, run_id = self.reviewing()
        review_id = store.start_review(run_id, model="r")
        self.assertEqual(self.recorded(store, run_id), (None, None, None))
        self.assertEqual(self.recorded(store, review_id), (None, None, None))

    def test_set_image_of_an_open_run(self):
        store, run_id = self.reviewing()
        review_id = store.start_review(run_id, model="r")
        store.set_image(review_id, "sha256:1")
        self.assertEqual(store.run(review_id).image, "sha256:1")
        self.assertIsNone(store.run(run_id).image)

    def test_set_image_of_an_ended_run(self):
        store, run_id = self.reviewing()
        store.end_run(run_id, Verdict.CANCELLED, "r")
        with self.assertRaisesRegex(store_module.WrongState, "has already ended"):
            store.set_image(run_id, "sha256:1")
        self.assertIsNone(store.run(run_id).image)

    def test_set_image_of_an_unknown_run(self):
        with self.assertRaises(store_module.UnknownRun):
            self.open_store().set_image("run-none", "sha256:1")


if __name__ == "__main__":
    unittest.main()
