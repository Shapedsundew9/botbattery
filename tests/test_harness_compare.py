"""Tests for botbattery.compare and the commands rerun and compare."""

import hashlib
import contextlib
import json
import sqlite3
import unittest
from unittest import mock

from tests import test_harness_cli as cli_tests
from tests import test_harness_engine as engine_tests
from botbattery import cli
from botbattery.store import LedgerRequest, Source, State, Store, Verdict
from botbattery.workspace import Workspace, WorkspaceError, git

BASE_KEYS = {
    "task", "rerun_of", "coder", "reviewer", "outcome", "reason", "coder_runs", "failed_runs",
    "reviews", "check_repairs", "review_repairs", "findings", "requests", "minutes", "tokens",
    "coder_tokens", "cost", "known_cost", "coder_cost",
}


def setUpModule():
    engine_tests.setUpModule()


def bad_turn(number, session):
    session.write("work.txt", "bad")
    session.submit()


class RerunCase(cli_tests.CliCase):
    def setUp(self):
        super().setUp()
        self.task_file.write_text(f"{cli_tests.TASK}\n[limits]\nturns = 7\n")
        self.assertEqual(self.run_command()[0], 0)
        self.worker.sessions.clear()
        self.worker.reviews.clear()

    def rerun(self, task="t", coder="other", **replaced):
        return self.command("rerun", task, "--coder", coder, **replaced)

    def everything(self):
        """Return all rows of all tables, and all refs."""
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            names = [row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )]
            rows = {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in names}
        return rows, git(self.repo, "for-each-ref")

    def stored(self, task_id):
        with Store.open_readonly(self.database) as store:
            return store.task(task_id), store.runs(task_id), store.events(task_id)

    def edit(self, *statements):
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            for statement in statements:
                db.execute(statement)

    def refused(self, text, task="t", **replaced):
        before = self.everything()
        code, _, err = self.rerun(task, **replaced)
        self.assertEqual(code, 2, err)
        self.assertIn(text, err)
        self.assertEqual(self.everything(), before)
        self.assertEqual(self.worker.sessions, [])


