"""Tests for botbattery.quota and for what the engine does when the quota is short."""

import json
import os
import subprocess
import unittest
from functools import partial
from unittest import mock

from tests import test_harness_cli as cli_tests
from tests import test_harness_engine as engine_tests
from botbattery import cli
from botbattery.adapters import claude_quota
from botbattery.store import State, Store, StoreError, Usage, Verdict, request_cancel
from botbattery.worker import StopReason, TurnResult, WorkerError
from botbattery.worker import Usage as Counts
from botbattery.workspace import Workspace


def setUpModule():
    engine_tests.setUpModule()


def runner(session_used, week_used):
    """Return a fake `claude -p /usage` with these percentages used."""
    def run(command, timeout):
        text = (
            f"Current session: {session_used}% used\n"
            f"Current week (all models): {week_used}% used"
        )
        reply = json.dumps({"is_error": False, "result": text})
        return subprocess.CompletedProcess(command, 0, reply, "")

    return run


def limit_turn(number, session):
    """The plan limit in the first session; good work in every later one."""
    if len(session.worker.sessions) == 1:
        session.write("half.txt", "half done")
        return TurnResult(StopReason.PLAN_LIMIT)
    return engine_tests.good_turn(number, session)


class CommandTests(unittest.TestCase):
    def test_the_worker_token_is_not_passed_on(self):
        made_up = {"BOTBATTERY_WORKER_TOKEN": "made-up", "OTHER": "1"}
        with mock.patch.dict(os.environ, made_up), \
                mock.patch.object(claude_quota.subprocess, "run") as run:
            claude_quota.run_command(["claude"], 1)
        env = run.call_args.kwargs["env"]
        self.assertTrue("BOTBATTERY_WORKER_TOKEN" not in env)
        self.assertTrue("OTHER" in env)


