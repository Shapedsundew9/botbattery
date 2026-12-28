"""Tests for botbattery.gate, on real temporary repositories."""

import json
import os
import re
import tempfile
import unittest
from types import SimpleNamespace
from dataclasses import asdict
from pathlib import Path
from unittest import mock

from botbattery import workspace as workspace_module
from botbattery.checks import CheckResult, CheckStatus
from botbattery.contract import Contract
from botbattery.gate import (
    Accepted,
    Problem,
    ProblemKind,
    Refused,
    repair_prompt,
    submit,
    submit_schema,
    verify,
)
from botbattery.store import Role, Store
from botbattery.workspace import Workspace, WorkspaceError

IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
CONTRACT = Contract.model_validate({
    "version": 1,
    "limits": {"minutes": 1, "turns": 1, "tokens": 1},
    "checks": [{"name": "unit", "command": ["true"], "timeout_seconds": 1}],
    "protected": ["locked/**"],
})


def git(folder, *args):
    return workspace_module.git(folder, *args).decode()


class GateCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        repo = self.root / "repo"
        (repo / "locked").mkdir(parents=True)
        (repo / ".gitignore").write_text("*.log\nbuild/\n")
        (repo / "a.txt").write_text("a\n")
        (repo / "locked" / "key").write_text("k\n")
        git(repo, "init", "--quiet", "--initial-branch=main")
        git(repo, "add", "-A")
        git(repo, *IDENTITY, "commit", "--quiet", "-m", "c")
        head = git(repo, "rev-parse", "HEAD").strip()
        self.ws = Workspace.create(repo, self.root / "data", "run-1", head)

    def write(self, name, content="new\n"):
        path = self.ws.clone / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def arguments(self, files=("a.txt",), **changes):
        values = {
            "outcome": "done", "summary": "did it", "files_changed": list(files),
            "contract_version": 1,
        }
        return values | changes

    def submit(self, arguments):
        return submit(arguments, self.ws, CONTRACT)

    def refusal(self, arguments):
        result = self.submit(arguments)
        self.assertIsInstance(result, Refused)
        text = "\n".join(result.violations)
        self.assertNotIn(str(self.root), text)
        return text


class SettingsFileTests(GateCase):
    def test_planted_settings_are_refused_whatever_the_contract_says(self):
        for name in (".claude/settings.json", ".Claude/Settings.Local.json", ".MCP.json",
                     ".claude/settings.d.json/x", ".Claude/notes.md"):
            with self.subTest(name):
                self.write(name, "{}")
                self.assertIn("protected", self.refusal(self.arguments(files=[name])))
                problems = verify(None, self.ws, CONTRACT)
                self.assertIn(ProblemKind.PROTECTED, [problem.kind for problem in problems])
                (self.ws.clone / name).unlink()

    def test_other_claude_files_may_be_added(self):
        self.write(".claude/notes.md")
        result = self.submit(self.arguments(files=[".claude/notes.md"]))
        self.assertIsInstance(result, Accepted)


class ChangedSettingsTests(unittest.TestCase):
    def test_a_changed_withheld_file_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp).resolve() / "repo"
            (repo / ".claude").mkdir(parents=True)
            (repo / ".claude" / "settings.json").write_text("{}\n")
            git(repo, "init", "--quiet", "--initial-branch=main")
            git(repo, "add", "-A", "-f")
            git(repo, *IDENTITY, "commit", "--quiet", "-m", "c")
            head = git(repo, "rev-parse", "HEAD").strip()
            work = Workspace.create(repo, Path(temp).resolve() / "data", "run-1", head)
            (work.clone / ".claude").mkdir()
            (work.clone / ".claude" / "settings.json").write_text('{"hooks": {}}\n')
            arguments = {
                "outcome": "done", "summary": "s", "contract_version": 1,
                "files_changed": [".claude/settings.json"],
            }
            result = submit(arguments, work, CONTRACT)
            self.assertIsInstance(result, Refused)
            self.assertIn("protected", result.violations[0])


