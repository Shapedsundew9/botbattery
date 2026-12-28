"""Tests for botbattery.report: the report of a phase whose records are written by hand."""

import json
import re
import unittest

from tests import test_harness_engine as engine_tests
from tests import test_harness_phase as phase_tests
from botbattery.recorder import Recorder
from botbattery.report import write_report
from botbattery.store import PhaseState, State, Store, Verdict
from botbattery.workspace import git

HOSTILE = "- x\n# Forged | `a` <script>[l](u) ~~s~~\u202e s3\u200bcret s3cret\x1b[31m"


def setUpModule():
    engine_tests.setUpModule()


class ReportTests(phase_tests.PhaseCase):
    def setUp(self):
        super().setUp()
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_x.py").write_text("x\n")
        (self.repo / "a.txt").write_text("changed\n")
        phase_tests.commit_all(self.repo, "work")
        self.commit = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.data.mkdir()
        self.store = Store.open(self.database)
        self.store.create_phase(
            "p", title="The phase", path=phase_tests.PHASE_PATH, base_commit=self.head,
            approval="phase", branch="botbattery/p", task_ids=list(phase_tests.NAMES),
        )
        self.records()

    def package(self, name):
        self.store.add_task(
            name, title=f"Package {name}", base_commit=self.head, contract="code",
            prompt="x", branch=f"botbattery/{name}", limits={}, phase="p",
        )

    def transcript(self, run_id, *events):
        with Recorder(self.data / "runs", run_id) as recorder:
            for kind, data in events:
                recorder.write(kind, data)

    def move(self, task, *states, **last):
        state = self.store.task(task).state
        for number, to_state in enumerate(states, 1):
            more = last if number == len(states) else {}
            reason = more.pop("reason", "r")
            self.store.transition(
                task, state, to_state, reason, repairs=1, model="m", **more
            )
            state = to_state

    def usage(self, run_id, turn, cost, complete=True):
        self.store.add_usage(
            run_id, turn=turn, input_tokens=1, output_tokens=2, cache_read=3,
            cache_write=4, model="m", cost=cost, complete=complete,
        )

    def last_run(self, task):
        return self.store.runs(task)[-1].id

    def review(self, coder, answer, findings, *events):
        run_id = self.store.start_review(coder, model="rev")
        self.usage(run_id, 1, 0.25)
        self.store.add_review(run_id, tree="t", answer=answer, findings=findings)
        self.store.end_review(run_id, Verdict.ACCEPTED, "answered", turns=1)
        self.transcript(run_id, *events)
        return run_id

    def records(self):
        check = {"name": "unit", "status": "failed", "seconds": 1.5}
        ended = ("review.end", {"verdict": "accepted"})
        self.package("one")
        # A run that failed before it was prompted: it costs nothing.
        self.move("one", State.PREPARING, State.READY, reason="the worker did not start")
        self.failed = self.store.runs("one")[0].id
        self.transcript(
            self.failed, ("state", {"to": "preparing"}), ("state", {"to": "ready"}),
            ("cleanup.failed", "x"),
        )
        # A repair after the checks, and one after a review that asks for changes.
        self.move("one", State.PREPARING, State.WORKING, State.CHECKING)
        self.coder = self.last_run("one")
        self.usage(self.coder, 1, 0.5)
        self.store.add_receipt(
            self.coder, tree="t", base=self.head, outcome="done", summary="s", files=[],
            contract_version="1", decisions=["first"],
        )
        self.move("one", State.WORKING, State.CHECKING, State.REVIEWING)
        finding = {"severity": "must_fix", "file": "a", "line": 1, "text": "t"}
        self.first = self.review(
            self.coder, "changes", [finding, finding | {"severity": "note"}], ended
        )
        self.move("one", State.WORKING, State.CHECKING, State.REVIEWING)
        self.store.add_receipt(
            self.coder, tree="t", base=self.head, outcome="done", summary="s", files=[],
            contract_version="1", decisions=[HOSTILE],
        )
        self.second = self.review(self.coder, "approve", [], ended)
        self.move("one", State.COMMITTING)
        self.move("one", State.ACCEPTED, commit=self.commit)
        self.transcript(
            self.coder, ("state", {"to": "preparing"}), ("check", check),
            ("check", check | {"name": HOSTILE}), ("state", {"to": "working"}),
            ("check", check | {"status": "passed"}), ("state", {"to": "accepted"}),
        )
        # A package that waits: unknown cost, counts that are not complete, a cut file.
        self.package("two")
        self.move("two", State.WAITING_QUOTA, reason="pause " + HOSTILE)
        self.move("two", State.READY)
        self.move("two", State.PREPARING, State.WORKING)
        self.waiting = self.last_run("two")
        self.usage(self.waiting, 1, 0.125)
        self.usage(self.waiting, 2, None, complete=False)
        self.move("two", State.WAITING_HUMAN, reason=HOSTILE)
        self.transcript(self.waiting, ("state", {"to": "working"}))
        with (self.data / "runs" / self.waiting / "transcript.jsonl").open("ab") as out:
            out.write(b'{"seq": 2')
        self.store.add_phase_checks(
            "p", self.commit,
            [{"name": "exit", "status": "failed", "exit_code": 1, "seconds": 2.0,
              "summary": HOSTILE}],
        )
        self.store.phase_transition(
            "p", PhaseState.RUNNING, PhaseState.WAITING_HUMAN, "package two: " + HOSTILE
        )

    def write(self):
        path = write_report(self.store, self.repo, self.data, "p", ["s3cret"])
        return path.with_suffix(".json").read_text(), path.read_text()

    def run_entry(self, task, run_id, *, turns=0, model="m", usage=1, cost=0.0,
                  known=None, complete=True, review=None, checks=None, problem=None):
        run = self.store.run(run_id)
        counts = [usage, 2 * usage, 3 * usage, 4 * usage]
        return {
            "id": run_id, "role": run.role, "model": model, "script": None, "verdict": run.verdict,
            "reason": run.reason.replace("s3cret", "[redacted]"), "turns": turns,
            "input_tokens": counts[0], "output_tokens": counts[1], "cache_read": counts[2],
            "cache_write": counts[3], "total_tokens": sum(counts), "complete": complete,
            "cost": cost, "known_cost": cost if known is None else known, "review": review,
            "checks": checks,
            "transcript": {
                "path": f".botbattery/runs/{run_id}/transcript.jsonl",
                "readable": problem is None, "reason": problem,
            },
        }

    def test_the_exact_json(self):
        def clean(text):
            return text.replace("s3cret", "[redacted]")

        def sums(usage, cost, known, complete=True):
            return {
                "tokens": {
                    "input_tokens": usage, "output_tokens": 2 * usage,
                    "cache_read": 3 * usage, "cache_write": 4 * usage, "total": 10 * usage,
                },
                "complete": complete, "cost": cost, "known_cost": known,
            }

        first = {"name": "unit", "status": "failed", "seconds": 1.5}
        events = self.store.events("two")
        phase = self.store.phase("p")
        (check,) = self.store.phase_checks("p")
        text, _ = self.write()
        self.assertEqual(json.loads(text), {
            "id": "p", "title": "The phase", "state": "waiting_human",
            "reason": clean("package two: " + HOSTILE), "base": self.head,
            "branch": "botbattery/p", "commit": None, "approval": "phase", "starts": 1,
            "continues": 0,
            "exit_checks": [{
                "round": 1, "commit": self.commit, "name": "exit", "status": "failed",
                "exit_code": 1, "seconds": 2.0, "summary": clean(HOSTILE),
                "output": ".botbattery/phases/p/exit-checks-1/check-1.log", "time": check.time,
            }],
            "quota_pauses": [{
                "package": "two", "from": events[0].time, "until": events[1].time,
                "reason": clean("pause " + HOSTILE),
            }],
            **sums(5, None, 1.125, complete=False),
            "packages": [
                {
                    "task": "one", "title": "Package one", "worker": None, "outcome": "accepted",
                    "reason": None, "base": self.head, "branch": "botbattery/one",
                    "commit": self.commit, "changed_tests": ["tests/test_x.py"],
                    "decisions": [clean(HOSTILE)], "message": {}, "ai_review": True,
                    "check_repairs": 1, "review_repairs": 1,
                    "open_findings": [], "saved_work": None,
                    **sums(3, 1.0, 1.0),
                    "runs": [
                        self.run_entry("one", self.failed, usage=0, checks=[]),
                        self.run_entry(
                            "one", self.coder, cost=0.5,
                            checks=[
                                [first, first | {"name": clean(HOSTILE)}],
                                [first | {"status": "passed"}],
                            ],
                        ),
                        self.run_entry(
                            "one", self.first, turns=1, model="rev", cost=0.25,
                            review={"answer": "changes",
                                    "findings": {"must_fix": 1, "note": 1}},
                        ),
                        self.run_entry(
                            "one", self.second, turns=1, model="rev", cost=0.25,
                            review={"answer": "approve", "findings": {}},
                        ),
                    ],
                },
                {
                    "task": "two", "title": "Package two", "worker": None, "outcome": "waiting_human",
                    "reason": clean(HOSTILE), "base": self.head, "branch": "botbattery/two",
                    "commit": None, "changed_tests": [], "decisions": [], "message": {}, "ai_review": True,
                    "check_repairs": 0,
                    "review_repairs": 0, "open_findings": [], "saved_work": None,
                    **sums(2, None, 0.125, complete=False),
                    "runs": [self.run_entry(
                        "two", self.waiting, usage=2, cost=None, known=0.125,
                        complete=False, checks=[], problem="1 unreadable lines",
                    )],
                },
                {
                    "task": "three", "title": "Package three", "worker": None, "outcome": "not started",
                    "reason": None, "base": None, "branch": None, "commit": None,
                    "changed_tests": [], "decisions": [], "message": {}, "ai_review": None,
                    "check_repairs": 0,
                    "review_repairs": 0, "open_findings": [], "saved_work": None,
                    **sums(0, 0.0, 0.0), "runs": [],
                },
            ],
        })
        self.assertEqual(phase.title, "The phase")

    def test_hostile_text_forms_no_structure_and_no_secret_is_written(self):
        text, markdown = self.write()
        self.assertNotIn("s3cret", text + markdown)
        self.assertNotIn("\u202e", markdown)
        self.assertNotIn("\x1b", markdown)
        self.assertEqual(
            [line for line in markdown.splitlines() if line.startswith("#")],
            ["# Phase p: waiting\\_human", "## Packages", "## Exit checks",
             "## Quota pauses", "## Package 1: one", "## Package 2: two",
             "## Package 3: three"],
        )
        self.assertNotRegex(markdown, r"(?<!\\)<|(?<!\\)\[l|(?<!\\)`")
        for block in re.findall(r"(?:^\|.*\n)+", markdown, re.MULTILINE):
            cells = {len(re.findall(r"(?<!\\)\|", line)) for line in block.splitlines()}
            self.assertEqual(len(cells), 1, block)
        self.assertIn("  - \\- x \\# Forged", markdown)
        self.assertIn("unknown (at least $1.1250)", markdown)

    def test_refused_work_shows_what_the_last_review_asked_for_and_how_to_see_it(self):
        self.move("two", State.READY, State.PREPARING, State.WORKING, State.CHECKING,
                  State.REVIEWING)
        self.waiting = self.last_run("two")
        finding = {"severity": "should_fix", "file": "a_b.py", "line": 7, "text": "old"}
        self.review(self.waiting, "changes", [finding])
        long = finding | {"text": "s3cret <b>" + "x" * 900 + " end"}
        self.review(self.waiting, "changes", [long, finding | {"line": None, "text": HOSTILE}])
        self.move("two", State.WAITING_HUMAN, reason="refused")
        ref = f"refs/harness/rejected/{self.waiting}"
        git(self.repo, "update-ref", ref, self.commit)
        text, markdown = self.write()
        one, two, three = json.loads(text)["packages"]
        self.assertEqual([len(p["open_findings"]) for p in (one, two, three)], [0, 2, 0])
        self.assertEqual([p["saved_work"] for p in (one, two, three)], [None, ref, None])
        self.assertIn(
            "- The last review asked for:\n"
            f"  - should\\_fix, a\\_b.py:7: [redacted] \\<b\\>{'x' * 900} end\n"
            "  - should\\_fix, a\\_b.py: ".replace("[redacted]", "\\[redacted\\]"),
            markdown,
        )
        self.assertIn(f"- See the saved work with `git show {ref}`\n", markdown)
        self.assertNotIn("s3cret", text + markdown)
        self.assertNotIn(": old", markdown)
        self.assertEqual(sum(line.startswith("#") for line in markdown.splitlines()), 7)

    def test_an_exit_check_that_did_not_pass_shows_why_and_where(self):
        passed = {"name": "a", "status": "passed", "exit_code": 0, "seconds": 1.0,
                  "summary": "all fine"}
        failed = passed | {"name": "b", "status": "error", "summary": "no\nimage"}
        self.store.add_phase_checks("p", self.commit, [passed, failed])
        text, markdown = self.write()
        self.assertEqual(
            [check["output"] for check in json.loads(text)["exit_checks"]],
            [f".botbattery/phases/p/exit-checks-{where}.log"
             for where in ("1/check-1", "2/check-1", "2/check-2")],
        )
        self.assertIn("  - Summary: no image\n", markdown)
        self.assertIn("  - Output: .botbattery/phases/p/exit-checks-2/check-2.log\n", markdown)
        self.assertNotIn("all fine", markdown)

    def receipt(self, message):
        self.store.add_receipt(
            self.coder, tree="t", base=self.head, outcome="done", summary="s", files=[],
            contract_version="1", message=message,
        )

    def contract_at_head(self, content):
        """Move the base of the task "one" to a commit with this contract."""
        (self.repo / ".harness" / "contracts" / "code.toml").write_text(content)
        phase_tests.commit_all(self.repo, "contract")
        base = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.store._write("UPDATE tasks SET base_commit = ? WHERE id = 'one'", base)

    def one(self):
        text, markdown = self.write()
        section = markdown.split("## Package 1: one")[1].split("## Package 2")[0]
        return json.loads(text)["packages"][0], section

    def test_a_message_with_a_text_a_list_a_number_and_markdown(self):
        message = {"note": "# *x*\ny", "sources": ["ä", "[b]"], "duration_ms": 1.5}
        self.receipt(message)
        package, section = self.one()
        self.assertEqual(package["message"], message)
        self.assertIn(
            "- Message:\n"
            "  - note: \\# \\*x\\* y\n"
            '  - sources: \\["ä", "\\[b\\]"\\]\n'
            "  - duration\\_ms: 1\\.5\n",
            section,
        )

    def test_no_message(self):
        package, section = self.one()
        self.assertEqual(package["message"], {})
        self.assertNotIn("- Message", section)
        self.assertNotIn("- AI review", section)

    def test_no_ai_review(self):
        self.contract_at_head("ai_review = false\n" + engine_tests.CONTRACT)
        package, section = self.one()
        self.assertIs(package["ai_review"], False)
        self.assertIn("- AI review: none, as the contract says\n", section)

    def test_a_contract_that_cannot_be_read(self):
        self.contract_at_head("nonsense")
        package, section = self.one()
        self.assertIsNone(package["ai_review"])
        self.assertNotIn("- AI review", section)

    def test_a_package_that_has_not_started(self):
        three = json.loads(self.write()[0])["packages"][2]
        self.assertEqual((three["message"], three["ai_review"]), ({}, None))

    def test_writing_it_again_gives_the_same_files(self):
        self.assertEqual(self.write(), self.write())
        self.assertEqual(
            sorted(path.name for path in (self.data / "phases" / "p").iterdir()),
            ["report.json", "report.md"],
        )

    def test_long_texts_are_cut_and_line_starts_are_escaped(self):
        for text, shown in (("1. a", "1\\. a"), ("+ a", "\\+ a"), ("x" * 600, "x" * 500 + "...")):
            with self.subTest(text[:5]):
                self.setUp()
                self.store.add_receipt(
                    self.coder, tree="t", base=self.head, outcome="done", summary="s",
                    files=[], contract_version="1", decisions=[text],
                )
                self.assertIn(f"  - {shown}\n", self.write()[1])

    def test_why_a_transcript_cannot_be_read_to_its_end(self):
        path = self.data / "runs" / self.coder / "transcript.jsonl"
        lines = path.read_bytes().splitlines(keepends=True)
        cases = {
            "the file is missing": None,
            "events are missing": lines[:1] + lines[2:],
            "does not end with": lines[:-1],
        }
        for reason, content in cases.items():
            with self.subTest(reason):
                path.unlink(missing_ok=True)
                if content is not None:
                    path.write_bytes(b"".join(content))
                run = json.loads(self.write()[0])["packages"][0]["runs"][1]
                self.assertFalse(run["transcript"]["readable"])
                self.assertIn(reason, run["transcript"]["reason"])
        path.write_bytes(b"".join(lines))
        with Recorder(self.data / "runs", self.coder) as recorder:
            recorder.write("transcript.full", "x")
        run = json.loads(self.write()[0])["packages"][0]["runs"][1]
        self.assertIn("it was full", run["transcript"]["reason"])