class RerunTests(RerunCase):
    def test_the_new_task_is_the_first_but_id_branch_and_model(self):
        before = self.stored("t")
        ref = git(self.repo, "rev-parse", "botbattery/t")
        code, out, err = self.rerun()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("rerun t-rerun-1: coder other, reviewer r", out)
        self.assertLess(out.index("rerun t-rerun-1:"), out.index("t-rerun-1: preparing"))
        first, new = before[0], self.stored("t-rerun-1")[0]
        for name in ("title", "base_commit", "contract", "prompt", "limits"):
            self.assertEqual(getattr(new, name), getattr(first, name), name)
        self.assertEqual(new.limits, {"turns": 7})
        self.assertEqual([s.spec.limits.turns for s in self.worker.sessions], [7])
        self.assertEqual(
            (new.branch, new.rerun_of, new.coder_model),
            ("botbattery/t-rerun-1", "t", "other"),
        )
        self.assertEqual([s.spec.model for s in self.worker.sessions], ["other"])
        self.assertEqual([s.spec.model for s in self.worker.reviews], ["r"])
        self.assertEqual(self.stored("t"), before)
        self.assertEqual(git(self.repo, "rev-parse", "botbattery/t"), ref)
        self.assertIn("t-rerun-1 accepted", self.command("status")[1])

    def test_a_second_rerun_gets_number_2(self):
        self.rerun()
        self.assertIn("rerun t-rerun-2:", self.rerun()[1])

    def test_a_taken_id_is_left_out(self):
        with Store.open(self.database) as store:
            first = store.task("t")
            store.add_task(
                "t-rerun-1", title="x", base_commit=first.base_commit, contract="code",
                prompt="x", branch="botbattery/x", limits={},
            )
        self.assertIn("rerun t-rerun-2:", self.rerun()[1])

    def test_the_id_of_a_package_of_a_phase_is_left_out(self):
        with Store.open(self.database) as store:
            store.create_phase(
                "p", title="P", path="p.toml", base_commit="c", approval="auto",
                branch="botbattery/p", task_ids=["t-rerun-1"],
            )
        self.assertIn("rerun t-rerun-2:", self.rerun()[1])

    def test_a_taken_branch_is_left_out(self):
        git(self.repo, "branch", "botbattery/t-rerun-1")
        self.assertIn("rerun t-rerun-2:", self.rerun()[1])

    def test_a_branch_named_botbattery_is_an_error(self):
        git(self.repo, "branch", "-D", "botbattery/t")
        git(self.repo, "branch", "botbattery")
        self.refused("refs/heads/botbattery exists")

    def test_a_name_that_is_too_long(self):
        name = "a" * 33  # with "-rerun-1" it has 41 characters
        self.edit(f"UPDATE tasks SET id = '{name}'", f"UPDATE events SET task_id = '{name}'",
                  f"UPDATE runs SET task_id = '{name}'")
        self.refused("longer than 40 characters", name)

    def test_an_unknown_task(self):
        self.refused("no task 'nope'", "nope")

    def test_a_rerun_of_a_rerun(self):
        self.rerun()
        self.worker.sessions.clear()
        self.refused("t-rerun-1 is a re-run: run t again instead", "t-rerun-1")

    def test_a_task_that_has_not_ended(self):
        self.edit("UPDATE tasks SET state = 'ready'")
        self.refused("t is ready: only a task that has ended can be run again")

    def test_a_base_commit_that_is_gone(self):
        gone = "1" * 40
        self.edit(f"UPDATE tasks SET base_commit = '{gone}'")
        self.refused(f"the base commit {gone} of t is not in this repository")

    def test_a_bad_model_name(self):
        self.refused("not a model name", coder="a b")

    def test_without_the_accepted_risk(self):
        with mock.patch("botbattery.adapters.claude.ClaudeContainerWorker") as built:
            self.refused("Q-5", kinds=cli.KINDS)
        built.assert_not_called()

    def test_show_and_approve_refuse_the_rerun(self):
        self.rerun()
        for command in ("show", "approve"):
            code, _, err = self.command(command, "t-rerun-1", is_terminal=lambda: True)
            self.assertEqual(code, 2)
            self.assertIn("no phase 't-rerun-1'", err)

    def test_a_rejected_first_task_can_be_run_again(self):
        self.edit("UPDATE tasks SET state = 'rejected'")
        self.assertEqual(self.rerun()[0], 0)

    def test_a_first_task_that_waits_for_a_human_can_be_run_again(self):
        self.edit("UPDATE tasks SET state = 'waiting_human'")
        self.assertEqual(self.rerun()[0], 0)
        self.assertEqual(self.stored("t")[0].state, State.WAITING_HUMAN)

    def test_an_open_rerun_that_cannot_be_recovered_is_an_error(self):
        with mock.patch.object(Workspace, "commit", side_effect=WorkspaceError("disk full")):
            self.assertEqual(self.rerun()[0], 2)
            code, _, err = self.rerun()
        self.assertEqual(code, 2)
        self.assertIn("the last run of t-rerun-1 could not be recovered: disk full", err)

    def test_a_rerun_that_is_refused_waits_and_a_new_one_is_offered(self):
        self.worker.turn = bad_turn
        code, out, _ = self.rerun()
        self.assertEqual(code, 3)
        self.assertIn("the same command starts a new re-run", out)
        self.assertNotIn("--retry", out)
        self.assertIn("rerun t-rerun-2:", self.rerun()[1])

    def test_a_rerun_that_is_rejected_exits_1(self):
        def turn(number, session):
            git(self.repo, "branch", "botbattery/t-rerun-1")  # taken before the commit
            engine_tests.good_turn(number, session)

        self.worker.turn = turn
        code, out, _ = self.rerun()
        self.assertEqual(code, 1)
        self.assertEqual(self.stored("t-rerun-1")[0].state, State.REJECTED)
        self.assertRegex(out, r"(?m)^rejected: .*botbattery/t-rerun-1")

    def test_a_rerun_that_is_cancelled_exits_1(self):
        with mock.patch.object(cli.Engine, "run_task", autospec=True) as run_task:
            run_task.side_effect = lambda engine, task_id: engine.store.transition(
                task_id, State.READY, State.CANCELLED, "by hand"
            )
            code, out, _ = self.rerun()
        self.assertEqual(code, 1)
        self.assertIn("cancelled: by hand", out)

    def test_after_a_stop_the_same_command_goes_on(self):
        def stop(number, session):
            raise KeyboardInterrupt

        self.worker.turn = stop
        self.assertEqual(self.rerun()[0], 130)
        self.worker.turn = engine_tests.good_turn
        code, out, _ = self.rerun()
        self.assertEqual(code, 0)
        self.assertIn("rerun t-rerun-1:", out)
        self.assertEqual([s.spec.model for s in self.worker.sessions], ["other", "other"])

    def test_an_open_rerun_with_another_model_is_not_gone_on_with(self):
        self.runner.statuses.append(engine_tests.CheckStatus.ERROR)
        self.assertEqual(self.rerun(coder="a")[0], 1)
        self.worker.sessions.clear()
        code, out, _ = self.rerun(coder="b")
        self.assertEqual(code, 0)
        self.assertIn("rerun t-rerun-2: coder b,", out)
        self.assertEqual([s.spec.model for s in self.worker.sessions], ["b"])
        self.assertEqual(self.stored("t-rerun-1")[0].state, State.READY)

    def test_an_open_rerun_of_another_task_is_not_gone_on_with(self):
        with Store.open(self.database) as store:
            store.add_task(
                "u", title="U", base_commit=store.task("t").base_commit, contract="code",
                prompt="Do it.", branch="botbattery/u", limits={},
            )
            store.transition("u", State.READY, State.CANCELLED, "by hand")
        self.runner.statuses.append(engine_tests.CheckStatus.ERROR)
        self.assertEqual(self.rerun()[0], 1)
        code, out, _ = self.rerun("u")
        self.assertEqual(code, 0)
        self.assertIn("rerun u-rerun-1:", out)
        self.assertEqual(self.stored("t-rerun-1")[0].state, State.READY)

    def test_an_interrupted_rerun_says_how_to_go_on(self):
        self.runner.statuses.append(engine_tests.CheckStatus.ERROR)
        code, out, _ = self.rerun()
        self.assertEqual(code, 1)
        self.assertIn("the same command goes on", out)
        self.assertIn("rerun t-rerun-1:", self.rerun()[1])


