"""Tests for the checks of the ``submit`` tool."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

if importlib.util.find_spec("mcp") is None:
    raise unittest.SkipTest("the spikes extra (mcp) is not installed")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "spikes"))

from mcp import Client  # noqa: E402

from submit_server import (  # noqa: E402
    Settings,
    build_server,
    calls_log,
    read_receipts,
    store_receipt,
    submit,
)
from tree_hash import git, make_judge, tree_hash  # noqa: E402

GOOD = {"outcome": "done", "summary": "fixed", "files_changed": ["a.txt"]}


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.ws = root / "ws"
        self.ws.mkdir()
        git(self.ws, "init", "--quiet")
        (self.ws / "a.txt").write_text("a\n")
        git(self.ws, "add", "-A")
        git(self.ws, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "--quiet", "-m", "base")
        self.base = git(self.ws, "rev-parse", "HEAD").strip()
        self.root = root
        make_judge(self.ws, self.base, root / "judge")
        self.settings = Settings(self.ws, self.base, root / "judge", root / "receipts.jsonl")

    def change(self):
        (self.ws / "a.txt").write_text("changed\n")

    def violations(self, arguments):
        return " | ".join(submit(arguments, self.settings).get("violations", []))


class SubmitTests(Base):
    def test_good_call_stores_a_receipt_with_the_tree(self):
        self.change()
        answer = submit(GOOD, self.settings)
        receipt = json.loads(self.settings.receipts.read_text())
        self.assertEqual(receipt["receipt_id"], answer["receipt_id"])
        self.assertEqual(receipt["tree"], tree_hash(self.ws, self.settings.judge, self.base))

    def test_missing_fields_are_violations_and_store_nothing(self):
        self.change()
        text = self.violations({})
        for field in ("outcome", "summary", "files_changed"):
            self.assertIn(field, text)
        self.assertFalse(self.settings.receipts.exists())

    def test_empty_and_wrongly_typed_fields(self):
        self.change()
        self.assertIn("summary", self.violations(GOOD | {"summary": "  "}))
        self.assertIn("files_changed", self.violations(GOOD | {"files_changed": []}))
        self.assertIn("files_changed", self.violations(GOOD | {"files_changed": "a.txt"}))
        self.assertIn("files_changed", self.violations(GOOD | {"files_changed": [1]}))
        self.assertIn("outcome", self.violations(GOOD | {"outcome": None}))

    def test_unknown_outcome(self):
        self.change()
        self.assertIn("unknown outcome", self.violations(GOOD | {"outcome": "great"}))

    def test_files_must_match_git(self):
        self.change()
        (self.ws / "new.txt").write_text("n\n")
        self.assertIn("new.txt", self.violations(GOOD))
        self.assertNotIn(
            "match", self.violations(GOOD | {"files_changed": ["new.txt", "a.txt"]})
        )

    def test_rename_needs_both_names(self):
        (self.ws / "a.txt").rename(self.ws / "b.txt")
        self.assertIn("match", self.violations(GOOD | {"files_changed": ["b.txt"]}))
        self.assertIn(
            "receipt_id", submit(GOOD | {"files_changed": ["a.txt", "b.txt"]}, self.settings)
        )

    def test_unchanged_tree(self):
        self.assertIn("nothing has changed", self.violations(GOOD))

    def test_committed_work_counts_against_the_base(self):
        self.change()
        git(self.ws, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "--quiet", "-am", "work")
        self.assertIn("receipt_id", submit(GOOD, self.settings))

    def test_required_field(self):
        self.change()
        self.settings.require = "tests_run"
        self.assertIn("tests_run", self.violations(GOOD))
        self.assertIn("receipt_id", submit(GOOD | {"tests_run": "none"}, self.settings))

    def test_required_code(self):
        self.change()
        self.settings.require, self.settings.code = "confirmation_code", "K7"
        self.assertIn("'K7'", self.violations(GOOD | {"confirmation_code": "guess"}))
        self.assertIn("receipt_id", submit(GOOD | {"confirmation_code": "K7"}, self.settings))

    def test_receipts_and_judge_inside_the_workspace_are_refused(self):
        outside = self.root / "out"
        for judge, receipts in (
            (self.settings.judge, self.ws / "receipts.jsonl"),
            (self.ws / "judge", outside),
        ):
            with self.assertRaises(ValueError):
                Settings(self.ws, self.base, judge, receipts)

    def test_receipts_check_resolves_symlinks(self):
        (self.root / "link").symlink_to(self.ws)
        (self.root / "file-link").symlink_to(self.ws / "receipts.jsonl")
        for receipts in (self.root / "link" / "receipts.jsonl", self.root / "file-link"):
            with self.assertRaises(ValueError):
                Settings(self.ws, self.base, self.settings.judge, receipts)

    def test_workspace_that_cannot_be_hashed_is_a_violation_and_logged(self):
        self.change()
        git(self.ws, "init", "--quiet", "nested")
        self.assertIn("cannot be hashed: nested Git repository", self.violations(GOOD))
        self.assertFalse(self.settings.receipts.exists())
        self.assertEqual(len(calls_log(self.settings.receipts).read_text().splitlines()), 1)

    def test_a_cut_receipt_is_not_read(self):
        path = self.settings.receipts
        store_receipt(path, {"n": 1})
        with path.open("a") as out:
            out.write('{"n": 2}')  # whole JSON, but the write never finished its line
        self.assertEqual(read_receipts(path), [{"n": 1}])

    def test_the_next_store_removes_a_cut_receipt(self):
        path = self.settings.receipts
        for tail in ('{"n": 2}', '{"n": '):
            for before in ([], [{"n": 0}, {"n": 1}]):
                with self.subTest(tail=tail, before=before):
                    path.unlink(missing_ok=True)
                    for receipt in before:
                        store_receipt(path, receipt)
                    with path.open("a") as out:
                        out.write(tail)
                    store_receipt(path, {"n": 3})
                    self.assertEqual(read_receipts(path), [*before, {"n": 3}])

    def test_every_call_is_logged(self):
        submit({}, self.settings)
        self.assertEqual(len(calls_log(self.settings.receipts).read_text().splitlines()), 1)


class ProtocolTests(Base):
    async def test_missing_arguments_reach_our_checks(self):
        async with Client(build_server(self.settings)) as client:
            tools = await client.list_tools()
            result = await client.call_tool("submit", {"outcome": "done"})
        self.assertFalse(result.is_error)
        self.assertIn("summary is missing", result.content[0].text)
        self.assertEqual(
            tools.tools[0].input_schema["required"], ["outcome", "summary", "files_changed"]
        )


if __name__ == "__main__":
    unittest.main()
