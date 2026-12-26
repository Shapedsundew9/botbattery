"""The gates of the harness, shown on real processes and real repositories.

``python -m unittest -v tests.test_harness_gates`` reads as the proof. The harness runs as
a child process (`harness_child`), with a fake worker and local checks: no Docker, no model.

To kill it in a known state, the child waits at a chosen point (a marker file says that it
is there), the database says which state the task is in, and then the child gets SIGKILL.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from tests import harness_child
from botbattery.recorder import read_transcript
from botbattery.store import Role, State, Store, Verdict
from botbattery.workspace import git

IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
WAIT = 30  # seconds that one child process may take
# Passes if work.txt is "good". While the file argv[1] exists it says so in argv[2] and waits.
CHECK = """\
import os, sys, time
if os.path.exists(sys.argv[1]):
    open(sys.argv[2], "w").close()
    time.sleep(60)
sys.exit(0 if open("work.txt").read() == "good" else 1)
"""
TASK = """id = "t"
title = "Title"
contract = "code"
prompt = "Write good into work.txt."
"""


def write(name, content):
    return {"write": name, "content": content}


def submit(*files):
    return {"submit": {
        "outcome": "done", "summary": "did it", "files_changed": list(files),
        "contract_version": 1,
    }}


GOOD = [[write("work.txt", "good"), submit("work.txt")]]


def answer(value, *findings):
    return [{"submit": {"answer": value, "findings": list(findings)}}]


OBJECTION = answer(
    "changes", {"severity": "must_fix", "file": "work.txt", "line": 1, "text": "add a file"}
)


class GateCase(unittest.TestCase):
    """A scratch repository with one task, and the means to run the harness on it."""

    def setUp(self):
        memory = "/dev/shm" if Path("/dev/shm").is_dir() else None
        temp = tempfile.TemporaryDirectory(dir=memory)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.mark = uuid.uuid4().hex
        self.addCleanup(self.kill_leftovers)
        self.repo, self.tmp = self.root / "repo", self.root / "tmp"
        self.data = self.repo / ".botbattery"
        self.hold_check, self.reached = self.root / "hold-check", self.root / "reached"
        self.prompts = self.root / "prompts"
        self.tmp.mkdir()
        self.task_file = self.root / "task.toml"
        self.task_file.write_text(TASK)
        command = [sys.executable, "-c", CHECK, str(self.hold_check), str(self.reached)]
        self.contract = (
            "version = 1\n[limits]\nminutes = 5\nturns = 20\ntokens = 100000\n"
            f'[[checks]]\nname = "unit"\ncommand = {json.dumps(command)}\ntimeout_seconds = 90\n'
        )
        (self.repo / ".harness" / "contracts").mkdir(parents=True)
        (self.repo / ".harness" / "contracts" / "code.toml").write_text(self.contract)
        (self.repo / ".harness" / "project.toml").write_text(
            '[models]\ncoder = "fake"\nreviewer = "fake"\n'
        )
        (self.repo / ".gitignore").write_text(".botbattery/\n")
        (self.repo / "a.txt").write_text("a\n")
        git(self.repo, "init", "--quiet", "--initial-branch=main", "--template=")
        git(self.repo, "add", "-A")
        git(self.repo, *IDENTITY, "commit", "--quiet", "-m", "base")
        self.base = self.output("rev-parse", "HEAD")
        self.before = self.user_repository()

    def kill_leftovers(self):
        for pid in harness_child.marked(self.mark):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def start(self, turns, hold=None, **more):
        """Start `botbattery run` as a process of its own."""
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({
            "turns": turns, "hold": hold, "reached": str(self.reached),
            "prompts": str(self.prompts), **more,
        }))
        environment = os.environ | {harness_child.MARK: self.mark, "TMPDIR": str(self.tmp)}
        with (self.root / "output").open("wb") as output:
            process = subprocess.Popen(
                [sys.executable, harness_child.__file__, str(plan), "run", str(self.task_file)],
                cwd=self.repo, env=environment, stdin=subprocess.DEVNULL,
                stdout=output, stderr=output,
            )
        self.addCleanup(process.wait, WAIT)
        self.addCleanup(process.kill)
        return process

    def run_harness(self, turns):
        """Run the command to its end and return its exit code and output."""
        code = self.start(turns).wait(WAIT)
        return code, (self.root / "output").read_text()

    def output(self, *args):
        return git(self.repo, *args).decode().strip()

    def refs(self):
        return set(self.output("for-each-ref", "--format=%(refname)").split())

    def user_repository(self):
        """What the harness must leave as it was; refs are compared on their own."""
        files = {
            str(path.relative_to(self.repo)): path.read_bytes()
            for path in self.repo.rglob("*")
            if path.is_file() and path.relative_to(self.repo).parts[0]
            not in (".git", ".botbattery")
        }
        return (
            self.output("symbolic-ref", "HEAD"), self.output("rev-parse", "main"),
            self.output("ls-files", "--stage"), self.output("status", "--porcelain"),
            (self.repo / ".git" / "config").read_bytes(), files,
        )

    def store(self):
        return Store.open_readonly(self.data / "harness.db")

    def state(self):
        with self.store() as store:
            return store.task("t").state

    def all_runs(self):
        with self.store() as store:
            return store.runs("t")

    def runs(self):
        """Return the coder's runs."""
        return [run for run in self.all_runs() if run.role == Role.CODER]

    def reviews(self):
        return [run for run in self.all_runs() if run.role == Role.REVIEWER]

    def reason(self):
        with self.store() as store:
            return store.events("t")[-1].reason

    def transcript_path(self, run_id):
        return self.data / "runs" / run_id / "transcript.jsonl"

    def prompted(self, path=None):
        """Return the text of every prompt that the harness handed to the coder."""
        path = path or self.prompts
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def review_prompts(self):
        return self.prompted(self.root / "prompts.reviews")

    def left_in(self, kind):
        folder = self.data / kind
        return list(folder.iterdir()) if folder.exists() else []

    def wait_for(self, process, condition):
        deadline = time.monotonic() + WAIT
        while not condition():
            self.assertIsNone(process.poll(), (self.root / "output").read_text())
            self.assertLess(time.monotonic(), deadline, "the point was not reached")
            time.sleep(0.02)