class UnknownWithoutDatabaseTests(cli_tests.CliCase):
    def test_nothing_is_created(self):
        for argv in (("rerun", "t", "--coder", "m"), ("compare", "t", "u")):
            code, _, err = self.command(*argv)
            self.assertEqual(code, 2)
            self.assertIn("no task 't'", err)
        self.assertFalse(self.data.exists())


class CompareCase(cli_tests.CliCase):
    def setUp(self):
        super().setUp()
        self.data.mkdir()
        self.store = Store.open(self.database)
        self.add("a")
        self.add("b")

    def add(self, task_id, **other):
        values = {
            "title": "T", "base_commit": self.base, "contract": "code",
            "prompt": "secret prompt text", "branch": f"botbattery/{task_id}", "limits": {},
        } | other
        self.store.add_task(task_id, **values)

    def move(self, task_id, *states, reason="r"):
        for state in states:
            self.store.transition(task_id, self.store.task(task_id).state, state, reason)

    def start(self, task_id, model="m"):
        return self.store.start_run(task_id, model=model)

    def use(self, run_id, cost=0.5, turn=1):
        self.store.add_usage(
            run_id, turn=turn, input_tokens=10, output_tokens=5, cache_read=0, cache_write=0,
            model="m", cost=cost,
        )

    def review(self, run_id, *answers):
        review_id = self.store.start_review(run_id, model="r")
        for severities in answers:
            self.store.add_review(
                review_id, tree="t", answer="changes",
                findings=[{"severity": severity} for severity in severities],
            )
        self.store.end_review(review_id, Verdict.ACCEPTED, "done")
        return review_id

    def output(self, *argv):
        code, out, err = self.command("compare", *argv)
        self.assertEqual((code, err), (0, ""))
        return out

    def document(self, *ids):
        return json.loads(self.output(*(ids or ("a", "b")), "--json"))