class ParkTests(engine_tests.Case):
    def read_with(self, session_used, week_used):
        self.quota = partial(claude_quota.take_reading, runner=runner(session_used, week_used))

    def cancel_in_sleep(self, after=1):
        real = self.sleep

        def sleep(seconds):
            real(seconds)
            if len(self.slept) == after:
                request_cancel(self.database, "t")

        self.engine.sleep = sleep

    def events(self):
        return [(e.from_state, e.to_state) for e in self.store.events("t")]

    def test_below_at_and_above_each_threshold(self):
        cases = [
            (79, 0, False), (80, 0, True), (81, 0, True),
            (0, 89, False), (0, 90, True), (0, 91, True),
        ]
        for session_used, week_used, parks in cases:
            with self.subTest(session_used=session_used, week_used=week_used):
                self.setUp()
                self.read_with(session_used, week_used)
                self.cancel_in_sleep()
                state = self.engine.run_task("t")
                self.assertEqual(state, State.CANCELLED if parks else State.ACCEPTED)
                self.assertEqual((State.READY, State.WAITING_QUOTA) in self.events(), parks)

    def test_the_thresholds_are_those_of_the_project(self):
        self.run_task()
        self.assertEqual(self.quota.calls, [(20, 10)])

    def test_park_and_resume_for_pause_and_unknown(self):
        for status in ("pause", "unknown"):
            with self.subTest(status):
                self.setUp()
                self.quota = engine_tests.Quota(status, status, "ok")
                self.assertEqual(self.run_task(), State.ACCEPTED)
                self.assertEqual(self.events()[:3], [
                    (State.READY, State.WAITING_QUOTA), (State.WAITING_QUOTA, State.READY),
                    (State.READY, State.PREPARING),
                ])
                self.assertIn(status, self.store.events("t")[0].reason)
                self.assertEqual(sum(self.slept), 1200)
                self.assertLessEqual(max(self.slept), 2)
                waits = [line for line in self.lines if "scripted" in line and status in line]
                self.assertEqual(len([w for w in waits if "there is quota" not in w]), 2)
                self.assertNotIn("s3cret", str(self.lines) + str(self.store.events("t")))

    def test_a_task_found_parked_is_read_at_once_and_stays_without_an_event(self):
        self.store.transition("t", State.READY, State.WAITING_QUOTA, "before the kill")
        self.restart()
        self.assertEqual(self.engine.recover(), [])
        self.quota = engine_tests.Quota("pause", "ok")
        seen = []
        real = self.sleep

        def sleep(seconds):
            seen.append((len(self.quota.statuses), len(self.store.events("t"))))
            real(seconds)

        self.engine.sleep = sleep
        self.assertEqual(self.run_task(), State.ACCEPTED)
        self.assertEqual(seen[0], (1, 1))  # one reading, and no new event
        self.assertEqual(sum(self.slept), 600)

    def test_a_kill_while_parked(self):
        self.quota = engine_tests.Quota("pause")
        self.engine.sleep = mock.Mock(side_effect=engine_tests.Crash)
        with self.assertRaises(engine_tests.Crash):
            self.run_task()
        self.restart()
        self.assertEqual(self.store.task("t").state, State.WAITING_QUOTA)
        self.quota = engine_tests.Quota()
        self.engine.recover()
        self.assertEqual(self.run_task(), State.ACCEPTED)
        self.assertEqual(len(self.runs()), 1)

    def test_an_interrupt_comes_out_and_leaves_the_task_parked(self):
        self.quota = engine_tests.Quota("pause")
        self.engine.sleep = mock.Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.run_task()
        self.assertEqual(self.store.task("t").state, State.WAITING_QUOTA)

    def test_cancel_while_parked(self):
        self.quota = engine_tests.Quota("pause")
        self.cancel_in_sleep(after=3)
        self.assertEqual(self.run_task(), State.CANCELLED)
        self.assertEqual((self.runs(), len(self.slept), len(self.quota.calls)), ([], 3, 1))

    def test_cancel_during_a_reading_that_is_ok(self):
        def read(five_hour, week):
            request_cancel(self.database, "t")
            return engine_tests.Quota()(five_hour, week)

        self.quota = read
        self.assertEqual(self.run_task(), State.CANCELLED)
        self.assertEqual(self.runs(), [])

    def test_cancel_at_recovery(self):
        self.store.transition("t", State.READY, State.WAITING_QUOTA, "parked")
        request_cancel(self.database, "t")
        self.restart().recover()
        self.assertEqual(self.store.task("t").state, State.CANCELLED)

    def test_the_plan_limit_saves_the_work_waits_and_carries_on(self):
        read_at = []

        def read(five_hour, week):
            read_at.append(self.now)
            return engine_tests.Quota()(five_hour, week)

        self.quota = read
        self.assertEqual(self.run_task(limit_turn), State.ACCEPTED)
        self.assertEqual(read_at, [0, 600])  # one full interval before the next reading
        first, second = self.runs()
        ref = f"refs/harness/rejected/{first.id}"
        self.assertIn(ref, self.refs())
        self.assertIn(ref, first.reason)
        self.assertEqual(
            git_show(self.repo, f"{ref}:half.txt"), "half done"
        )
        self.assertEqual(second.verdict, Verdict.ACCEPTED)
        self.assert_clean()

    def cap(self, rounds):
        """Commit a cap on plan-limit rounds and add the task "u" that has it."""
        (self.repo / ".harness" / "project.toml").write_text(
            engine_tests.PROJECT + f"[quota]\nplan_limit_rounds = {rounds}\n"
        )
        engine_tests.git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "-am", "cap")
        self.base = engine_tests.git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.store.add_task(
            "u", title="T", base_commit=self.base, contract="code", prompt="p",
            branch="botbattery/u", limits={},
        )

    def limits(self, count):
        """A worker whose first ``count`` sessions reach the plan limit."""
        def turn(number, session):
            if len(self.worker.sessions) <= count:
                session.write("half.txt", "half done")
                return TurnResult(StopReason.PLAN_LIMIT)
            return engine_tests.good_turn(number, session)

        self.worker.turn = turn

    def coder_runs(self):
        return [run for run in self.store.runs("u") if run.judged_run is None]

    def test_the_plan_limit_five_times_never_waits_for_a_human_with_a_higher_cap(self):
        self.cap(6)
        self.limits(5)
        self.assertEqual(self.engine.run_task("u"), State.ACCEPTED)
        self.assertEqual(len(self.coder_runs()), 6)
        self.assertNotIn(State.WAITING_HUMAN, [e.to_state for e in self.store.events("u")])
        self.assertEqual(sum(self.slept), 5 * 600)

    def test_by_default_the_third_plan_limit_in_a_row_waits_for_a_human(self):
        self.limits(99)
        self.assertEqual(self.engine.run_task("t"), State.WAITING_HUMAN)
        self.assertEqual([run.verdict for run in self.runs()], [Verdict.INTERRUPTED] * 3)
        self.assertIn("plan limit ended 3 runs in a row", self.reason())
        self.assertIn(f"refs/harness/rejected/{self.runs()[-1].id}", self.reason())
        self.assertEqual(sum(self.slept), 2 * 600)

    def test_waits_for_a_reading_do_not_count_and_a_retry_counts_anew(self):
        self.limits(99)
        # A wait without a run lies inside the row that is counted.
        self.quota = engine_tests.Quota("pause", "ok")
        self.assertEqual(self.engine.run_task("t"), State.WAITING_HUMAN)
        first = self.store.events("t")[0]
        self.assertEqual((first.to_state, first.run_id), (State.WAITING_QUOTA, None))
        self.assertEqual(len(self.runs()), 3)
        self.engine.retry("t")
        self.limits(5)
        self.assertEqual(self.engine.run_task("t"), State.ACCEPTED)
        self.assertEqual(len(self.runs()), 6)

    def test_an_interrupted_run_ends_the_row(self):
        self.cap(2)
        stops = [StopReason.PLAN_LIMIT, StopReason.DIED, StopReason.PLAN_LIMIT]

        def turn(number, session):
            if stops:
                return TurnResult(stops.pop(0))
            return engine_tests.good_turn(number, session)

        self.worker.turn = turn
        self.assertEqual(self.engine.run_task("u"), State.READY)
        self.assertEqual(self.engine.run_task("u"), State.ACCEPTED)

    def test_the_end_of_a_wait_is_no_interruption(self):
        error = engine_tests.CheckStatus.ERROR
        self.assertEqual(self.run_task(None, error), State.READY)
        self.quota = engine_tests.Quota("pause", "ok")
        self.assertEqual(self.run_task(None, error), State.READY)

    def test_a_pause_does_not_reset_the_interruptions(self):
        error = engine_tests.CheckStatus.ERROR
        self.assertEqual(self.run_task(None, error), State.READY)
        self.assertEqual(self.run_task(None, error), State.READY)
        self.quota = engine_tests.Quota("pause", "ok")
        self.assertEqual(self.run_task(None, error), State.WAITING_HUMAN)
        self.assertIn("could not be run", self.reason())


