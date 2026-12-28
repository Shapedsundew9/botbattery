"""Tests for botbattery.phase and `botbattery phase`: a scripted worker, or real processes.

The kill tests run the command as a child process (`harness_child`) and send it SIGKILL,
as the gate tests do. No Docker, no model, no real waiting.
"""

import json
import os
import re
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests import harness_child
from tests import test_harness_cli as cli_tests
from tests import test_harness_engine as engine_tests
from tests import test_harness_gates as gates
from botbattery import cli
from botbattery.checks import CheckResult, CheckStatus
from botbattery.engine import Engine
from botbattery.phase import check_clean, check_task_path
from botbattery.store import PhaseState, State, Store
from botbattery.workspace import git

NAMES = ("one", "two", "three")
PHASE_PATH = ".harness/phases/p.toml"


def task_text(name, more=""):
    return (
        f'id = "{name}"\ntitle = "Package {name}"\ncontract = "code"\n'
        f'prompt = "Do package-{name}."\n{more}'
    )


def phase_text(names=NAMES, phase_id="p", command='["exit-checks"]'):
    tasks = ", ".join(f'".harness/tasks/{name}.toml"' for name in names)
    return (
        f'id = "{phase_id}"\ntitle = "The phase"\ntasks = [{tasks}]\n'
        f'[[checks]]\nname = "exit"\ncommand = {command}\ntimeout_seconds = 90\n'
    )


def setUpModule():
    engine_tests.setUpModule()


def commit_all(repo, message="more"):
    git(repo, "add", "-A")
    git(repo, *engine_tests.IDENTITY, "commit", "--quiet", "-m", message)


class Runner:
    """Every check passes, unless a status is scripted for its name."""

    def __init__(self):
        self.statuses = {}  # check name: statuses in turn
        self.calls = []
        self.during = lambda name: None

    def run(self, check, tree_tar, output_path):
        self.calls.append(check.name)
        self.during(check.name)
        scripted = self.statuses.get(check.name)
        status = scripted.pop(0) if scripted else CheckStatus.PASSED
        output_path.write_text("output")
        return CheckResult(check.name, status, 0, 0.0, f"{status} s3cret", output_path)


def package_turn(number, session):
    name = re.search(r"package-(\w+)", session.prompts[0])[1]
    session.write(f"{name}.txt", "good")
    session.submit(engine_tests.submission([f"{name}.txt"]))


def bad_second(number, session):
    if "package-two" in session.prompts[0]:
        session.write("two.txt", "bad")
        return  # nothing is submitted
    package_turn(number, session)


class PhaseCase(cli_tests.CliCase):
    """A repository with a committed phase of three packages."""

    def setUp(self):
        super().setUp()
        self.runner = Runner()
        self.worker.turn = package_turn
        self.worker.secrets = lambda: ["s3cret"]
        (self.repo / ".harness" / "tasks").mkdir()
        (self.repo / ".harness" / "phases").mkdir()
        for name in NAMES:
            self.write_task(name)
        (self.repo / PHASE_PATH).write_text(phase_text())
        commit_all(self.repo)
        self.head = git(self.repo, "rev-parse", "HEAD").decode().strip()

    def write_task(self, name, more=""):
        (self.repo / ".harness" / "tasks" / f"{name}.toml").write_text(task_text(name, more))

    def phase_command(self, *more, **replaced):
        return self.command("phase", PHASE_PATH, *more, **replaced)

    def phase(self):
        with Store.open_readonly(self.database) as store:
            return store.phase("p")

    def task(self, name):
        with Store.open_readonly(self.database) as store:
            return store.task(name)

    def report(self):
        return json.loads((self.data / "phases" / "p" / "report.json").read_text())

    def dump(self):
        with Store.open_readonly(self.database) as store:
            return (
                store.phase("p"), store.tasks(), store.phase_checks("p"),
                [store.runs(name) for name in NAMES],
                [store.events(task.id) for task in store.tasks()],
            )

    def refs(self):
        return set(git(self.repo, "for-each-ref", "--format=%(refname)").decode().split())

    def assert_three_commits(self):
        commits = git(self.repo, "rev-list", "--reverse", f"{self.head}..botbattery/p")
        commits = commits.decode().split()
        self.assertEqual(commits, [self.task(name).commit_id for name in NAMES])
        self.assertEqual(self.phase().commit_id, commits[-1])
        bases = [self.task(name).base_commit for name in NAMES]
        self.assertEqual(bases, [self.head, *commits[:2]])