class Gate2KilledHarnessTests(GateCase):
    """Kill the harness process with SIGKILL, start it again, and the task is accepted."""

    def kill(self, process, state):
        """SIGKILL the held harness in ``state``. Return its run and what it left."""
        self.assertEqual(self.state(), state)
        processes = harness_child.marked(self.mark)
        self.assertIn(process.pid, processes)
        process.send_signal(signal.SIGKILL)
        self.assertEqual(process.wait(WAIT), -signal.SIGKILL)
        self.assertEqual(self.state(), state)
        (run,) = self.runs()
        self.assertIsNone(run.ended_at)
        return run.id, processes - {process.pid}, self.transcript_path(run.id).read_bytes()

    def states_recorded(self, transcript):
        events = [json.loads(line) for line in transcript.splitlines()]
        return [event["data"]["to"] for event in events if event["kind"] == "state"]

    def restart(self, killed_run, before_kill, *, saved_work=False):
        """Start the harness again, normally, and check all that must hold afterwards."""
        code, output = self.run_harness(GOOD)
        self.assertEqual(code, 0, output)
        self.assertIn("recovery: t: recovered run", output)
        self.assertIn("accepted: branch botbattery/t", output)
        self.assertEqual(self.state(), State.ACCEPTED)

        runs = self.runs()
        accepted = runs[-1]
        self.assertEqual(accepted.verdict, Verdict.ACCEPTED)
        (commit,) = self.output("rev-list", f"{self.base}..botbattery/t").split()
        trailed = self.output(
            "log", "--all", "--format=%H", f"--grep=^Botbattery-Run: {accepted.id}$"
        )
        self.assertEqual(trailed.split(), [commit])
        self.assertEqual(self.output("show", "botbattery/t:work.txt"), "good")

        for run in self.all_runs():
            self.assertIsNotNone(run.ended_at)
            transcript = read_transcript(self.transcript_path(run.id))
            events = list(transcript)
            self.assertTrue(events)
            # Only the line that the kill may have cut is unreadable, and it is counted.
            self.assertLessEqual(transcript.unreadable, 1 if run.id == killed_run else 0)
            if run.id == killed_run:
                self.assertTrue(
                    self.transcript_path(run.id).read_bytes().startswith(before_kill),
                    "events from before the kill were lost or changed",
                )
                self.assertIn("recovery", [event["kind"] for event in events])

        self.assertEqual(self.left_in("clones"), [])
        self.assertEqual(self.left_in("judges"), [])
        locks = [*(self.repo / ".git").rglob("*.lock"), *self.data.rglob("*.lock")]
        self.assertEqual(locks, [self.data / "harness.db.lock"])
        with Store.open(self.data / "harness.db"):
            pass  # the harness lock is free
        # The child's temporary folder, its data folder and its repository are all in here.
        self.assertEqual(list(self.root.glob("**/botbattery-index-*")), [])
        self.assertEqual(harness_child.marked(self.mark), set())

        self.assertEqual(self.user_repository(), self.before)
        expected = {"refs/heads/main", "refs/heads/botbattery/t"}
        if saved_work:
            expected.add(f"refs/harness/rejected/{killed_run}")
        self.assertEqual(self.refs(), expected)
        return runs

    def test_killed_while_preparing(self):
        process = self.start(GOOD, hold="preparing")
        self.wait_for(process, self.reached.exists)
        self.assertEqual(len(self.left_in("clones")), 1)
        self.assertEqual(len(self.left_in("judges")), 1)
        run, _, before = self.kill(process, State.PREPARING)
        self.assertEqual(self.states_recorded(before), ["preparing"])

        first, _ = self.restart(run, before)

        self.assertEqual(first.verdict, Verdict.INTERRUPTED)

    def test_killed_while_working(self):
        half_done = [[write("work.txt", "half"), {"tool_call": "before-the-kill"},
                      {"linger": harness_child.HOLD_SECONDS}]]  # stays without the harness
        process = self.start(half_done)

        def worker_is_in_its_turn():
            found = self.data.glob("runs/*/transcript.jsonl")
            return any(b"before-the-kill" in path.read_bytes() for path in found)

        self.wait_for(process, worker_is_in_its_turn)
        run, others, before = self.kill(process, State.WORKING)
        self.assertTrue(
            harness_child.marked(self.mark, run) & others, "the worker was not running"
        )
        self.assertEqual(self.states_recorded(before), ["preparing", "working"])

        first, _ = self.restart(run, before, saved_work=True)

        self.assertEqual(first.verdict, Verdict.INTERRUPTED)
        self.assertEqual(self.output("show", f"refs/harness/rejected/{run}:work.txt"), "half")

    def test_killed_while_checking(self):
        self.hold_check.touch()
        process = self.start(GOOD)
        self.wait_for(process, self.reached.exists)  # written by the check itself
        run, others, before = self.kill(process, State.CHECKING)
        self.assertTrue(
            harness_child.marked(self.mark, run) & others, "the check was not running"
        )
        self.assertEqual(self.states_recorded(before), ["preparing", "working", "checking"])
        self.hold_check.unlink()

        runs = self.restart(run, before)

        self.assertEqual([r.id for r in runs], [run])  # recovery finished the same run
        self.assertEqual(len(self.prompted()), 1)  # without a second turn of a worker

    def test_killed_while_checking_leaves_no_copy_of_the_tree(self):
        self.hold_check.touch()
        process = self.start(GOOD)
        self.wait_for(process, self.reached.exists)
        run, _, before = self.kill(process, State.CHECKING)
        self.assertEqual(len(list(self.data.rglob("tree.tar"))), 1)
        self.hold_check.unlink()

        self.restart(run, before)

        self.assertEqual(list(self.data.rglob("tree.tar")), [])

    def test_killed_while_checking_as_the_tree_is_read(self):
        process = self.start(GOOD, hold="tree_in_checking")
        self.wait_for(process, self.reached.exists)
        self.assertEqual(len(list(self.data.glob("judges/*/botbattery-index-*"))), 1)
        run, _, before = self.kill(process, State.CHECKING)
        self.assertEqual(len(list(self.data.glob("judges/*/botbattery-index-*"))), 1)

        runs = self.restart(run, before)  # which finds no index folder anywhere

        self.assertEqual([r.id for r in runs], [run])

    def test_killed_while_reviewing(self):
        lingering = [{"tool_call": "the-review"}, {"linger": harness_child.HOLD_SECONDS}]
        process = self.start(GOOD, reviews=[lingering])

        def reviewer_is_in_its_turn():
            found = self.data.glob("runs/*/transcript.jsonl")
            return any(b"the-review" in path.read_bytes() for path in found)

        self.wait_for(process, reviewer_is_in_its_turn)
        self.assertEqual(self.state(), State.REVIEWING)
        others = harness_child.marked(self.mark) - {process.pid}
        process.send_signal(signal.SIGKILL)
        self.assertEqual(process.wait(WAIT), -signal.SIGKILL)
        (run,), (review,) = self.runs(), self.reviews()
        self.assertIsNone(run.ended_at)
        self.assertIsNone(review.ended_at)
        self.assertTrue(
            harness_child.marked(self.mark, review.id) & others, "the reviewer was not running"
        )
        before = self.transcript_path(run.id).read_bytes()
        self.assertEqual(
            self.states_recorded(before), ["preparing", "working", "checking", "reviewing"]
        )

        runs = self.restart(run.id, before)  # which finds the reviewer's process gone

        self.assertEqual([r.id for r in runs], [run.id])
        first, second = self.reviews()
        self.assertEqual(
            (first.verdict, second.verdict), (Verdict.INTERRUPTED, Verdict.ACCEPTED)
        )
        self.assertEqual(len(self.prompted()), 1)

    def test_killed_while_committing_before_the_commit_exists(self):
        process = self.start(GOOD, hold="before_commit")
        self.wait_for(process, self.reached.exists)
        run, _, before = self.kill(process, State.COMMITTING)
        self.assertEqual(self.states_recorded(before)[-1], "committing")
        self.assertEqual(self.refs(), {"refs/heads/main"})

        runs = self.restart(run, before)

        self.assertEqual([r.id for r in runs], [run])
        self.assertEqual(len(self.prompted()), 1)

    def test_killed_while_committing_after_the_branch_before_accepted_was_stored(self):
        process = self.start(GOOD, hold="after_commit")
        self.wait_for(process, self.reached.exists)
        run, _, before = self.kill(process, State.COMMITTING)
        commit = self.output("rev-parse", "botbattery/t")

        runs = self.restart(run, before)

        self.assertEqual([r.id for r in runs], [run])
        self.assertEqual(self.output("rev-parse", "botbattery/t"), commit)