class SubmitTests(GateCase):
    def test_done_work_is_accepted_with_a_receipt(self):
        self.write("a.txt")
        self.write("b.txt")
        result = self.submit(self.arguments(["b.txt", "a.txt"]))
        self.assertEqual(result, Accepted(
            contract_version="1", outcome="done", summary="did it",
            files=["a.txt", "b.txt"], tree=self.ws.tree(), base=self.ws.base,
        ))

    def test_the_receipt_fits_the_store(self):
        self.write("a.txt")
        accepted = self.submit(self.arguments())
        with Store.open(self.root / "store.db") as store:
            store.add_task(
                "t", title="title", base_commit=self.ws.base, contract="c", prompt="p",
                branch="b", limits=CONTRACT.limits.model_dump(),
            )
            run = store.start_run("t")
            store.add_receipt(run, **asdict(accepted))
            self.assertEqual(verify(store.latest_receipt(run), self.ws, CONTRACT), [])

    def test_done_needs_a_change(self):
        self.assertIn("nothing changed", self.refusal(self.arguments([])))

    def test_blocked_needs_no_change_and_allows_one(self):
        blocked = {"outcome": "blocked", "summary": "the test is wrong"}
        self.assertIsInstance(self.submit(self.arguments([], **blocked)), Accepted)
        self.write("locked/key")
        self.assertIsInstance(self.submit(self.arguments(["locked/key"], **blocked)), Accepted)
        self.assertIn("lacks changed files", self.refusal(self.arguments([], **blocked)))

    def test_blocked_needs_a_reason(self):
        text = self.refusal(self.arguments([], outcome="blocked", summary="  "))
        self.assertIn("summary", text)

    def test_done_may_not_change_protected_files(self):
        for name in ("locked/key", ".harness/contracts/x.toml"):
            self.write(name)
        text = self.refusal(self.arguments(["locked/key", ".harness/contracts/x.toml"]))
        self.assertIn("protected files were changed", text)
        self.assertIn("locked/key", text)
        self.assertIn(".harness/contracts/x.toml", text)

    def test_the_list_must_match_the_judge(self):
        self.write("a.txt")
        self.write("b.txt")
        self.assertIn("lacks changed files: 'b.txt'", self.refusal(self.arguments()))
        text = self.refusal(self.arguments(["a.txt", "b.txt", "c.txt", "./a.txt"]))
        self.assertIn("did not change: './a.txt', 'c.txt'", text)
        self.assertIn("twice", self.refusal(self.arguments(["a.txt", "b.txt", "a.txt"])))

    def test_an_ignored_file_gets_its_own_message(self):
        self.write("a.txt")
        self.write("x.log")
        self.write("build/out.bin")
        text = self.refusal(self.arguments(["a.txt", "x.log", "build/out.bin"]))
        self.assertIn("is ignored by Git, so it does not count", text)
        self.assertIn("x.log", text)
        self.assertIn("build/out.bin", text)
        self.assertNotIn("did not change", text)

    def test_at_most_20_paths_are_listed(self):
        for number in range(30):
            self.write(f"f{number:02}")
        text = self.refusal(self.arguments([]))
        self.assertIn("'f19'", text)
        self.assertNotIn("'f20'", text)
        self.assertIn("and 10 more", text)

    def test_arguments_of_a_wrong_shape(self):
        for arguments in (None, [], ["done"], 5, "done", True):
            with self.subTest(arguments=arguments):
                self.assertIn("must be an object", self.refusal(arguments))

    def test_wrong_fields(self):
        self.write("a.txt")
        deep = json.loads("[" * 500 + "]" * 500)
        for field, value, expected in (
            ("outcome", "finished", "outcome must be"),
            ("outcome", ["done"], "outcome must be"),
            ("outcome", None, "outcome must be"),
            ("summary", 5, "summary must be"),
            ("summary", deep, "summary must be"),
            ("summary", "x" * 4001, "over 4000"),
            ("summary", "x" * 1_000_000, "over 4000"),
            ("files_changed", "a.txt", "list of paths"),
            ("files_changed", [1], "list of paths"),
            ("files_changed", [["a.txt"]], "list of paths"),
            ("files_changed", {"a.txt": 1}, "list of paths"),
            ("files_changed", ["a.txt"] * 100_001, "list of paths"),
            ("contract_version", 2, "contract_version"),
            ("contract_version", "1", "contract_version"),
            ("contract_version", True, "contract_version"),
            ("contract_version", 1.0, "contract_version"),
            ("extra", 1, "unknown fields, leave them out: 'extra'"),
        ):
            with self.subTest(field=field, value=repr(value)[:40]):
                self.assertIn(expected, self.refusal(self.arguments(**{field: value})))
        self.assertIsInstance(self.submit(self.arguments(summary="x" * 4000)), Accepted)

    def test_missing_fields(self):
        text = self.refusal({})
        for field in ("outcome", "summary", "files_changed", "contract_version"):
            self.assertIn(field, text)

    def test_huge_unknown_fields_give_a_short_message(self):
        arguments = {f"{number}" + "x" * 10_000: 1 for number in range(100)}
        self.assertLess(len(self.refusal(arguments)), 10_000)

    def test_an_unreadable_workspace_is_a_violation_without_our_paths(self):
        (self.ws.clone / "sub" / ".git").mkdir(parents=True)
        text = self.refusal(self.arguments())
        self.assertIn("nested Git repository: 'sub/.git'", text)

    def test_a_git_failure_is_not_passed_on(self):
        error = WorkspaceError(f"git --git-dir={self.ws.judge} add failed: {self.ws.clone}/x")
        with mock.patch.object(Workspace, "tree", side_effect=error):
            text = self.refusal(self.arguments())
        self.assertIn("Git could not read it", text)
        error = WorkspaceError("git add -A failed: fatal: odd")
        with mock.patch.object(Workspace, "tree", side_effect=error):
            self.assertNotIn("add -A", self.refusal(self.arguments()))

    def test_another_path_of_ours_is_not_passed_on(self):
        error = WorkspaceError(f"cannot read '{self.ws.judge}/x'")
        with mock.patch.object(Workspace, "tree", side_effect=error):
            self.assertIn("Git could not read it", self.refusal(self.arguments()))