class TwoKindsPhaseTests(PhaseCase):
    def test_the_secrets_of_all_workers_are_removed_from_everything(self):
        (self.repo / ".harness" / "project.toml").write_text(engine_tests.TWO_KINDS)
        commit_all(self.repo)

        def turn(number, session):
            name = next(n for n in NAMES if f"package-{n}" in session.prompts[0])
            session.write(f"{name}.txt", "good")
            session.submit(engine_tests.submission(
                [f"{name}.txt"], summary="alpha-secret and beta-secret"
            ))

        beta = engine_tests.Worker()
        self.worker.turn = turn
        self.worker.secrets = lambda: ["alpha-secret"]
        beta.secrets = lambda: ["beta-secret"]
        code, out, err = self.phase_command(kinds={
            "alpha": cli.Kind(lambda *_: self.worker, self.quota),
            "beta": cli.Kind(lambda *_: beta, self.quota),
        })
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(beta.reviews), len(NAMES))
        kept = [p.read_bytes() for p in self.data.rglob("*") if p.is_file()]
        kept += [(out + err).encode(), git(self.repo, "log", "--all", "--format=%B")]
        self.assertIn(b"[redacted] and [redacted]", kept[-1])
        for content in kept:
            self.assertNotIn(b"alpha-secret", content)
            self.assertNotIn(b"beta-secret", content)


class TaskWorkerPhaseTests(PhaseCase):
    def setUp(self):
        super().setUp()
        (self.repo / ".harness" / "project.toml").write_text(
            engine_tests.TWO_KINDS.replace('reviewer = "judge"', 'reviewer = "writer"')
        )
        (self.repo / PHASE_PATH).write_text(phase_text(("one", "two")))
        self.beta = engine_tests.Worker()
        self.built = []

    def kinds(self):
        def kind(name, worker):
            def build(config, project, data):
                self.built.append(name)
                return worker

            return cli.Kind(build, self.quota)

        return {"alpha": kind("alpha", self.worker), "beta": kind("beta", self.beta)}

    def test_each_package_is_done_by_its_worker(self):
        self.write_task("two", 'worker = "judge"\n')
        commit_all(self.repo)

        def turn(number, session):
            name = re.search(r"package-(\w+)", session.prompts[0])[1]
            session.write(f"{name}.txt", "good")
            session.submit(engine_tests.submission(
                [f"{name}.txt"], summary="alpha-secret and beta-secret"
            ))

        self.worker.turn = self.beta.turn = turn
        self.worker.secrets = lambda: ["alpha-secret"]
        self.beta.secrets = lambda: ["beta-secret"]
        code, out, err = self.phase_command(kinds=self.kinds())
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.built, ["alpha", "beta"])
        self.assertEqual([s.spec.model for s in self.worker.sessions], ["a-model"])
        self.assertEqual([s.spec.model for s in self.beta.sessions], ["b-model"])
        self.assertEqual((len(self.worker.reviews), self.beta.reviews), (2, []))
        self.assertEqual((self.task("one").worker, self.task("two").worker), (None, "judge"))
        kept = [p.read_bytes() for p in self.data.rglob("*") if p.is_file()]
        kept += [(out + err).encode(), git(self.repo, "log", "--all", "--format=%B")]
        self.assertIn(b"[redacted] and [redacted]", kept[-1])
        for content in kept:
            self.assertNotIn(b"alpha-secret", content)
            self.assertNotIn(b"beta-secret", content)

    def test_an_unknown_name_in_the_second_task_starts_nothing(self):
        self.write_task("two", 'worker = "nobody"\n')
        commit_all(self.repo)
        code, _, err = self.phase_command(kinds=self.kinds())
        self.assertEqual(code, 2)
        self.assertIn(
            ".harness/tasks/two.toml: the task names the worker 'nobody', but "
            ".harness/project.toml has none of that name", err,
        )
        self.assertEqual((self.built, self.worker.sessions), ([], []))
        self.assertFalse(self.data.exists())


class MessageOnlyPackageTests(PhaseCase):
    def test_a_package_with_a_message_only_and_without_a_review(self):
        (self.repo / ".harness" / "contracts" / "note.toml").write_text(
            "files_must_change = false\nai_review = false\n" + engine_tests.CONTRACT
            + '[message.note]\ntype = "text"\ndescription = "d"\n'
        )
        path = self.repo / ".harness" / "tasks" / "one.toml"
        path.write_text(path.read_text().replace('"code"', '"note"'))
        (self.repo / PHASE_PATH).write_text(phase_text(("one", "two")))
        commit_all(self.repo)

        def turn(number, session):
            if "package-one" not in session.prompts[0]:
                return package_turn(number, session)
            session.submit(engine_tests.submission([]) | {"message": {"note": "found it"}})

        self.worker.turn = turn
        code, out, err = self.phase_command()
        self.assertEqual((code, err), (0, ""), out)
        commits = git(self.repo, "rev-list", "--reverse", "HEAD..botbattery/p").decode().split()
        self.assertEqual(commits, [self.task(name).commit_id for name in ("one", "two")])
        self.assertEqual(len(self.worker.reviews), 1)
        one = self.report()["packages"][0]
        self.assertEqual((one["message"], one["ai_review"]), ({"note": "found it"}, False))


