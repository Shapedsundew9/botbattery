"""`botbattery explain`: what the ledger of token use says.

Prices in USD per million tokens, as (input, 5-minute write, 1-hour write, cache read, output):
Sonnet 2, 2.5, 4, 0.1, 10. Haiku 0.1, 0.125, 0.2, 0.01, 0.5, and above 100,000 input tokens
0.5, 0.625, 1, 0.05, 2.5.
"""

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from botbattery.cli import main
from botbattery.store import LedgerRequest, Source, State, Store, ToolOutput, Verdict

SONNET = "claude-sonnet-5-6"
HAIKU = "claude-haiku-5-5"
UNKNOWN = "other-model"
M = 1_000_000
OPEN = "0001-01-01T00:00:00.000000Z"
END = "9999-12-31T23:59:59.999999Z"


def at(hour, minute=0, second=0):
    return f"2026-12-20T{hour:02}:{minute:02}:{second:02}.000000Z"


def req(number, time, cost, *, model=SONNET, input=0, read=0, w5=0, w1=0, output=0):
    return LedgerRequest(number, time, model, input, read, w5, w1, output, cost)


def out(number, request, characters, path=None, *, part=1, files=None, tool="Read"):
    files = (1 if path else 0) if files is None else files
    return ToolOutput(number, part, request, tool, characters, path, files)


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name).resolve()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / ".gitignore").write_text(".botbattery/\n")
        self.data = self.repo / ".botbattery"
        self.database = self.data / "harness.db"
        before = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, before)

    def store(self):
        self.data.mkdir(exist_ok=True)
        return Store.open(self.database)

    def put(self, name, requests, outputs=(), *, packages=("A",), since=OPEN, until=END,
            kind="session", role="lead", parent=None):
        with self.store() as store:
            source = Source(name, kind, role, parent)
            store.import_session([(source, requests, list(outputs))], since, until, packages)

    def command(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["explain", *arguments])
        return code, stdout.getvalue(), stderr.getvalue()

    def document(self, *arguments):
        code, stdout, stderr = self.command(*arguments, "--json")
        self.assertEqual((code, stderr), (0, ""))
        return json.loads(stdout)

    def costs(self, document):
        return {p["package"]: p["cost"]["total"] for p in document["packages"]}