class ScriptReportTests(phase_tests.PhaseCase):
    """One package is a script's, another may be an agent's; the third has not started."""

    write = ReportTests.write
    move = ReportTests.move
    usage = ReportTests.usage

    def setUp(self):
        super().setUp()
        self.data.mkdir()
        self.store = Store.open(self.database)
        self.store.create_phase(
            "p", title="The phase", path=phase_tests.PHASE_PATH, base_commit=self.head,
            approval="phase", branch="botbattery/p", task_ids=list(phase_tests.NAMES),
        )

    def run_of(self, name, script=None, cost=None, review=None, worker=None):
        self.store.add_task(
            name, title=name, base_commit=self.head, contract="code", prompt="x",
            branch=f"botbattery/{name}", limits={}, phase="p", worker=worker,
        )
        run_id = self.store.start_run(name, script=script)
        self.move(name, State.WORKING, State.CHECKING)
        if cost is not None:
            self.usage(run_id, 1, cost)
        if review is not None:
            self.move(name, State.REVIEWING)
            review_id = self.store.start_review(run_id, model="rev")
            self.usage(review_id, 1, review)
            self.store.end_review(review_id, Verdict.ACCEPTED, "answered", turns=1)
        return run_id

    def both(self):
        text, markdown = self.write()
        return json.loads(text), markdown

    def assert_none(self, sums):
        self.assertEqual(
            [sums[key] for key in ("tokens", "complete", "cost", "known_cost")], [None] * 4
        )

    def test_a_package_done_by_a_script_alone(self):
        self.run_of("one", "s.py", worker="measure")
        report, markdown = self.both()
        package = report["packages"][0]
        self.assert_none(package)
        self.assert_none(report)
        self.assertEqual(package["worker"], "measure")
        (run,) = package["runs"]
        self.assertEqual(run["script"], "s.py")
        for key in ("input_tokens", "output_tokens", "cache_read", "cache_write",
                    "total_tokens", "complete", "cost", "known_cost"):
            self.assertIsNone(run[key], key)
        self.assertIn("- Tokens: none\n- Cost: none\n", markdown)
        self.assertIn("| none | none |\n", markdown)
        self.assertIn("- Outcome: checking\n- Worker: measure\n", markdown)
        self.assertIn("| script s.py | open | 0 | none | none | none | none | none | none |",
                      markdown)

    def test_a_script_with_a_reviewer_that_has_a_model(self):
        self.run_of("one", "s.py", review=0.25)
        report, markdown = self.both()
        for sums in (report, report["packages"][0]):
            self.assertEqual((sums["tokens"]["total"], sums["cost"], sums["known_cost"]),
                             (10, 0.25, 0.25))
        self.assertIn("- Tokens: 10\n- Cost: $0.2500\n", markdown)
        self.assertIn("| script s.py |", markdown)
        self.assertIn("| rev |", markdown)

    def test_a_phase_of_a_scripts_package_and_an_agents(self):
        self.run_of("one", "s.py")
        self.run_of("two", cost=0.5)
        report, markdown = self.both()
        self.assert_none(report["packages"][0])
        self.assertEqual((report["tokens"]["total"], report["cost"], report["complete"]),
                         (10, 0.5, True))
        self.assertIn("| none | none |\n", markdown)
        self.assertIn("| 10 | $0.5000 |\n", markdown)

    def test_an_old_run_without_model_and_script_is_unknown_and_counts(self):
        self.run_of("one", cost=0.5)
        report, markdown = self.both()
        self.assertEqual((report["tokens"]["total"], report["cost"]), (10, 0.5))
        self.assertIsNone(report["packages"][0]["runs"][0]["script"])
        self.assertIn("| unknown | open |", markdown)
        self.assertIn("- Tokens: 10\n- Cost: $0.5000\n", markdown)

    def test_a_package_that_has_not_started_has_zeros(self):
        report, markdown = self.both()
        package = report["packages"][0]
        self.assertEqual(
            (package["tokens"]["total"], package["cost"], package["worker"]), (0, 0.0, None)
        )
        self.assertIn("- Tokens: 0\n- Cost: $0.0000\n", markdown)
        self.assertNotIn("- Worker", markdown)

    def test_a_script_whose_path_has_markdown(self):
        self.run_of("one", "a|b_*c*.py", worker="my_worker")
        report, markdown = self.both()
        self.assertEqual(report["packages"][0]["runs"][0]["script"], "a|b_*c*.py")
        self.assertIn("| script a\\|b\\_\\*c\\*.py |", markdown)
        self.assertIn("- Worker: my\\_worker\n", markdown)


if __name__ == "__main__":
    unittest.main()