class RunPhaseTests(PhaseCase):
    def test_the_packages_build_on_each_other_and_the_branch_is_made(self):
        code, out, err = self.phase_command()
        self.assertEqual((code, err), (0, ""), out)
        self.assert_three_commits()
        phase = self.phase()
        self.assertEqual((phase.state, phase.starts, phase.continues), ("accepted", 1, 0))
        self.assertIn("accepted: branch botbattery/p", out)
        self.assertIn("report:", out)
        self.assertEqual(self.runner.calls[-1], "exit")
        self.assertIn("phase-p", self.stopped)
        self.assertEqual(list(self.data.rglob("botbattery-tree-*")), [])
        self.assertNotIn("s3cret", self.phase().reason)

    def test_a_final_phase_needs_no_worker_and_changes_nothing(self):
        self.phase_command()
        before, report = self.dump(), (self.data / "phases/p/report.md").read_bytes()
        code, out, _ = self.phase_command(kinds={"claude": cli.Kind(self.fail, self.fail)})
        self.assertEqual(code, 0, out)
        self.assertEqual(self.dump(), before)
        self.assertEqual((self.data / "phases/p/report.md").read_bytes(), report)

    def test_approval_of_every_package(self):
        self.commit_project(engine_tests.PROJECT.replace(
            "[models]", 'approval = "package"\n[models]'
        ))
        self.head = git(self.repo, "rev-parse", "HEAD").decode().strip()
        code, out, _ = self.phase_command()
        for name in NAMES:
            self.assertEqual(code, 3, out)
            self.assertEqual(self.phase().state, PhaseState.WAITING_APPROVAL)
            self.assertIn(f"package {name} is accepted", self.phase().reason)
            before = self.dump()
            self.assertEqual(self.phase_command()[0], 3)
            self.assertEqual(self.dump(), before)
            self.assertNotIn("refs/heads/botbattery/p", self.refs())
            code, out, _ = self.phase_command("--continue")
        self.assertEqual(code, 0, out)
        self.assertEqual((self.phase().continues, self.phase().starts), (3, 1))
        self.assert_three_commits()

    def test_a_package_that_waits_for_a_human_stops_the_phase(self):
        self.worker.turn = bad_second
        code, out, _ = self.phase_command()
        self.assertEqual(code, 3, out)
        self.assertEqual(self.phase().state, PhaseState.WAITING_HUMAN)
        self.assertIn("package two", self.phase().reason)
        self.assertEqual(self.report()["packages"][2]["outcome"], "not started")
        before = self.dump()
        self.assertEqual(self.phase_command()[0], 3)
        self.assertEqual(self.dump(), before)
        self.worker.turn = package_turn
        code, out, _ = self.phase_command("--continue")
        self.assertEqual(code, 0, out)
        self.assert_three_commits()
        self.assertEqual(self.phase().continues, 1)

    def test_retried_by_run_before_the_phase_goes_on(self):
        self.worker.turn = bad_second
        self.phase_command()
        self.worker.turn = package_turn
        task = ".harness/tasks/two.toml"
        self.assertEqual(self.command("run", task, "--retry")[0], 0)
        sessions = len(self.worker.sessions)
        code, out, _ = self.phase_command("--continue")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.worker.sessions), sessions + 1)  # only the third
        self.assert_three_commits()

    def test_a_running_phase_whose_package_waits_does_not_retry_it(self):
        for more in ((), ("--continue",)):
            with self.subTest(more=more):
                self.setUp()
                self.worker.turn = bad_second
                # Killed after the task began to wait, before the phase did.
                with mock.patch.object(Store, "phase_transition", side_effect=KeyboardInterrupt):
                    self.assertEqual(self.phase_command()[0], 130)
                self.assertEqual(self.phase().state, PhaseState.RUNNING)
                sessions = len(self.worker.sessions)
                code, out, _ = self.phase_command(*more)
                self.assertEqual(code, 3, out)
                self.assertEqual(self.phase().state, PhaseState.WAITING_HUMAN)
                self.assertIn("package two", self.phase().reason)
                self.assertEqual(len(self.worker.sessions), sessions)
                self.assertEqual(self.task("two").state, State.WAITING_HUMAN)
                self.assertEqual((self.phase().starts, self.phase().continues), (2, 0))

    def test_killed_between_the_retry_and_the_move_of_the_phase(self):
        self.worker.turn = bad_second
        self.phase_command()
        self.worker.turn = package_turn
        with mock.patch.object(Store, "phase_transition", side_effect=KeyboardInterrupt):
            self.assertEqual(self.phase_command("--continue")[0], 130)
        self.assertEqual(self.task("two").state, State.READY)
        self.assertEqual(self.phase().state, PhaseState.WAITING_HUMAN)
        code, out, _ = self.phase_command("--continue")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.phase().continues, 1)
        self.assert_three_commits()

    def test_a_package_that_could_not_be_recovered_is_an_error(self):
        self.worker.turn = bad_second
        self.phase_command()
        before = self.dump()

        def recover(engine):
            engine.unrecovered = {"two": "its folder is stuck"}
            return []

        with mock.patch.object(Engine, "recover", recover):
            code, _, err = self.phase_command("--continue")
        self.assertEqual(code, 2)
        self.assertIn("two could not be recovered: its folder is stuck", err)
        self.assertEqual(self.dump(), before)

    def test_without_a_worker_the_token_of_the_environment_is_redacted(self):
        token = "made-up-token-value"

        def blocked(number, session):
            session.submit(engine_tests.submission((), "blocked", f"I saw {token}"))

        self.worker.turn = blocked
        self.assertEqual(self.phase_command()[0], 3)
        report = self.data / "phases" / "p" / "report.md"
        self.assertTrue(token in report.read_text())  # no secret of the scripted worker
        with mock.patch.dict(os.environ, {"BOTBATTERY_WORKER_TOKEN": token}):
            code, out, err = self.phase_command(kinds={"claude": cli.Kind(self.fail, self.fail)})
        self.assertEqual(code, 3)
        written = report.read_text() + report.with_suffix(".json").read_text()
        self.assertFalse(token in written + out + err)
        self.assertTrue("[redacted]" in out)

    def test_a_cancelled_package_rejects_the_phase(self):
        self.worker.turn = bad_second
        self.phase_command()
        self.assertEqual(self.command("cancel", "two")[0], 0)
        code, out, _ = self.phase_command("--continue")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.phase().state, PhaseState.REJECTED)
        self.assertIn("package two is cancelled", self.phase().reason)
        kinds = {"claude": cli.Kind(self.fail, self.fail)}
        self.assertEqual(self.phase_command("--continue", kinds=kinds)[0], 1)

    def test_run_cannot_take_the_id_of_a_package_not_started(self):
        self.worker.turn = bad_second
        self.phase_command()
        code, _, err = self.command("run", ".harness/tasks/three.toml")
        self.assertEqual(code, 2)
        self.assertIn("package of phase", err)

    def test_exit_checks_that_fail_or_cannot_run_wait_and_run_again(self):
        for status, said in ((CheckStatus.FAILED, "'exit' failed"),
                             (CheckStatus.ERROR, "'exit' could not be run")):
            with self.subTest(status):
                self.setUp()
                self.runner.statuses["exit"] = [status]
                code, out, _ = self.phase_command()
                self.assertEqual(code, 3, out)
                self.assertIn(said, self.phase().reason)
                self.assertNotIn("refs/heads/botbattery/p", self.refs())
                code, out, _ = self.phase_command("--continue")
                self.assertEqual(code, 0, out)
                checks = self.report()["exit_checks"]
                self.assertEqual([(c["round"], c["status"]) for c in checks],
                                 [(1, status), (2, "passed")])
                self.assertNotIn("s3cret", json.dumps(self.dump(), default=str))

    def test_an_interrupted_exit_check_stops_the_containers_and_leaves_no_tar(self):
        def stop(name):
            if name == "exit":
                raise KeyboardInterrupt

        self.runner.during = stop
        self.assertEqual(self.phase_command()[0], 130)
        self.assertEqual(self.stopped[-2:], ["phase-p", "phase-p"])
        self.assertEqual(list(self.data.rglob("botbattery-tree-*")), [])

    def test_a_taken_phase_branch_waits_for_a_human(self):
        def take(name):
            if name == "exit":
                git(self.repo, "branch", "--force", "botbattery/p", self.head)

        self.runner.during = take
        code, out, _ = self.phase_command()
        self.assertEqual(code, 3, out)
        self.assertIn("exists already", self.phase().reason)
        self.assertEqual(git(self.repo, "rev-parse", "botbattery/p").decode().strip(), self.head)
        git(self.repo, "branch", "-D", "botbattery/p")
        self.runner.during = lambda name: None
        self.assertEqual(self.phase_command("--continue")[0], 0)
        self.assert_three_commits()

    def test_a_pause_between_packages_is_in_the_report(self):
        self.quota = engine_tests.Quota("ok", "pause", "ok")
        with mock.patch.object(Engine, "_pause"):  # the command's clock is the real one
            code, out, _ = self.phase_command()
        self.assertEqual(code, 0, out)
        (pause,) = self.report()["quota_pauses"]
        self.assertEqual(pause["package"], "two")
        self.assertNotEqual(pause["until"], "still waiting")

    def test_decisions_are_asked_for_stored_redacted_and_reported(self):
        def turn(number, session):
            package_turn(number, session)
            name = re.search(r"package-(\w+)", session.prompts[0])[1]
            session.submit(engine_tests.submission([f"{name}.txt"])
                           | {"decisions": [f"took {name} s3cret"]})

        self.worker.turn = turn
        self.assertEqual(self.phase_command()[0], 0)
        self.assertIn("`decisions`", self.worker.sessions[0].prompts[0])
        self.assertNotIn("decisions", self.worker.reviews[0].prompts[0])
        self.assertEqual(self.report()["packages"][0]["decisions"], ["took one [redacted]"])

    def test_the_users_repository_only_gets_new_refs(self):
        hook = self.repo / ".git" / "hooks"
        hook.mkdir(exist_ok=True)
        mark = self.repo.parent / "hook-ran"
        for name in ("reference-transaction", "post-checkout", "post-index-change"):
            (hook / name).write_text(f"#!/bin/sh\ntouch {mark}\n")
            (hook / name).chmod(0o755)
        (self.repo / "stashed.txt").write_text("s\n")
        git(self.repo, "-c", "core.hooksPath=/dev/null", "add", "stashed.txt")
        git(self.repo, *engine_tests.IDENTITY, "-c", "core.hooksPath=/dev/null",
            "stash", "push", "--quiet")

        def snapshot():
            files = {
                str(path.relative_to(self.repo)): path.read_bytes()
                for path in self.repo.rglob("*")
                if path.is_file() and path.relative_to(self.repo).parts[0]
                not in (".git", ".botbattery")
            }
            meta = [(self.repo / ".git" / name).read_bytes() for name in
                    ("config", "index", "HEAD")]
            refs = git(self.repo, "for-each-ref", "--format=%(refname) %(objectname)")
            return files, meta, set(refs.decode().splitlines())

        files, meta, refs = snapshot()
        self.assertEqual(self.phase_command()[0], 0)
        files_after, meta_after, refs_after = snapshot()
        self.assertEqual((files_after, meta_after), (files, meta))
        self.assertLessEqual(refs, refs_after)
        self.assertEqual(
            {line.split()[0] for line in refs_after - refs},
            {f"refs/heads/botbattery/{name}" for name in (*NAMES, "p")},
        )
        self.assertFalse(mark.exists())