class PackageTests(Case):
    def setUp(self):
        super().setUp()
        self.put("s1", [req(1, at(10), 2.0, input=M), req(2, at(11), 10.0, output=M)],
                 packages=("WP-2", "WP-1"), until=at(12))
        self.put("s1", [req(1, at(10), 2.0, input=M), req(2, at(11), 10.0, output=M),
                        req(3, at(13), 2.0, input=M)], packages=("WP-3",), since=at(12))
        self.put("a1", [req(1, at(10, 30), 2.5, w5=M)], packages=(), kind="subagent",
                 role="coder", parent="s1")
        self.put("s2", [req(1, at(10, 45), 4.0, w1=M)], packages=())

    def test_shares_split_and_periods(self):
        document = self.document()
        self.assertEqual([p["package"] for p in document["packages"]],
                         ["WP-1", "WP-2", "WP-3", None])
        self.assertEqual(self.costs(document),
                         {"WP-1": 7.25, "WP-2": 7.25, "WP-3": 2.0, None: 4.0})
        self.assertEqual(document["total"]["cost"], {
            "cache_write": 6.5, "cache_read": 0.0, "input": 4.0, "output": 10.0, "total": 20.5})
        self.assertEqual(document["total"]["requests"], 5)

    def test_subagent_counts_for_its_parents_packages(self):
        first = self.document()["packages"][0]
        self.assertEqual([r["role"] for r in first["roles"]], ["lead", "coder"])
        self.assertEqual(first["roles"][1]["cost"]["cache_write"], 1.25)
        self.assertEqual(first["requests"], 3)

    def test_named_package_keeps_whole_total(self):
        document = self.document("WP-1")
        self.assertEqual(self.costs(document), {"WP-1": 7.25})
        self.assertEqual(document["total"]["cost"]["total"], 14.5)
        self.assertEqual(document["total"]["requests"], 3)
        self.assertIn("total is more than the sum", self.command("WP-1")[1])

    def test_total_of_all_has_no_note(self):
        self.assertNotIn("total is more than", self.command()[1])

    def test_since_between_two_requests(self):
        document = self.document("--since", "2026-12-20T10:50Z")
        self.assertEqual(document["since"], at(10, 50))
        self.assertEqual(self.costs(document), {"WP-1": 5.0, "WP-2": 5.0, "WP-3": 2.0})

    def test_since_keeps_a_request_at_that_time(self):
        self.assertEqual(self.document("--since", at(13))["total"]["requests"], 1)

    def test_nothing_in_the_period(self):
        document = self.document("--since", at(23))
        self.assertEqual((document["packages"], document["total"]["requests"]), ([], 0))
        self.assertEqual(self.command("--since", at(23))[1], "nothing to explain\n")

    def test_unknown_package(self):
        code, stdout, stderr = self.command("WP-1", "WP-9")
        self.assertEqual((code, stdout), (2, ""))
        self.assertEqual(stderr, "botbattery: no package WP-9 in the ledger\n")

    def test_unreadable_time(self):
        code, _, stderr = self.command("--since", "yesterday")
        self.assertEqual(code, 2)
        self.assertIn("--since is not an ISO-8601 time", stderr)

    def test_keys_of_the_document(self):
        document = self.document()
        tally = {"cost", "requests", "unpriced", "failed"}
        self.assertEqual(set(document), {"since", "packages", "total", "context", "cache", "scripts"})
        self.assertIsNone(document["since"])
        package = document["packages"][0]
        self.assertEqual(set(package), tally | {"package", "roles"})
        self.assertEqual(set(package["roles"][0]), tally | {"role"})
        self.assertEqual(set(document["total"]), tally)
        self.assertEqual(set(package["cost"]),
                         {"cache_write", "cache_read", "input", "output", "total"})
        context = document["context"]
        self.assertEqual(set(context),
                         {"sources", "tools", "files", "divided", "without_file"})
        self.assertEqual(set(context["sources"][0]), {
            "source", "kind", "role", "verdict", "cost", "requests", "first", "largest"})
        self.assertEqual(set(document["cache"][0]), {
            "role", "waits", "waits_rewritten", "waits_cost", "other_rewritten", "other_cost",
            "write_cost", "read_cost", "other_lifetime"})
        self.assertEqual(set(document["cache"][0]["other_lifetime"]),
                         {"write_cost", "read_cost"})

    def test_text_has_headings_and_lines(self):
        text = self.command()[1]
        for part in ("Cost", "Context", "Cache", "(no package)", "  coder", "total", "20.50",
                     "1,000,000"):
            self.assertIn(part, text)

    def test_database_is_unchanged_and_alone(self):
        before = self.database.read_bytes()
        self.command()
        self.assertEqual(self.database.read_bytes(), before)
        own = {"harness.db", "harness.db-wal", "harness.db-shm", "harness.db.lock"}
        self.assertLessEqual({p.name for p in self.data.iterdir()}, own)

    def test_closed_pipe(self):
        read, write = os.pipe()
        os.close(read)
        result = subprocess.run(
            [sys.executable, "-c", "import sys; from botbattery.cli import main;"
             " sys.exit(main(['explain']))"],
            stdout=write, stderr=subprocess.PIPE, check=False,
            env={"PATH": os.environ["PATH"],
                 "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
        )
        os.close(write)
        self.assertEqual((result.returncode, result.stderr), (0, b""))


class RunTests(Case):
    def setUp(self):
        super().setUp()
        runs = []
        with self.store() as store:
            for task in ("good", "bad"):
                store.add_task(task, title="t", base_commit="abc", contract="c", prompt="p",
                               branch=f"b/{task}", limits={})
                store.transition(task, State.READY, State.PREPARING, "r")
                store.transition(task, State.PREPARING, State.WORKING, "r")
                runs.append(store.runs(task)[0].id)
            store.transition("good", State.WORKING, State.CHECKING, "r")
            store.transition("good", State.CHECKING, State.REVIEWING, "r")
            review = store.start_review(runs[0], model="m")
        self.good, self.bad, self.review = runs[0], runs[1], review
        with self.store() as store:
            store.transition("good", State.REVIEWING, State.COMMITTING, "r")
            store.transition("good", State.COMMITTING, State.ACCEPTED, "r", commit="abc")
            store.end_run(self.bad, Verdict.REJECTED, "r")
            self.verdicts = {run: store.run(run).verdict
                             for run in (self.good, self.bad, self.review)}
        for name, role, cost, tokens in ((self.good, "coder", 2.0, M),
                                         (self.bad, "coder", 4.0, 2 * M),
                                         (self.review, "reviewer", 6.0, 3 * M)):
            self.put(name, [req(1, at(10), cost, input=tokens)], kind="run", role=role)

    def test_failed_is_the_cost_of_runs_not_accepted(self):
        self.assertEqual(self.verdicts[self.good], Verdict.ACCEPTED)
        self.assertEqual(self.verdicts[self.bad], Verdict.REJECTED)
        # The task was committed while the review was open: it was interrupted.
        self.assertEqual(self.verdicts[self.review], Verdict.INTERRUPTED)
        document = self.document()
        self.assertEqual(document["total"]["failed"], 4.0 + 6.0)
        self.assertEqual([r["role"] for r in document["packages"][0]["roles"]],
                         ["coder", "reviewer"])

    def test_sources_by_cost_with_their_verdicts(self):
        sources = self.document()["context"]["sources"]
        self.assertEqual([s["source"] for s in sources], [self.review, self.bad, self.good])
        self.assertEqual([s["verdict"] for s in sources],
                         [self.verdicts[s["source"]] for s in sources])

    def test_text_marks_a_failed_run(self):
        text = self.command()[1]
        line = next(line for line in text.splitlines() if line.startswith(self.bad))
        self.assertIn("rejected", line)
        line = next(line for line in text.splitlines() if line.startswith(self.good))
        self.assertNotIn("accepted", line)


class PriceTests(Case):
    def test_model_without_a_price_alone(self):
        self.put("s", [req(1, at(10), None, model=UNKNOWN, input=M)])
        document = self.document()
        self.assertEqual((document["total"]["requests"], document["total"]["unpriced"],
                          document["total"]["cost"]["total"]), (1, 1, 0.0))
        self.assertIn("requests without a price, which add no cost: 1", self.command()[1])

    def test_model_without_a_price_with_others(self):
        self.put("s", [req(1, at(10), None, model=UNKNOWN, input=M),
                       req(2, at(11), 2.0, input=M)])
        total = self.document()["total"]
        self.assertEqual((total["requests"], total["unpriced"], total["cost"]["input"]),
                         (2, 1, 2.0))

    def test_haiku_at_the_limit(self):
        self.put("s", [req(1, at(10), 0.01, model=HAIKU, input=100_000)])
        self.assertAlmostEqual(self.document()["total"]["cost"]["input"], 0.01)

    def test_haiku_above_the_limit_with_cached_tokens(self):
        # 0.5 * 1 input + 0.05 * 100,000 read, per million
        self.put("s", [req(1, at(10), 0.0050005, model=HAIKU, input=1, read=100_000)])
        cost = self.document()["total"]["cost"]
        self.assertAlmostEqual(cost["input"], 0.0000005)
        self.assertAlmostEqual(cost["cache_read"], 0.005)

    def test_long_haiku_beside_a_model_without_a_price(self):
        # Above the limit: 0.5 input, 0.625 and 1 write, 0.05 read, 2.5 output, per million.
        self.put("s", [req(1, at(10), 4.675, model=HAIKU, input=M, w5=M, w1=M, read=M, output=M),
                       req(2, at(11), None, model=UNKNOWN, input=M)])
        total = self.document()["total"]
        self.assertEqual((total["requests"], total["unpriced"]), (2, 1))
        for part, expected in (("input", 0.5), ("cache_write", 1.625), ("cache_read", 0.05),
                               ("output", 2.5), ("total", 4.675)):
            self.assertAlmostEqual(total["cost"][part], expected, msg=part)

    def test_changed_prices_are_said(self):
        self.put("s", [req(1, at(10), 3.0, input=M)])
        code, stdout, stderr = self.command("--json")
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "the prices have changed since the import: import again\n")
        self.assertEqual(json.loads(stdout)["total"]["cost"]["total"], 3.0)

    def test_parts_add_up_to_the_stored_cost(self):
        # 2 + 2.5 + 4 + 0.1 + 10
        self.put("s", [req(1, at(10), 18.6, input=M, w5=M, w1=M, read=M, output=M)])
        cost = self.document()["total"]["cost"]
        self.assertAlmostEqual(sum(cost.values()) - cost["total"], 18.6)