class VerifyTests(GateCase):
    def receipt(self):
        self.write("a.txt")
        result = self.submit(self.arguments())
        self.assertIsInstance(result, Accepted)
        return result

    def kinds(self, receipt):
        problems = verify(receipt, self.ws, CONTRACT)
        self.assertNotIn(str(self.root), "".join(problem.text for problem in problems))
        return [problem.kind for problem in problems]

    def test_unchanged_after_the_receipt_is_fine(self):
        self.assertEqual(self.kinds(self.receipt()), [])

    def test_a_missing_receipt(self):
        self.write("a.txt")
        self.assertEqual(self.kinds(None), [ProblemKind.NO_RECEIPT])

    def test_a_stale_receipt(self):
        receipt = self.receipt()
        self.write("a.txt", "later\n")
        self.assertEqual(self.kinds(receipt), [ProblemKind.STALE])

    def test_nothing_changed(self):
        receipt = self.receipt()
        self.write("a.txt", "a\n")
        self.assertEqual(self.kinds(receipt), [ProblemKind.STALE, ProblemKind.UNCHANGED])

    def test_protected_files_are_found_whatever_the_receipt_says(self):
        self.write("locked/key")
        forged = Accepted("1", "blocked", "", [], self.ws.tree(), "0" * 40)
        self.assertEqual(self.kinds(forged), [ProblemKind.PROTECTED])

    def test_an_unreadable_workspace(self):
        receipt = self.receipt()
        os.mkfifo(self.ws.clone / "pipe")
        self.assertEqual(self.kinds(receipt), [ProblemKind.UNREADABLE])
        self.assertEqual(self.kinds(None), [ProblemKind.NO_RECEIPT, ProblemKind.UNREADABLE])