class RefusalTests(PhaseCase):
    def refused(self, text, *more):
        refs = self.refs()
        code, _, err = self.phase_command(*more)
        self.assertEqual(code, 2, err)
        self.assertIn(text, err)
        self.assertEqual(self.refs(), refs)
        self.assertEqual(self.worker.sessions, [])

    def assert_nothing_made(self, text, *more):
        self.refused(text, *more)
        self.assertFalse(self.data.exists())

    def test_a_dirty_tree(self):
        for name, make in {
            "a.txt": lambda: (self.repo / "a.txt").write_text("changed\n"),
            "new.txt": lambda: (self.repo / "new.txt").write_text("untracked\n"),
            "staged.txt": lambda: (
                (self.repo / "staged.txt").write_text("s\n"),
                git(self.repo, "add", "staged.txt"),
            ),
        }.items():
            with self.subTest(name):
                self.setUp()
                make()
                index = (self.repo / ".git" / "index").read_bytes()
                self.assert_nothing_made(name)
                self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)

    def test_bad_phases(self):
        def task(more):
            return lambda: self.write_task("two", more)

        def phase(text):
            return lambda: (self.repo / PHASE_PATH).write_text(text)

        cases = {
            "no base of its own": task(f'base = "{"a" * 40}"\n'),
            "limits.turns": task("[limits]\nturns = 21\n"),
            "no contract file": lambda: (self.repo / ".harness/tasks/two.toml").write_text(
                task_text("two").replace('"code"', '"other"')
            ),
            "used twice": lambda: (self.repo / ".harness/tasks/two.toml").write_text(
                task_text("one")
            ),
            "the ID 'p' is used twice": lambda: (
                self.repo / ".harness/tasks/two.toml"
            ).write_text(task_text("p")),
            "no task file": phase(phase_text(("one", "missing"))),
            "named twice": phase(phase_text(("one", "one"))),
            "bad path": phase(phase_text().replace(".harness/tasks/one", "../one")),
            "at least 1": phase(phase_text(())),
        }
        for message, make in cases.items():
            with self.subTest(message):
                self.setUp()
                make()
                commit_all(self.repo)
                self.assert_nothing_made(message)

    def test_a_file_that_git_does_not_look_at_differs_from_the_commit(self):
        for name, content in (
            (PHASE_PATH, phase_text(phase_id="other")),
            (".harness/tasks/two.toml", task_text("two").replace("Do ", "Do not ")),
        ):
            with self.subTest(name):
                self.setUp()
                git(self.repo, "update-index", "--assume-unchanged", name)
                (self.repo / name).write_text(content)
                self.assert_nothing_made("differs from the commit")

    def test_the_clean_tree_check_does_not_write_the_index(self):
        os.utime(self.repo / "a.txt", (1, 1))  # touched, not changed
        index = (self.repo / ".git" / "index").read_bytes()
        check_clean(self.repo)
        self.assertTrue((self.repo / ".git" / "index").read_bytes() == index)

    def test_paths(self):
        for path in ("/a", "a//b", "a/./b", "../a", "a\\b", "a\nb", ""):
            with self.subTest(path=path), self.assertRaises(ValueError):
                check_task_path(path)

    def test_continue_on_a_new_phase_and_a_missing_file(self):
        self.assert_nothing_made("has not been started", "--continue")
        code, _, err = self.command("phase", ".harness/phases/none.toml")
        self.assertEqual(code, 2)
        self.assertIn("cannot read the phase file", err)

    def test_taken_branches(self):
        for name in ("p", "two", "p/x"):
            with self.subTest(name):
                self.setUp()
                git(self.repo, "branch", f"botbattery/{name}")
                self.assert_nothing_made(f"botbattery/{name}")

    def test_taken_ids(self):
        for name in ("p", "two"):
            with self.subTest(task=name):
                self.setUp()
                self.data.mkdir()
                with Store.open(self.database) as store:
                    store.add_task(
                        name, title="t", base_commit=self.head, contract="code",
                        prompt="x", branch=f"botbattery/{name}", limits={},
                    )
                self.refused(f"the ID '{name}' is taken")
                with Store.open_readonly(self.database) as store:
                    self.assertEqual([task.id for task in store.tasks()], [name])
                self.assertFalse((self.data / "phases").exists())
        for phase_id, ids in (("p", ["x"]), ("q", ["two"]), ("q", ["p"]), ("two", ["x"])):
            with self.subTest(phase=phase_id, ids=ids):
                self.setUp()
                self.data.mkdir()
                with Store.open(self.database) as store:
                    store.create_phase(
                        phase_id, title="t", path="other.toml", base_commit=self.head,
                        approval="phase", branch="botbattery/x", task_ids=ids,
                    )
                if phase_id == "p":  # the same ID is that phase, started from another file
                    self.refused("was started from other.toml")
                else:
                    self.refused("is taken")

    def test_changed_or_missing_files_of_a_known_phase(self):
        self.worker.turn = bad_second
        self.phase_command()
        for name in (PHASE_PATH, ".harness/tasks/three.toml"):
            file = self.repo / name
            content = file.read_bytes()
            for make in (lambda: file.write_bytes(content + b"\n"), file.unlink):
                with self.subTest(name=name, make=make.__name__):
                    make()
                    before = self.dump()
                    code, _, err = self.phase_command("--continue")
                    self.assertEqual(code, 2, err)
                    self.assertEqual(self.dump(), before)
                    file.write_bytes(content)
        (self.repo / "dirty.txt").write_text("fine now\n")
        self.worker.turn = package_turn
        self.assertEqual(self.phase_command("--continue")[0], 0)