class ContextTests(Case):
    def test_output_in_three_parts_and_one_without_a_file(self):
        self.put("s", [req(1, at(10), 0.0), req(2, at(11), 0.0)], [
            *(out(1, 2, 100, path, part=i, files=3) for i, path in enumerate("abc", 1)),
            out(2, 2, 50, tool="Bash"),
        ])
        context = self.document()["context"]
        self.assertEqual(context["tools"], [
            {"tool": "Read", "outputs": 1, "characters": 300},
            {"tool": "Bash", "outputs": 1, "characters": 50}])
        self.assertEqual((context["divided"], context["without_file"]), (300, 50))
        self.assertIn("not measured per file: 300", self.command()[1])

    def test_file_read_again_in_one_source_and_in_two(self):
        requests = [req(1, at(10), 0.0)]
        self.put("s", requests, [out(1, 1, 10, "f"), out(2, 1, 10, "f"), out(3, 1, 10, "f")])
        self.put("t", requests, [out(1, 1, 10, "f")])
        self.assertEqual(self.document()["context"]["files"], [
            {"path": "f", "characters": 40, "outputs": 4, "sources": 2, "again": 2}])

    def test_only_ten_files_by_characters_then_name(self):
        paths = "lkjihgfedcba"
        self.put("s", [req(1, at(10), 0.0)],
                 [out(i, 1, 99 if path == "k" else 5, path) for i, path in enumerate(paths, 1)])
        files = self.document()["context"]["files"]
        self.assertEqual("".join(f["path"] for f in files), "kabcdefghi")

    def test_output_counts_with_the_request_that_read_it(self):
        self.put("s", [req(1, at(10), 0.0), req(2, at(11), 0.0)],
                 [out(1, 1, 10, "early"), out(2, 2, 10, "late")])
        files = self.document("--since", at(11))["context"]["files"]
        self.assertEqual([f["path"] for f in files], ["late"])

    def test_first_and_largest_input(self):
        self.put("s", [req(1, at(10), None, input=1, read=2, w5=3, w1=4),
                       req(2, at(11), None, input=100), req(3, at(12), None, input=5)])
        source = self.document()["context"]["sources"][0]
        self.assertEqual((source["first"], source["largest"]), (10, 100))

    def test_control_character_in_a_name(self):
        self.put("s", [req(1, at(10), 2.0, input=M)], [out(1, 1, 10, "a\x1b[2J\nb")],
                 packages=("W\x1b\rP",))
        text = self.command()[1]
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\r", text)
        self.assertNotIn("\nb ", text)
        self.assertIn("W\\u001b\\rP", text)