class CompareTests(CompareCase):
    def test_exact_keys(self):
        document = self.document()
        self.assertEqual(set(document), {"tasks", "differences", "not_recorded"})
        self.assertEqual(set(document["tasks"][0]), BASE_KEYS)
        self.assertEqual(set(document["tasks"][0]["findings"]), {"must_fix", "should_fix", "nit"})
        self.assertEqual(
            document["not_recorded"], ["which version of a model its vendor ran"]
        )

    def test_a_rejected_and_an_accepted_run(self):
        first = self.start("a", "z")
        self.use(first)
        self.move("a", State.WORKING, State.CHECKING, State.WAITING_HUMAN, State.READY)
        second = self.start("a", "m")
        self.use(second)
        self.move("a", State.WORKING, State.CHECKING, State.REVIEWING)
        self.use(self.review(second), cost=0.25)
        self.move("a", State.COMMITTING, State.ACCEPTED)
        task = self.document()["tasks"][0]
        self.assertEqual(
            (task["coder_runs"], task["failed_runs"], task["reviews"], task["coder"],
             task["reviewer"], task["outcome"], task["reason"]),
            (2, 1, 1, ["m", "z"], ["r"], "accepted", None),
        )
        self.assertEqual(
            (task["tokens"], task["coder_tokens"], task["cost"], task["known_cost"],
             task["coder_cost"]),
            (45, 30, 1.25, 1.25, 1.0),
        )

    def test_an_interrupted_run_counts_and_an_open_one_is_not_failed(self):
        self.start("a")
        self.move("a", State.WORKING, State.READY, reason="stopped")
        self.start("a")
        self.store.close()
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "UPDATE runs SET started_at = '2026-01-01T00:00:00+00:00', ended_at ="
                " CASE WHEN ended_at IS NOT NULL THEN '2026-01-01T00:03:00+00:00' END"
            )
        task = self.document()["tasks"][0]
        self.assertEqual(
            (task["coder_runs"], task["failed_runs"], task["minutes"]), (2, 1, 3.0)
        )

    def test_repairs_and_the_newest_findings_of_two_reviews(self):
        run = self.start("a")
        self.move("a", State.WORKING, State.CHECKING, State.WORKING, State.CHECKING,
                  State.REVIEWING)
        self.review(run, ["must_fix", "must_fix"], ["should_fix", "nit"])
        self.move("a", State.WORKING, State.CHECKING, State.REVIEWING)
        self.review(run, ["must_fix"])
        task = self.document()["tasks"][0]
        self.assertEqual((task["check_repairs"], task["review_repairs"]), (1, 1))
        self.assertEqual(task["findings"], {"must_fix": 1, "should_fix": 1, "nit": 1})
        self.assertEqual(task["reviews"], 2)

    def test_an_unknown_cost(self):
        run = self.start("a")
        self.use(run)
        self.use(run, cost=None, turn=2)
        task = self.document()["tasks"][0]
        self.assertEqual((task["cost"], task["coder_cost"], task["known_cost"]), (None, None, 0.5))

    def test_requests_without_the_ledger(self):
        self.start("a")
        self.assertIsNone(self.document()["tasks"][0]["requests"])
        self.assertIn("run botbattery import --runs first to see the requests",
                      self.output("a", "b"))

    def test_requests_with_the_ledger(self):
        first = self.start("a")
        self.move("a", State.WORKING, State.READY)
        second = self.start("a")
        request = LedgerRequest(1, "2026-01-01T00:00:00Z", "m", 1, 0, 0, 0, 1, None)
        self.store.import_session(
            [(Source(first, "run", "coder", None), [], []),
             (Source(second, "run", "coder", None), [request], [])],
            "0", "9", ["a"],
        )
        self.assertEqual(self.document()["tasks"][0]["requests"], 1)
        self.assertNotIn("import --runs", self.output("a", "b"))

    def test_the_same_inputs(self):
        self.assertEqual(self.document()["differences"], [])
        self.assertIn("Different inputs:\n  none", self.output("a", "b"))

    def test_another_base_commit_with_the_same_files(self):
        git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "--allow-empty", "-m", "on")
        head = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.add("c", base_commit=head)
        self.assertEqual(self.document("a", "c")["differences"], [
            {"input": "base commit", "values": {"a": self.base, "c": head}},
        ])

    def test_a_contract_file_that_differs_under_the_same_name(self):
        path = self.repo / ".harness" / "contracts" / "code.toml"
        path.write_text(path.read_text() + "# more\n")
        git(self.repo, "add", "-A")
        git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "-m", "on")
        self.add("c", base_commit=git(self.repo, "rev-parse", "HEAD").decode().strip())
        found = {d["input"]: d["values"] for d in self.document("a", "c")["differences"]}
        self.assertEqual(list(found), ["base commit", "contract file"])
        self.assertEqual(
            found["contract file"]["c"], hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        )

    def test_a_missing_base_commit_and_every_other_input(self):
        self.add("c", base_commit="1" * 40, contract="x", prompt="other", limits={"turns": 1})
        self.start("c", "n")
        found = {d["input"]: d["values"] for d in self.document("a", "c")["differences"]}
        self.assertEqual(
            list(found),
            ["base commit", "contract", "contract file", "project file", "prompt", "limits",
             "coder", "worker kind", "worker image", "botbattery"],
        )
        self.assertEqual(found["project file"]["c"], "(missing)")
        self.assertEqual(found["contract file"]["c"], "(missing)")
        self.assertEqual(found["limits"], {"a": "{}", "c": '{"turns": 1}'})

    def test_one_task_is_a_usage_error(self):
        code, _, err = self.command("compare", "a")
        self.assertEqual(code, 2)
        self.assertIn("at least two different tasks", err)

    def test_the_same_task_twice_is_a_usage_error(self):
        code, _, err = self.command("compare", "a", "a")
        self.assertEqual(code, 2)
        self.assertIn("at least two different tasks", err)

    def test_an_unknown_task(self):
        code, out, err = self.command("compare", "a", "nope")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("no task 'nope'", err)

    def test_a_reason_is_escaped_and_cut(self):
        self.move("a", State.CANCELLED, reason="x\x1b[2J\ny" + "z" * 300)
        out = self.output("a", "b")
        self.assertNotIn("\x1b", out)
        self.assertIn("x\\u001b[2J\\ny", out)
        self.assertNotIn("z" * 200, out)

    def test_the_prompt_is_not_shown(self):
        self.add("c", prompt="another secret prompt")
        for more in ((), ("--json",)):
            self.assertNotIn("secret prompt", self.output("a", "c", *more))

    def test_three_tasks_in_the_order_asked_for(self):
        self.add("c")
        self.assertEqual(
            [task["task"] for task in self.document("c", "a", "b")["tasks"]], ["c", "a", "b"]
        )
        header = self.output("c", "a", "b").splitlines()[0]
        self.assertEqual(header.split(), ["task", "c", "a", "b"])

    def test_the_database_is_unchanged(self):
        self.start("a")
        self.store.close()

        def dump():
            with contextlib.closing(sqlite3.connect(self.database)) as db:
                return list(db.iterdump())

        before = dump()
        self.output("a", "b")
        self.assertEqual(dump(), before)