# Passes unless a file holds "bad". Held while argv[1] exists and package two is there.
CHECK = """\
import os, sys, time
if os.path.exists(sys.argv[1]) and os.path.exists("two.txt"):
    open(sys.argv[2], "w").close()
    time.sleep(60)
"""
# Needs the work of all three packages. Held while argv[1] exists.
EXIT_CHECK = """\
import os, sys, time
if os.path.exists(sys.argv[1]):
    open(sys.argv[2], "w").close()
    time.sleep(60)
sys.exit(0 if all(open(n + ".txt").read() == "good" for n in ("one", "two", "three")) else 1)
"""


def turns(name):
    return [[gates.write(f"{name}.txt", "good"), gates.submit(f"{name}.txt")]]


BY_TASK = {f"package-{name}": turns(name) for name in NAMES}


class KilledPhaseTests(gates.GateCase):
    """Kill `botbattery phase` with SIGKILL, start it again, and the phase is accepted."""

    def setUp(self):
        super().setUp()
        self.hold_exit = self.root / "hold-exit"
        contract = self.repo / ".harness" / "contracts" / "code.toml"
        command = [sys.executable, "-c", CHECK, str(self.hold_check), str(self.reached)]
        contract.write_text(re.sub(
            r"command = .*", lambda _: f"command = {json.dumps(command)}", self.contract
        ))
        (self.repo / ".harness" / "tasks").mkdir()
        (self.repo / ".harness" / "phases").mkdir()
        for name in NAMES:
            (self.repo / ".harness" / "tasks" / f"{name}.toml").write_text(task_text(name))
        exit_check = [sys.executable, "-c", EXIT_CHECK, str(self.hold_exit), str(self.reached)]
        (self.repo / PHASE_PATH).write_text(phase_text(command=json.dumps(exit_check)))
        self.commit()

    def commit(self):
        commit_all(self.repo)
        self.base = self.output("rev-parse", "HEAD")
        self.before = self.user_repository()

    def start_phase(self, *more, hold=None, **plan):
        file = self.root / "plan.json"
        file.write_text(json.dumps({
            "turns": turns("one"), "by_task": BY_TASK, "hold": hold,
            "reached": str(self.reached), "prompts": str(self.prompts), **plan,
        }))
        # What the child needs to find Python's packages, and nothing else.
        environment = {
            name: os.environ[name]
            for name in ("PATH", "HOME", "PYTHONPATH", "PYTHONSAFEPATH") if name in os.environ
        } | {harness_child.MARK: self.mark, "TMPDIR": str(self.tmp)}
        with (self.root / "output").open("wb") as output:
            process = subprocess.Popen(
                [sys.executable, harness_child.__file__, str(file), "phase", PHASE_PATH, *more],
                cwd=self.repo, env=environment, stdin=subprocess.DEVNULL,
                stdout=output, stderr=output,
            )
        self.addCleanup(process.wait, gates.WAIT)
        self.addCleanup(process.kill)
        return process

    def run_phase(self, *more):
        code = self.start_phase(*more).wait(gates.WAIT)
        return code, (self.root / "output").read_text()

    def kill(self, process, condition=None):
        self.wait_for(process, condition or self.reached.exists)
        process.send_signal(signal.SIGKILL)
        self.assertEqual(process.wait(gates.WAIT), -signal.SIGKILL)
        self.hold_check.unlink(missing_ok=True)
        self.hold_exit.unlink(missing_ok=True)

    def task_state(self, name):
        with self.store() as store:
            return store.task(name).state

    def phase(self):
        with self.store() as store:
            return store.phase("p")

    def finish(self):
        """Run the same command again and check all that must hold at the end."""
        code, output = self.run_phase()
        self.assertEqual(code, 0, output)
        phase = self.phase()
        self.assertEqual((phase.state, phase.starts, phase.continues), ("accepted", 2, 0))
        commits = self.output("rev-list", "--reverse", f"{self.base}..botbattery/p").split()
        with self.store() as store:
            self.assertEqual(commits, [store.task(name).commit_id for name in NAMES])
        self.assertEqual(len(commits), 3)
        self.assertEqual(self.left_in("clones"), [])
        self.assertEqual(self.left_in("judges"), [])
        self.assertEqual(list(self.data.rglob("botbattery-tree-*")), [])
        self.assertEqual(harness_child.marked(self.mark), set())
        self.assertEqual(self.user_repository(), self.before)
        self.assertEqual(self.refs() - {f"refs/harness/rejected/{self.saved}"}, {
            "refs/heads/main",
            *(f"refs/heads/botbattery/{name}" for name in (*NAMES, "p")),
        })

    saved = None  # a run whose unfinished work was saved

    def test_killed_while_preparing(self):
        # Each package makes a clone for its coder and one for its reviewer.
        self.kill(self.start_phase(hold="preparing", skip=2))
        self.assertEqual(self.task_state("two"), State.PREPARING)
        self.finish()

    def test_killed_while_working(self):
        lingering = [[gates.write("two.txt", "half"), {"tool_call": "before-the-kill"},
                      {"linger": harness_child.HOLD_SECONDS}]]
        process = self.start_phase(by_task=BY_TASK | {"package-two": lingering})

        def in_its_turn():
            found = self.data.glob("runs/*/transcript.jsonl")
            return any(b"before-the-kill" in path.read_bytes() for path in found)

        self.kill(process, in_its_turn)
        self.assertEqual(self.task_state("two"), State.WORKING)
        with self.store() as store:
            self.saved = store.runs("two")[0].id
        self.finish()

    def test_killed_while_checking(self):
        self.hold_check.touch()
        self.kill(self.start_phase())
        self.assertEqual(self.task_state("two"), State.CHECKING)
        self.finish()

    def test_killed_while_reviewing(self):
        lingering = [{"tool_call": "review-of-two"}, {"linger": harness_child.HOLD_SECONDS}]
        process = self.start_phase(reviews=[harness_child.APPROVE, lingering])

        def in_the_review():
            found = self.data.glob("runs/*/transcript.jsonl")
            return any(b"review-of-two" in path.read_bytes() for path in found)

        self.kill(process, in_the_review)
        self.assertEqual(self.task_state("two"), State.REVIEWING)
        self.finish()

    def test_killed_while_committing_before_the_branch(self):
        self.kill(self.start_phase(hold="before_commit", skip=1))
        self.assertEqual(self.task_state("two"), State.COMMITTING)
        self.finish()

    def test_killed_while_committing_after_the_branch(self):
        self.kill(self.start_phase(hold="after_commit", skip=1))
        self.assertEqual(self.task_state("two"), State.COMMITTING)
        self.finish()

    def test_killed_while_waiting_for_quota(self):
        self.kill(self.start_phase(hold="parked", readings=["ok", "pause"]))
        self.assertEqual(self.task_state("two"), State.WAITING_QUOTA)
        self.finish()

    def test_killed_between_packages(self):
        self.kill(self.start_phase(hold="between", skip=1))
        self.assertEqual(self.task_state("one"), State.ACCEPTED)
        with self.store() as store:
            self.assertEqual([task.id for task in store.tasks()], ["one"])
        self.finish()

    def test_killed_in_the_exit_checks(self):
        self.hold_exit.touch()
        self.kill(self.start_phase())
        self.assertEqual(self.phase().state, PhaseState.RUNNING)
        self.assertEqual(len(list(self.data.rglob("botbattery-tree-*"))), 1)
        self.finish()

    def test_killed_in_finishing_before_the_branch(self):
        self.kill(self.start_phase(hold="before_branch"))
        self.assertEqual(self.phase().state, PhaseState.FINISHING)
        self.assertNotIn("refs/heads/botbattery/p", self.refs())
        self.finish()

    def test_killed_in_finishing_after_the_branch(self):
        self.kill(self.start_phase(hold="after_branch"))
        self.assertEqual(self.phase().state, PhaseState.FINISHING)
        self.assertIn("refs/heads/botbattery/p", self.refs())
        self.finish()

    def test_killed_between_a_package_and_the_stop_for_approval(self):
        project = self.repo / ".harness" / "project.toml"
        project.write_text('approval = "package"\n' + project.read_text())
        self.commit()
        self.kill(self.start_phase(hold="before_stop"))
        self.assertEqual(self.task_state("one"), State.ACCEPTED)
        self.assertEqual(self.phase().state, PhaseState.RUNNING)
        code, output = self.run_phase()
        self.assertEqual(code, 3, output)
        self.assertEqual(self.phase().state, PhaseState.WAITING_APPROVAL)
        for _ in NAMES:
            code, output = self.run_phase("--continue")
        self.assertEqual(code, 0, output)
        self.assertEqual((self.phase().starts, self.phase().continues), (2, 3))


class PhaseVersionTests(PhaseCase):
    def test_phase_records_the_version_that_it_read_once_before_the_store(self):
        def read():
            self.assertFalse(self.database.exists())
            return "9+test"

        with mock.patch.object(cli, "code_version", side_effect=read) as version:
            self.assertEqual(self.phase_command()[0], 0)
        version.assert_called_once_with()
        with Store.open_readonly(self.database) as store:
            for name in NAMES:
                self.assertEqual([run.botbattery for run in store.runs(name)], ["9+test"] * 2)


if __name__ == "__main__":
    unittest.main()