class CacheTests(Case):
    def cache(self, *requests, arguments=()):
        self.put("s", list(requests))
        return self.document(*arguments)["cache"][0]

    def pair(self, second_time, *, lifetime="w5", read=0, again=M):
        """A request that writes a million tokens and a second one that writes ``again``."""
        price = {"w5": 2.5, "w1": 4.0}[lifetime]
        return self.cache(
            req(1, at(10), price, **{lifetime: M}),
            req(2, second_time, price * again / M + 0.1 * read / M, read=read,
                **{lifetime: again}),
        )

    def test_gap_of_300_seconds_is_no_wait(self):
        row = self.pair(at(10, 5))
        self.assertEqual((row["waits"], row["other_rewritten"]), (0, M))
        self.assertAlmostEqual(row["other_cost"], 2.4)  # 2.5 - 0.1

    def test_gap_of_301_seconds_is_a_wait(self):
        row = self.pair(at(10, 5, 1))
        self.assertEqual((row["waits"], row["waits_rewritten"], row["other_rewritten"]),
                         (1, M, 0))
        self.assertAlmostEqual(row["waits_cost"], 2.4)

    def test_gap_of_3600_seconds_with_one_hour(self):
        row = self.pair(at(11), lifetime="w1")
        self.assertEqual((row["waits"], row["other_rewritten"]), (0, M))
        self.assertAlmostEqual(row["other_cost"], 3.9)

    def test_gap_of_3601_seconds_with_one_hour(self):
        row = self.pair(at(11, 0, 1), lifetime="w1")
        self.assertEqual((row["waits"], row["waits_rewritten"]), (1, M))

    def test_999_tokens_are_not_written_again(self):
        row = self.pair(at(10, 1), read=M - 999, again=2000)
        self.assertEqual(row["other_rewritten"], 0)

    def test_1000_tokens_are_written_again(self):
        row = self.pair(at(10, 1), read=M - 1000, again=2000)
        self.assertEqual(row["other_rewritten"], 1000)

    def test_average_price_of_both_lifetimes(self):
        row = self.cache(req(1, at(10), 4.0, input=2 * M),
                         req(2, at(10, 1), 6.5, w5=M, w1=M))
        self.assertAlmostEqual(row["other_cost"], 2 * (3.25 - 0.1))

    def test_from_five_minutes_to_one_hour(self):
        row = self.pair(at(10, 10), read=200_000, again=900_000)
        # writes: 1M and 0.9M at 4, of which 0.8M would have been read instead
        self.assertAlmostEqual(row["write_cost"], 4.75)
        self.assertAlmostEqual(row["read_cost"], 0.02)
        self.assertAlmostEqual(row["other_lifetime"]["write_cost"], 4.0 + 3.6 - 3.2)
        self.assertAlmostEqual(row["other_lifetime"]["read_cost"], 0.02 + 0.08)

    def test_from_one_hour_to_five_minutes(self):
        row = self.pair(at(10, 10), lifetime="w1", read=200_000, again=800_000)
        # writes: 1M and 0.8M at 2.5, and the 0.2M that were read, written too
        self.assertAlmostEqual(row["other_lifetime"]["write_cost"], 2.5 + 2.0 + 0.5)
        self.assertAlmostEqual(row["other_lifetime"]["read_cost"], 0.0)

    def test_two_models_in_one_source(self):
        row = self.cache(req(1, at(10), 2.5, w5=M),
                         req(2, at(10, 1), 0.625, model=HAIKU, w5=M),
                         req(3, at(10, 2), 2.5, w5=M))
        # Only the third has one before it of its model: the first.
        self.assertEqual(row["other_rewritten"], M)
        self.assertAlmostEqual(row["other_cost"], 2.4)

    def test_the_request_before_need_not_be_counted(self):
        self.put("s", [req(1, at(10), 2.5, w5=M), req(2, at(11), 2.5, w5=M)])
        row = self.document("--since", at(11))["cache"][0]
        self.assertEqual((row["waits"], row["waits_rewritten"]), (1, M))