class TwoKindsQuotaTests(engine_tests.TwoKindsCase):
    def reasons(self):
        return [event.reason for event in self.store.events("t")]

    def test_both_kinds_are_read_in_order_with_their_own_thresholds(self):
        self.assertEqual(self.engine.run_task("t"), State.ACCEPTED)
        self.assertEqual(self.read, [("alpha", 30, 15), ("beta", 20, 10)])

    def test_the_reviewers_limit_parks_before_the_coder_starts(self):
        self.quotas["beta"] = engine_tests.Quota("pause", "ok")
        started = []

        def sleep(seconds):
            started.append(len(self.worker.sessions))
            self.sleep(seconds)

        self.engine.sleep = sleep
        self.assertEqual(self.engine.run_task("t"), State.ACCEPTED)
        self.assertEqual(set(started), {0})
        self.assertEqual(sum(self.slept), 600)
        self.assertEqual(self.store.events("t")[0].to_state, State.WAITING_QUOTA)
        self.assertEqual([kind for kind, *_ in self.read], ["alpha", "beta"] * 2)

    def test_at_the_coders_limit_the_reviewers_quota_is_not_read(self):
        self.quotas["alpha"] = engine_tests.Quota("pause", "ok")
        self.assertEqual(self.engine.run_task("t"), State.ACCEPTED)
        self.assertEqual([kind for kind, *_ in self.read], ["alpha", "alpha", "beta"])

    def test_the_texts_name_the_kinds(self):
        self.quotas["beta"] = engine_tests.Quota("pause", "ok")
        self.engine.run_task("t")
        parked, again = self.reasons()[:2]
        self.assertTrue(parked.startswith("beta: pause: scripted [redacted]"), parked)
        self.assertEqual(
            again,
            "there is quota again: alpha: ok: scripted [redacted]; 5h 50% left; week 50% left; "
            "beta: ok: scripted [redacted]; 5h 50% left; week 50% left",
        )

    def one_kind(self, writer, judge):
        self.commit_project(
            f'[workers.writer]\nkind = "alpha"\nmodel = "m"\n{writer}'
            f'[workers.judge]\nkind = "alpha"\nmodel = "r"\n{judge}'
            '[roles]\ncoder = "writer"\nreviewer = "judge"\n'
        )
        self.store.add_task(
            "u", title="T", base_commit=self.base, contract="code", prompt="p",
            branch="botbattery/u", limits={},
        )
        self.assertEqual(self.engine.run_task("u"), State.ACCEPTED)

    def test_one_kind_is_read_once_with_the_higher_values(self):
        self.one_kind("five_hour = 40\nweek = 50\n", "five_hour = 10\nweek = 5\n")
        self.assertEqual(self.read, [("alpha", 40, 50)])

    def test_each_worker_may_have_one_of_the_higher_values(self):
        self.one_kind("five_hour = 40\nweek = 5\n", "five_hour = 10\nweek = 50\n")
        self.assertEqual(self.read, [("alpha", 40, 50)])

    def test_with_one_kind_the_texts_name_no_kind(self):
        self.quotas["alpha"] = engine_tests.Quota("pause", "ok")
        self.one_kind("", "")
        parked, again = [event.reason for event in self.store.events("u")][:2]
        self.assertTrue(parked.startswith("pause: "), parked)
        self.assertTrue(again.startswith("there is quota again: ok: "), again)
        self.assertNotIn("alpha", parked + again)

    def test_a_cancel_during_the_second_reading(self):
        def read(five_hour, week):
            request_cancel(self.database, "t")
            return engine_tests.Quota()(five_hour, week)

        self.quotas["beta"] = read
        self.assertEqual(self.engine.run_task("t"), State.CANCELLED)
        self.assertEqual((self.worker.sessions, self.runs()), ([], []))


