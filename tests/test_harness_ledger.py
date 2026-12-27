"""Tests for the ledger of token use and `botbattery import`, whichever agent wrote the logs."""

import contextlib
import io
import unittest
from unittest import mock

from tests.test_harness_claude_logs import LedgerTestCase, at, said
from botbattery import ledger
from botbattery.adapters import registry
from botbattery.adapters.known import OLD_FORM_KIND
from botbattery.cli import main
from botbattery.store import LedgerRequest, Source, State, Store, StoreError, Verdict
from botbattery.worker import Kind


class ArgumentTests(LedgerTestCase):
    """Each call would succeed, or fail otherwise, without the check of its argument."""

    def setUp(self):
        super().setUp()
        self.write([said("m1")])

    def assert_refused(self, message, *args):
        code, text = self.command(*args)
        self.assertEqual(code, 2, text)
        self.assertIn(message, text)
        self.assertFalse(self.database.exists())

    def test_neither_session_nor_runs(self):
        self.assert_refused("either a session or --runs")

    def test_session_and_runs(self):
        self.assert_refused("either a session or --runs", "s1", "--runs")

    def test_session_without_package(self):
        self.assert_refused("a session needs --package", "s1")

    def test_session_id_with_a_path(self):
        self.assert_refused("not a session ID", "../x", "--package", "A")

    def test_session_id_too_long(self):
        self.assert_refused("not a session ID", "s" * 101, "--package", "A")

    def test_bad_package_name(self):
        self.assert_refused("not a package name", "s1", "--package", "A", "b d")

    def test_package_name_too_long(self):
        self.assert_refused("not a package name", "s1", "--package", "p" * 101)

    def test_runs_with_package(self):
        self.assert_refused("--runs takes no", "--runs", "--package", "A")

    def test_runs_with_since(self):
        self.assert_refused("--runs takes no", "--runs", "--since", at(1))

    def test_runs_with_until(self):
        self.assert_refused("--runs takes no", "--runs", "--until", at(1))

    def test_unreadable_since(self):
        self.assert_refused("--since is not an ISO-8601 time", "s1", "--package", "A", "--since", "soon")

    def test_unreadable_until(self):
        self.assert_refused("--until is not an ISO-8601 time", "s1", "--package", "A", "--until", "soon")

    def test_since_before_year_one(self):
        self.assert_refused("--since is not an ISO-8601 time", "s1", "--package", "A", "--since", "0001-01-01T00:00:00+05:00")

    def test_empty_period(self):
        self.assert_refused("--since must be before --until", "s1", "--package", "A", "--since", at(2), "--until", at(2))

    def test_longest_names(self):
        session, package = "s" * 100, "p" * 100
        self.write([said("m1")], session)
        self.imported(session, "--package", package)
        self.assertEqual([x.package for x in self.read("shares")], [package])


class KindTests(LedgerTestCase):
    """`import --runs` reads each run with the reader of its kind."""

    def run_of(self, task, kind, transcript=True):
        self.data.mkdir(exist_ok=True)
        with contextlib.closing(Store.open(self.database)) as store:
            store.add_task(task, title="t", base_commit="abc", contract="c", prompt="p",
                           branch=f"b/{task}", limits={})
            store.transition(task, State.READY, State.PREPARING, "r", kind=kind)
            store.transition(task, State.PREPARING, State.WORKING, "r")
            run = store.runs(task)[0].id
            store.end_run(run, Verdict.REJECTED, "r")
        if transcript:
            path = self.data / "runs" / run / "transcript.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("")
        return run

    def kind(self, model):
        def read(path, root, tracked, tally):
            time = "2026-12-26T09:00:00.000000Z"
            return [LedgerRequest(1, time, model, 1, 0, 0, 0, 0, None)], []

        return Kind(self.fail, self.fail, read_run=read)

    def import_runs(self, kinds):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["import", "--runs"], kinds=kinds)
        self.assertEqual(code, 0, out.getvalue())
        return out.getvalue()

    def models(self, run):
        return [r.model for r in self.read("requests", run)]

    def test_each_run_is_read_by_its_kind(self):
        first, second = self.run_of("T1", "alpha"), self.run_of("T2", "beta")
        self.import_runs({"alpha": self.kind("a"), "beta": self.kind("b")})
        self.assertEqual((self.models(first), self.models(second)), (["a"], ["b"]))

    def test_a_run_without_a_kind(self):
        run = self.run_of("T1", None)
        self.import_runs({OLD_FORM_KIND: self.kind("old"), "beta": self.kind("b")})
        self.assertEqual(self.models(run), ["old"])

    def assert_no_reader(self, kinds):
        other = self.run_of("T1", "alpha")
        run = self.run_of("T2", "beta")
        missing = self.run_of("T3", "beta", transcript=False)
        text = self.import_runs({"alpha": self.kind("a"), **kinds})
        self.assertIn(f"{run}: no log reader for the kind 'beta'", text)
        self.assertIn(f"{missing}: no transcript", text)
        self.assertNotIn(f"{missing}: no log reader", text)
        self.assertEqual([s.id for s in self.read("sources")], [other])
        self.import_runs({"alpha": self.kind("a"), "beta": self.kind("b")})
        self.assertEqual(self.models(run), ["b"])

    def test_a_kind_without_a_reader(self):
        self.assert_no_reader({"beta": Kind(self.fail, self.fail)})

    def test_an_unknown_kind(self):
        self.assert_no_reader({})


class LeadTests(LedgerTestCase):
    def test_a_session_is_read_by_the_reader_of_the_lead(self):
        log = self.repo / "made-up.log"

        def read(session, main_log, subagent_logs, root, tracked, tally, main_requests=()):
            request = LedgerRequest(1, "2026-12-26T09:00:00.000000Z", "made-up", 1, 0, 0, 0, 0, None)
            return [(Source(session, "session", "lead", None), [request], [])]

        reader = ledger.SessionReader(lambda root: self.repo, lambda folder, s: (log, []), read)
        with mock.patch.object(registry, "LEAD", reader):
            self.imported()
        self.assertEqual([r.model for r in self.read("requests", "s1")], ["made-up"])


class StoreLedgerTests(LedgerTestCase):
    def test_touching_periods_and_unknown_sources(self):
        with contextlib.closing(Store.open(self.repo / "x.db")) as store:
            store.import_source(Source("s", "session", "lead", None), [], [])
            store.set_shares("s", at(1), at(2), ["A"])
            store.set_shares("s", at(2), at(3), ["B"])
            with self.assertRaises(StoreError):
                store.set_shares("s", at(1), at(3), ["C"])
            self.assertEqual([s.package for s in store.shares()], ["A", "B"])
            self.assertEqual((store.requests("no"), store.outputs("no")), ([], []))


if __name__ == "__main__":
    unittest.main()