class WithoutFilesTests(GateCase):
    CONTRACT = CONTRACT.model_copy(update={"files_must_change": False})

    def submit(self, arguments):
        return submit(arguments, self.ws, self.CONTRACT)

    def receipt(self):
        result = self.submit(self.arguments(files=[]))
        self.assertIsInstance(result, Accepted)
        return result

    def kinds(self, receipt):
        return [problem.kind for problem in verify(receipt, self.ws, self.CONTRACT)]

    def test_nothing_changed(self):
        receipt = self.receipt()
        self.assertEqual(receipt.files, [])
        self.assertEqual(self.kinds(receipt), [])

    def test_a_changed_file_that_is_not_named(self):
        self.write("a.txt")
        self.assertIn("lacks changed files", self.refusal(self.arguments(files=[])))

    def test_a_named_file_that_did_not_change(self):
        self.assertIn("did not change", self.refusal(self.arguments()))

    def test_a_protected_file(self):
        self.write("locked/key")
        self.assertIn("protected", self.refusal(self.arguments(files=["locked/key"])))
        self.assertIn(ProblemKind.PROTECTED, self.kinds(None))

    def test_a_stale_tree(self):
        receipt = self.receipt()
        self.write("a.txt", "later\n")
        self.assertEqual(self.kinds(receipt), [ProblemKind.STALE])

    def test_no_receipt(self):
        self.assertEqual(self.kinds(None), [ProblemKind.NO_RECEIPT])

    def test_nothing_changed_with_the_default(self):
        self.assertIn(
            "nothing changed",
            "\n".join(submit(self.arguments(files=[]), self.ws, CONTRACT).violations),
        )
        problems = verify(self.receipt(), self.ws, CONTRACT)
        self.assertEqual([p.kind for p in problems], [ProblemKind.UNCHANGED])


def result(name, status, summary="boom"):
    return CheckResult(name, status, 1, 1.0, summary, Path("/nowhere"))


class RepairPromptTests(unittest.TestCase):
    def test_problems_and_failing_checks_in_a_delimited_block(self):
        prompt = repair_prompt(
            [Problem(ProblemKind.STALE, "files changed")],
            [
                result("unit", CheckStatus.FAILED, "AssertionError: 1 != 2"),
                result("slow", CheckStatus.TIMED_OUT, "late"),
                result("good", CheckStatus.PASSED, "hidden-pass"),
                result("docker", CheckStatus.ERROR, "hidden-error"),
            ],
        )
        self.assertIn("- files changed", prompt)
        mark = re.search(r"^<(check-output-[0-9a-f]{16})>$", prompt, re.MULTILINE)[1]
        block = prompt.split(f"\n<{mark}>\n")[1].split(f"\n</{mark}>")[0]
        for text in ("'unit' failed", "AssertionError: 1 != 2", "'slow' timed out", "late"):
            self.assertIn(text, block)
        self.assertNotIn("hidden", prompt)
        self.assertNotIn("docker", prompt)

    def test_the_mark_differs_each_time(self):
        checks = [result("unit", CheckStatus.FAILED)]
        self.assertNotEqual(repair_prompt([], checks), repair_prompt([], checks))

    def test_the_prompt_stays_short(self):
        checks = [result(f"c{n}", CheckStatus.FAILED, "x" * 4000 + "END") for n in range(50)]
        prompt = repair_prompt([], checks)
        self.assertLess(len(prompt), 10_000)
        self.assertIn("END", prompt)
        self.assertIn("'c19'", prompt)

    def test_no_block_without_failing_checks(self):
        self.assertNotIn("check-output", repair_prompt([], [result("a", CheckStatus.PASSED)]))


class DecisionTests(unittest.TestCase):
    def test_bad_decisions_are_violations(self):
        for bad in ("x", [""], ["  "], [1], ["x" * 501], ["x"] * 21, None):
            with self.subTest(bad=str(bad)[:20]):
                result = submit({"decisions": bad}, _NoFiles(), _CONTRACT)
                self.assertIn("decisions must be", " ".join(result.violations))

    def test_good_ones_and_none_are_no_violation(self):
        for good in ({}, {"decisions": []}, {"decisions": ["x" * 500] * 20}):
            with self.subTest(good=len(str(good))):
                result = submit(good, _NoFiles(), _CONTRACT)
                self.assertNotIn("decisions", " ".join(result.violations))


class _NoFiles:
    """A workspace in which nothing changed."""

    def tree(self):
        return "t"

    def changed_files(self, tree):
        return []


_CONTRACT = SimpleNamespace(version=1, protected=[], message={})