class LiveCountTests(engine_tests.Case):
    def test_a_kill_in_mid_turn_keeps_the_live_counts_as_incomplete(self):
        def turn(number, session):
            session.handlers.usage(Counts(1, 2))
            session.handlers.usage(Counts(3, 4, 5, 6))
            raise engine_tests.Crash

        with self.assertRaises(engine_tests.Crash):
            self.run_task(turn)
        self.restart().recover()
        self.assertEqual(
            self.store.usage_totals(self.runs()[0].id), Usage(3, 4, 5, 6, None, False)
        )

    def test_a_finished_turn_replaces_them(self):
        def turn(number, session):
            session.handlers.usage(Counts(1000, 1000))
            engine_tests.good_turn(number, session)
            return TurnResult(StopReason.FINISHED, Counts(10, 5), cost=0.5)

        self.assertEqual(self.run_task(turn), State.ACCEPTED)
        self.assertEqual(
            self.store.usage_totals(self.runs()[0].id), Usage(10, 5, 0, 0, 0.5, True)
        )

    def test_a_turn_that_is_cut_off_is_incomplete(self):
        def fail(number, session):
            raise WorkerError("closed")

        for turn in (
            fail,
            lambda *_: TurnResult(StopReason.DIED, cost=0.1),
            lambda *_: TurnResult(StopReason.PROTOCOL_ERROR, cost=0.1),
        ):
            with self.subTest(turn):
                self.setUp()
                self.run_task(turn)
                self.assertFalse(self.store.usage_totals(self.runs()[0].id).complete)

    def test_a_store_that_fails_on_live_counts_stops_the_engine(self):
        def turn(number, session):
            with mock.patch.object(Store, "add_usage", side_effect=StoreError("full")):
                try:  # as the adapter may do with an error of a handler
                    session.handlers.usage(Counts(1, 1))
                except StoreError:
                    pass
            self.assertTrue(session.handlers.cancelled())
            return TurnResult(StopReason.CANCELLED)

        with self.assertRaisesRegex(StoreError, "full"):
            self.run_task(turn)
        self.assertEqual(self.store.task("t").state, State.WORKING)

    def test_cost_over_two_turns_of_which_one_is_unknown(self):
        def turn(number, session):
            engine_tests.repaired_turn(number, session)
            return TurnResult(StopReason.FINISHED, Counts(1), cost=0.5 if number == 1 else None)

        self.assertEqual(self.run_task(turn), State.ACCEPTED)
        totals = self.store.usage_totals(self.runs()[0].id)
        self.assertEqual((totals.cost, totals.input_tokens, totals.complete), (None, 2, True))