ONE = "sha256:" + "1" * 64
TWO = "sha256:" + "2" * 64
ONE_AT_THE_END = "sha256:" + "1" * 63 + "f"


class RanOnCompareTests(CompareCase):
    def ran(self, task_id, image=ONE, kind="k", review=None):
        """Make a run, and a review of it if ``review`` names its image."""
        run_id = self.store.start_run(task_id, model="m", kind=kind, botbattery="1+a")
        if image:
            self.store.set_image(run_id, image)
        if review:
            self.move(task_id, State.WORKING, State.CHECKING, State.REVIEWING)
            review_id = self.store.start_review(run_id, model="r", kind=kind, botbattery="1+a")
            self.store.set_image(review_id, review)
            self.store.end_review(review_id, Verdict.ACCEPTED, "done")
        return run_id

    def differences(self):
        return {d["input"]: d["values"] for d in self.document()["differences"]}

    def test_the_same_images(self):
        self.ran("a")
        self.ran("b")
        self.assertEqual(self.differences(), {})

    def test_different_images(self):
        self.ran("a")
        self.ran("b", TWO)
        self.assertEqual(self.differences(), {
            "worker image": {"a": "sha256:" + "1" * 12, "b": "sha256:" + "2" * 12},
        })

    def test_only_the_image_of_a_reviewer(self):
        self.ran("a", review=ONE)
        self.ran("b", review=TWO)
        self.assertEqual(self.differences(), {"worker image": {
            "a": "sha256:" + "1" * 12,
            "b": "sha256:" + "1" * 12 + ", sha256:" + "2" * 12,
        }})

    def test_only_the_kind(self):
        self.ran("a")
        self.ran("b", kind="l")
        self.assertEqual(self.differences(), {"worker kind": {"a": "k", "b": "l"}})

    def test_images_that_differ_only_at_their_end(self):
        self.ran("a")
        self.ran("b", ONE_AT_THE_END)
        self.assertEqual(
            self.differences(), {"worker image": {"a": ONE, "b": ONE_AT_THE_END}}
        )

    def test_recorded_and_unrecorded_runs(self):
        self.ran("a")
        self.move("a", State.WORKING, State.CHECKING, State.WAITING_HUMAN, State.READY)
        self.store.start_run("a", model="m")
        self.ran("b")
        self.assertEqual(self.differences(), {
            "worker kind": {"a": "(not recorded), k", "b": "k"},
            "worker image": {"a": "(not recorded), sha256:" + "1" * 12,
                             "b": "sha256:" + "1" * 12},
            "botbattery": {"a": "(not recorded), 1+a", "b": "1+a"},
        })

    def test_a_task_without_runs(self):
        self.ran("a")
        values = self.differences()
        for name in ("worker kind", "worker image", "botbattery"):
            self.assertEqual(values[name]["b"], "(none)", name)
        self.assertEqual(list(values)[-4:], ["coder", "worker kind", "worker image", "botbattery"])


