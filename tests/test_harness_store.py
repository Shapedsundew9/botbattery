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

from tools.harness.store import (
    TRANSITIONS,
    BadTransition,
    HarnessRunning,
    State,
    Store,
    StoreError,
    TaskConflict,
    UnknownTask,
    Usage,
    Verdict,
    WrongState,
    request_cancel,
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
    State.COMMITTING: [
        State.PREPARING,
        State.WORKING,
        State.CHECKING,
        State.COMMITTING,
    ],
    State.WAITING_HUMAN: [State.WAITING_HUMAN],
    State.REJECTED: [State.PREPARING, State.REJECTED],
    State.CANCELLED: [State.CANCELLED],
}
PATHS[State.ACCEPTED] = [*PATHS[State.COMMITTING], State.ACCEPTED]

# The allowed pairs as the brief states them, written again on purpose.
ALLOWED = {
    "ready": "preparing cancelled waiting_human",
    "preparing": "working ready rejected cancelled",
    "working": "checking ready rejected cancelled",
    "checking": "committing working ready rejected cancelled",
    "committing": "accepted rejected",
    "waiting_human": "ready cancelled",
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

    def test_waiting_quota_is_known_but_unreachable(self):
        self.assertNotIn(
            State.WAITING_QUOTA, set().union(*TRANSITIONS.values(), TRANSITIONS)
        )

    def test_wrong_from_state_changes_nothing(self):
        store = self.store_with_task(State.WORKING)
        before = snapshot(store)
        with self.assertRaises(WrongState):
            store.transition("a", State.CHECKING, State.COMMITTING, "why")
        self.assertEqual(snapshot(store), before)

    def test_unknown_task(self):
        store = self.open_store()
        with self.assertRaises(UnknownTask):
            store.transition("nope", State.READY, State.PREPARING, "why")

    def test_a_run_has_one_repair(self):
        store = self.store_with_task(State.CHECKING)
        run_id = store.runs("a")[0].id
        self.assertFalse(store.run(run_id).repair_used)
        store.transition("a", State.CHECKING, State.WORKING, "repair", turns=3)
        self.assertEqual(
            (store.run(run_id).repair_used, store.run(run_id).turns), (True, 3)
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
        self.assertEqual(store.usage_totals(run_id), Usage(20, 40, 60, 80))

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
            database("PRAGMA user_version = 2")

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


class ProcessTests(StoreTestCase):
    def child(self, body: str, stderr: int | None = None) -> subprocess.Popen:
        code = "import os, signal, subprocess, sys, time\n"
        code += "from tools.harness.store import *\n"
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
            "store.transition('a', State.CHECKING, State.COMMITTING, 'r')",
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


if __name__ == "__main__":
    unittest.main()