class SchemaTests(unittest.TestCase):
    def test_the_schema_requires_exactly_the_four_fields(self):
        tool = submit_schema()
        schema = tool["inputSchema"]
        fields = ["outcome", "summary", "files_changed", "contract_version"]
        self.assertEqual(tool["name"], "submit")
        self.assertTrue(tool["description"])
        self.assertEqual(list(schema["properties"]), [*fields, "decisions"])
        self.assertEqual(schema["required"], fields)
        self.assertFalse(schema["additionalProperties"])
        json.dumps(tool)


def with_message(**fields):
    return Contract.model_validate(CONTRACT.model_dump() | {"message": fields})


EXAMPLE = with_message(
    duration_ms={"type": "number", "description": "How long the slowest query took."},
    sources={
        "type": "texts", "description": "Where each figure comes from.", "required": False,
        "pattern": "https://.+", "max_length": 300, "max_items": 10,
    },
)
PLAIN_SCHEMA = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string", "enum": ["done", "blocked"]},
        "summary": {
            "type": "string", "minLength": 1, "maxLength": 4000,
            "description": "What you did, or why you are blocked.",
        },
        "files_changed": {
            "type": "array", "items": {"type": "string"},
            "description": (
                "Every file you added, changed or deleted, as paths from the repository "
                "root. A rename is two paths."
            ),
        },
        "contract_version": {
            "type": "integer",
            "description": "The `version` of the contract of your task.",
        },
        "decisions": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 500},
            "maxItems": 20,
            "description": "Choices the task did not settle, each with its reason.",
        },
    },
    "required": ["outcome", "summary", "files_changed", "contract_version"],
    "additionalProperties": False,
}


class MessageTests(GateCase):
    def test_the_schema_without_a_message_is_as_before(self):
        self.assertEqual(submit_schema()["inputSchema"], PLAIN_SCHEMA)
        self.assertEqual(submit_schema(message=CONTRACT.message), submit_schema())

    def test_the_schema_of_the_example(self):
        message = {
            "type": "object",
            "properties": {
                "duration_ms": {
                    "type": "number", "description": "How long the slowest query took.",
                },
                "sources": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 300},
                    "maxItems": 10,
                    "description": (
                        "Where each figure comes from. Each whole text must match this "
                        "Python regular expression: https://.+"
                    ),
                },
            },
            "required": ["duration_ms"],
            "additionalProperties": False,
            "description": "For the project. It is needed when the outcome is `done`.",
        }
        self.assertEqual(
            submit_schema(message=EXAMPLE.message)["inputSchema"],
            PLAIN_SCHEMA | {"properties": PLAIN_SCHEMA["properties"] | {"message": message}},
        )
        self.assertEqual(
            submit_schema(Role.REVIEWER, EXAMPLE.message), submit_schema(Role.REVIEWER)
        )

    def test_without_fields_a_message_is_an_unknown_field(self):
        self.write("a.txt")
        for value in ({}, None):
            self.assertEqual(
                self.submit(self.arguments(message=value)),
                Refused(["unknown fields, leave them out: 'message'"]),
            )
        self.assertEqual(self.submit(self.arguments()).message, {})

    def test_a_wrong_message_and_wrong_files_are_named_at_once(self):
        self.write("a.txt")
        arguments = self.arguments(files=(), message={"duration_ms": True})
        self.assertEqual(submit(arguments, self.ws, EXAMPLE), Refused([
            "message.duration_ms must be a finite number; an integer may be at most 2**53 "
            "in size",
            "files_changed lacks changed files: 'a.txt'; add them",
        ]))

    def test_the_accepted_message_and_a_blocked_one_without(self):
        self.write("a.txt")
        message = {"sources": ["https://a"], "duration_ms": 2}
        result = submit(self.arguments(message=message), self.ws, EXAMPLE)
        self.assertEqual(list(result.message.items()),
                         [("duration_ms", 2), ("sources", ["https://a"])])
        for changes in ({}, {"message": None}):
            result = submit(
                self.arguments(outcome="blocked", **changes), self.ws, EXAMPLE
            )
            self.assertEqual(result.message, {})


if __name__ == "__main__":
    unittest.main()