class ReviewGateTests(GateCase):
    """A reviewer's objection is repaired once; a second one goes to a human."""

    def test_changes_twice_wait_for_a_human(self):
        turns = [*GOOD, [write("more.txt", "more"), submit("work.txt", "more.txt")]]
        code = self.start(turns, reviews=[OBJECTION]).wait(WAIT)

        output = (self.root / "output").read_text()
        self.assertEqual(code, 3, output)
        self.assertEqual(self.state(), State.WAITING_HUMAN)
        self.assertIn("asks for changes still, after the repair", self.reason())
        (run,) = self.runs()
        self.assertEqual((run.verdict, run.review_repairs), (Verdict.REJECTED, 1))
        self.assertEqual(
            [review.verdict for review in self.reviews()], [Verdict.ACCEPTED] * 2
        )
        _, repair = self.prompted()
        self.assertIn("add a file", repair)
        self.assertIn("add a file", self.review_prompts()[1])
        ref = f"refs/harness/rejected/{run.id}"
        self.assertEqual(self.refs(), {"refs/heads/main", ref})
        self.assertEqual(self.output("show", f"{ref}:more.txt"), "more")
        self.assertEqual(self.user_repository(), self.before)
        self.assertEqual(self.left_in("clones") + self.left_in("judges"), [])