class ScriptCompareTests(CompareCase):
    def script(self, task_id):
        return self.store.start_run(task_id, script="s.py")

    def figures(self, task):
        return [task[key] for key in
                ("tokens", "coder_tokens", "cost", "known_cost", "coder_cost", "requests")]

    def imported(self, *run_ids):
        self.store.import_session(
            [(Source(run_id, "run", "coder", None), [], []) for run_id in run_ids],
            "0", "9", ["a"],
        )

    def row(self, text, name):
        return next(line for line in text.splitlines() if line.startswith(f"{name} ")).split()

    def test_a_script_against_an_agent(self):
        self.script("a")
        agent = self.start("b")
        self.use(agent)
        self.imported(agent)
        first, second = self.document()["tasks"]
        self.assertEqual((first["coder"], second["coder"]), (["script s.py"], ["m"]))
        self.assertEqual(self.figures(first), [None] * 6)
        self.assertEqual(self.figures(second), [15, 15, 0.5, 0.5, 0.5, 0])
        out = self.output("a", "b")
        self.assertEqual(self.row(out, "tokens"), ["tokens", "none", "15"])
        self.assertEqual(self.row(out, "requests"), ["requests", "none", "0"])
        self.assertEqual(self.row(out, "cost"), ["cost", "none", "$0.50"])
        self.assertNotIn("unknown", out)
        self.assertNotIn("import --runs", out)

    def test_an_old_run_without_a_recorded_model_counts(self):
        self.use(self.start("a", None))
        task = self.document()["tasks"][0]
        self.assertEqual(task["coder"], [])
        self.assertEqual(self.figures(task), [15, 15, 0.5, 0.5, 0.5, None])

    def scripted_with_review(self):
        run = self.script("a")
        self.move("a", State.WORKING, State.CHECKING, State.REVIEWING)
        review = self.review(run)
        self.use(review)
        return review

    def test_a_script_with_a_reviewer_that_was_imported(self):
        self.imported(self.scripted_with_review())
        task = self.document()["tasks"][0]
        self.assertEqual(self.figures(task), [15, None, 0.5, 0.5, None, 0])
        out = self.output("a", "b")
        self.assertEqual(self.row(out, "coder tokens")[2], "none")
        self.assertNotIn("import --runs", out)

    def test_a_script_with_a_reviewer_that_was_not_imported(self):
        self.scripted_with_review()
        self.assertIsNone(self.document()["tasks"][0]["requests"])
        out = self.output("a", "b")
        self.assertEqual(self.row(out, "requests")[1], "unknown")
        self.assertIn("import --runs", out)

    def test_two_scripts_without_a_reviewer_have_no_hint(self):
        self.script("a")
        self.script("b")
        self.assertNotIn("import --runs", self.output("a", "b"))

    def test_the_tasks_worker_as_a_difference(self):
        self.add("c", worker="measure")
        self.assertIn(
            {"input": "task's worker",
             "values": {"a": "(that of the role)", "c": "measure"}},
            self.document("a", "c")["differences"],
        )

    def test_the_same_worker_is_no_difference(self):
        self.add("c", worker="measure")
        self.add("d", worker="measure")
        self.assertEqual(self.document("c", "d")["differences"], [])


if __name__ == "__main__":
    unittest.main()