class EmptyTests(Case):
    def assert_nothing(self):
        self.assertEqual(self.command(), (0, "nothing to explain\n", ""))
        document = self.document()
        self.assertEqual((document["packages"], document["cache"]), ([], []))
        self.assertEqual(document["context"], {
            "sources": [], "tools": [], "files": [], "divided": 0, "without_file": 0})
        self.assertEqual(document["total"]["cost"]["total"], 0)

    def test_no_database_and_none_is_created(self):
        self.assert_nothing()
        self.assertFalse(self.data.exists())

    def test_empty_ledger(self):
        self.store().close()
        self.assert_nothing()

    def test_old_database_says_what_to_do(self):
        self.store().close()
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.execute("PRAGMA user_version = 4")
        code, _, stderr = self.command()
        self.assertEqual(code, 2)
        self.assertIn("older than the supported version", stderr)
        self.assertIn("the next `botbattery run` upgrades it", stderr)


class ScriptTests(Case):
    def script(self, task="T", verdict=Verdict.ACCEPTED, started=at(10).replace("Z", "+00:00"),
               path="s.py"):
        with self.store() as store:
            if task not in [t.id for t in store.tasks()]:
                store.add_task(task, title="t", base_commit="c", contract="c", prompt="p",
                               branch=f"b/{task}", limits={})
            run = store.start_run(task, script=path)
            store.transition(task, State.PREPARING, State.WORKING, "r")
            steps = {
                None: (),
                Verdict.ACCEPTED: (State.CHECKING, State.COMMITTING, State.ACCEPTED),
                Verdict.INTERRUPTED: (State.READY,),
            }[verdict]
            for state in steps:
                store.transition(task, store.task(task).state, state, "r")
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE runs SET started_at = ? WHERE id = ?", (started, run))

    def row(self, task="T", runs=1, not_accepted=0):
        return {"package": task, "script": "s.py", "runs": runs, "not_accepted": not_accepted}

    def test_only_scripts(self):
        self.script("T2")
        self.script("T1")
        document = self.document()
        self.assertEqual(document["scripts"], [self.row("T1"), self.row("T2")])
        self.assertEqual(list(document)[-1], "scripts")
        out = self.command()[1]
        self.assertTrue(out.startswith("Scripts\npackage"), out)
        self.assertTrue(out.endswith("a script has no model, tokens or cost\n"), out)
        self.assertNotIn("Cost\n", out)

    def test_scripts_and_requests(self):
        self.put("s", [req(1, at(10), 2.0, input=M)])
        self.script()
        self.assertEqual(self.document()["scripts"], [self.row()])
        out = self.command()[1]
        self.assertTrue(out.startswith("Cost\n"), out)
        self.assertLess(out.index("\nCache\n"), out.index("\nScripts\n"))

    def test_without_scripts_all_is_as_before(self):
        self.put("s", [req(1, at(10), 2.0, input=M)])
        self.assertEqual(self.document()["scripts"], [])
        self.assertNotIn("Scripts", self.command()[1])

    def test_a_scripts_package_by_name(self):
        self.put("s", [req(1, at(10), 2.0, input=M)])
        self.script("T1")
        self.script("T2")
        document = self.document("T1")
        self.assertEqual((document["scripts"], document["packages"]), ([self.row("T1")], []))

    def since(self, time):
        return self.document("T", "--since", time)["scripts"]

    def test_since_before_the_start_of_a_run(self):
        self.script()
        self.assertEqual(self.since("2026-12-20T09:00:00Z"), [self.row()])

    def test_since_after_the_start_of_a_run(self):
        self.script()
        self.assertEqual(self.since("2026-12-20T11:00:00Z"), [])

    def test_since_in_the_same_second_as_the_start_of_a_run(self):
        self.script(started="2026-12-20T10:00:00.500000+00:00")
        self.assertEqual(self.since("2026-12-20T10:00:00Z"), [self.row()])
        self.assertEqual(self.since("2026-12-20T10:00:00.700Z"), [])

    def test_a_run_that_was_not_accepted(self):
        self.script(verdict=Verdict.INTERRUPTED)
        self.script()
        self.assertEqual(self.document()["scripts"], [self.row(runs=2, not_accepted=1)])

    def test_a_run_that_is_still_open(self):
        self.script(verdict=None)
        self.assertEqual(self.document()["scripts"], [])
        self.assertEqual(self.command()[1], "nothing to explain\n")

    def test_an_unknown_package(self):
        self.script()
        code, _, err = self.command("T", "nope")
        self.assertEqual(code, 2)
        self.assertIn("no package nope in the ledger", err)


if __name__ == "__main__":
    unittest.main()