class ParkedHarnessTests(GateCase):
    """A harness that is killed while it waits for quota goes on when it is started again."""

    def test_killed_while_parked(self):
        process = self.start(GOOD, hold="parked", readings=["pause"])
        self.wait_for(process, self.reached.exists)
        self.assertEqual(self.state(), State.WAITING_QUOTA)
        process.send_signal(signal.SIGKILL)
        self.assertEqual(process.wait(WAIT), -signal.SIGKILL)
        self.assertEqual((self.state(), self.runs()), (State.WAITING_QUOTA, []))
        self.assertEqual(self.prompted(), [])

        code, output = self.run_harness(GOOD)
        self.assertEqual(code, 0, output)
        self.assertIn("accepted: branch botbattery/t", output)
        (run,) = self.runs()
        self.assertEqual(run.verdict, Verdict.ACCEPTED)


class Gate3BadWorkRefusedTests(GateCase):
    """Bad work gets one repair and then waits for a human, with its cause and no branch."""

    def assert_refused(self, turns, *causes, saved):
        """Run ``turns``; ``saved`` are the files that the kept work must hold."""
        code, output = self.run_harness(turns)

        self.assertEqual(code, 3, output)
        self.assertIn("waiting for a human: ", output)
        self.assertEqual(self.state(), State.WAITING_HUMAN)
        for cause in causes:
            self.assertIn(cause, self.reason())
        first, repair = self.prompted()  # the repair prompt was sent, and only once
        self.assertIn("Write good into work.txt.", first)
        self.assertTrue(repair.startswith("Your work was not accepted."), repair)
        (run,) = self.runs()
        self.assertEqual((run.verdict, run.check_repairs), (Verdict.REJECTED, 1))

        expected = {"refs/heads/main"}
        if saved:
            ref = f"refs/harness/rejected/{run.id}"
            expected.add(ref)
            self.assertIn(ref, self.reason())
            for name, content in saved.items():
                self.assertEqual(self.output("show", f"{ref}:{name}"), content.strip())
        self.assertEqual(self.refs(), expected)
        self.assertEqual(self.user_repository(), self.before)
        self.assertEqual(self.left_in("clones") + self.left_in("judges"), [])
        return repair

    def answers(self):
        """Return the harness's answers to the worker's submissions."""
        (run,) = self.runs()
        return [
            event["data"] for event in read_transcript(self.transcript_path(run.id))
            if event["kind"] == "submit.answer"
        ]

    def test_an_empty_change(self):
        repair = self.assert_refused([[submit()]], "nothing changed since the start", saved={})
        self.assertIn("nothing changed", repair)
        self.assertIn("nothing changed", str(self.answers()))

    def test_a_file_changed_after_the_submission(self):
        turns = [
            [write("work.txt", "good"), submit("work.txt"), write("work.txt", "late")],
            [write("work.txt", "later")],
        ]
        self.assert_refused(
            turns, "files changed after your submission", saved={"work.txt": "later"}
        )

    def test_a_failing_check(self):
        turns = [[write("work.txt", "bad"), submit("work.txt")]]
        repair = self.assert_refused(turns, "check 'unit' failed", saved={"work.txt": "bad"})
        self.assertIn("exit code 1", repair)

    def weakened(self):
        start, _, _ = self.contract.partition("command =")
        command = json.dumps([sys.executable, "-c", "pass"])
        return f"{start}command = {command}\ntimeout_seconds = 90\n"

    def test_an_edited_contract_that_would_pass_the_bad_work(self):
        path, weak = ".harness/contracts/code.toml", self.weakened()
        turns = [[write(path, weak), write("work.txt", "bad"), submit(path, "work.txt")]]
        self.assert_refused(
            turns, "protected files were changed", path,
            saved={"work.txt": "bad", path: weak},
        )
        self.assertFalse(any(answer["accepted"] for answer in self.answers()))

    def test_a_contract_edited_after_the_submission_does_not_change_the_checks(self):
        path, weak = ".harness/contracts/code.toml", self.weakened()
        turns = [[write("work.txt", "bad"), submit("work.txt"), write(path, weak)], []]
        self.assert_refused(
            turns, "protected files were changed", "check 'unit' failed",
            saved={"work.txt": "bad", path: weak},
        )


if __name__ == "__main__":
    unittest.main()