class CompleteAndCommitTests(engine_tests.Case):
    def test_counts_are_incomplete_if_the_worker_says_so(self):
        def turn(number, session):
            engine_tests.good_turn(number, session)
            return TurnResult(StopReason.FINISHED, Counts(1), cost=0.1, complete=False)

        self.assertEqual(self.run_task(turn), State.ACCEPTED)
        self.assertFalse(self.store.usage_totals(self.runs()[0].id).complete)

    def test_the_commit_is_stored_with_the_accepted_state(self):
        self.assertIsNone(self.store.task("t").commit_id)
        self.assertEqual(self.run_task(), State.ACCEPTED)
        self.assertEqual([self.store.task("t").commit_id], self.branch_commits())

    def test_recovery_of_a_commit_stores_it_too(self):
        with mock.patch.object(Workspace, "commit", side_effect=engine_tests.Crash):
            with self.assertRaises(engine_tests.Crash):
                self.run_task()
        self.restart().recover()
        self.assertEqual([self.store.task("t").commit_id], self.branch_commits())


class RepairNumberTests(engine_tests.Case):
    def allow(self, repairs):
        (self.repo / ".harness" / "project.toml").write_text(
            engine_tests.PROJECT + f"[repairs]\nchecks = {repairs}\n"
        )
        engine_tests.git(
            self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "-am", "repairs"
        )
        self.base = engine_tests.git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.store.add_task(
            "u", title="T", base_commit=self.base, contract="code", prompt="p",
            branch="botbattery/u", limits={},
        )

    def test_no_repair(self):
        self.allow(0)
        self.worker.turn = engine_tests.repaired_turn
        self.assertEqual(self.engine.run_task("u"), State.WAITING_HUMAN)
        self.assertIn(
            "not right, and the project allows no repair",
            self.store.events("u")[-1].reason,
        )
        self.assertEqual(len(self.worker.sessions[0].prompts), 1)

    def test_two_repairs(self):
        self.allow(2)

        def turn(number, session):
            session.write("work.txt", "good" if number > 2 else f"bad {number}")
            session.submit()

        self.worker.turn = turn
        self.assertEqual(self.engine.run_task("u"), State.ACCEPTED)
        run, review_run = self.store.runs("u")
        self.assertEqual((run.check_repairs, review_run.judged_run), (2, run.id))
        folders = sorted(p.name for p in (self.data / "runs" / run.id).glob("checks-*"))
        self.assertEqual(folders, ["checks-1", "checks-2", "checks-3"])


class CliParkTests(cli_tests.CliCase):
    def test_cancel_of_a_parked_task_from_the_command(self):
        self.data.mkdir()
        with Store.open(self.database) as store:
            store.add_task(
                "t", title="T", base_commit=self.base, contract="code", prompt="p",
                branch="botbattery/t", limits={},
            )
            store.transition("t", State.READY, State.WAITING_QUOTA, "parked")
        self.assertIn("is cancelled", self.command("cancel", "t")[1])
        self.assertEqual(self.state(), State.CANCELLED)

    def test_the_command_waits_and_then_accepts(self):
        self.quota = engine_tests.Quota("pause", "ok")
        # `main` takes no clock: give its engine the one that the fake sleep moves.
        with mock.patch.object(cli, "Engine", partial(cli.Engine, clock=lambda: self.now)):
            code, out, _ = self.run_command()
        self.assertEqual(code, 0)
        self.assertIn("t: waiting_quota (pause", out)
        self.assertEqual(sum(self.slept), 600)


def git_show(repo, name):
    return engine_tests.git(repo, "show", name).decode()


if __name__ == "__main__":
    unittest.main()
