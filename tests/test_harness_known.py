"""Tests for what is known of all vendors before any is run, and for the list of them."""

import ast
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests import test_harness_gate as gate_tests
from tests import test_harness_workspace as workspace_tests
from botbattery import workspace
from botbattery.adapters import claude, known
from botbattery.adapters.registry import KINDS
from botbattery.gate import Accepted, ProblemKind, verify
from botbattery.project import Project
from botbattery.store import Role
from botbattery.workspace import UnsuitableBase, is_settings_path

SOURCE = Path(__file__).resolve().parent.parent / "src"
NOT_A_FOLDER = "a .claude entry that is not a plain folder of that name"
THIRD = known.SettingsPath(".other", "other settings", files="*")
VENDOR_WORDS = re.compile("claude|anthropic|opus|sonnet|haiku", re.IGNORECASE)


def third_entry():
    return mock.patch.object(known, "SETTINGS_PATHS", (*known.SETTINGS_PATHS, THIRD))


class PathTests(unittest.TestCase):
    def check(self, path, reason, withheld=False, folder=False):
        self.assertEqual(workspace._settings_reason(path, folder=folder), reason)
        if not folder:
            self.assertEqual(is_settings_path(path), reason is not None)
            self.assertEqual(workspace._is_withheld(path), withheld)

    def test_a_file_entry(self):
        self.check(".mcp.json", "an MCP configuration", withheld=True)

    def test_a_file_entry_in_another_letter_case(self):
        for path in (".MCP.json", ".mcp.j\u017fon"):
            with self.subTest(path):
                self.check(path, "an MCP configuration")

    def test_a_path_below_a_file_entry(self):
        self.check(".mcp.json/a/b", "an MCP configuration")

    def test_a_file_of_a_folder_entry(self):
        for path in (".claude/settings.json", ".claude/settings.local.json"):
            with self.subTest(path):
                self.check(path, "Claude settings", withheld=True)

    def test_a_folder_entry_itself(self):
        self.check(".claude", None, folder=True)
        self.check(".claude", NOT_A_FOLDER)  # a file or link of that name

    def test_a_folder_entry_in_another_letter_case(self):
        for path in (".Claude/x", ".Claude/settings.json"):
            with self.subTest(path):
                self.check(path, NOT_A_FOLDER)
        self.check(".CLAUDE", NOT_A_FOLDER, folder=True)

    def test_a_file_name_in_another_letter_case(self):
        for path in (".claude/Settings.json", ".claude/\u017fettings.json"):
            with self.subTest(path):
                self.check(path, "Claude settings")

    def test_a_deeper_path_of_a_folder_entry(self):
        self.check(".claude/settings.json/x", "Claude settings")
        self.check(".claude/sub/settings.json", None)

    def test_similar_names(self):
        for path in (".claude2/settings.json", "a/.mcp.json", "a/.claude/settings.json",
                     ".mcp.json2", ".claude/notes.md"):
            with self.subTest(path):
                self.check(path, None)

    def test_a_folder_that_takes_every_name_is_itself_no_settings_file(self):
        with third_entry():
            self.check(".other", None, folder=True)
            self.check(".other/x", "other settings", withheld=True)


class BaseCommitTests(workspace_tests.Base):
    def refused(self, name, reason, link=None):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if link:
            path.symlink_to(link)
        else:
            path.write_text("{}\n")
        self.head = self.commit()
        with self.assertRaisesRegex(UnsuitableBase, re.escape(f"holds {reason}: ")):
            self.make()
        path.unlink()
        if path.parent != self.repo:
            shutil.rmtree(path.parent)

    def test_names_that_only_casefold_recognizes(self):
        self.refused(".claude/\u017fettings.json", "Claude settings")
        self.refused(".mcp.j\u017fon", "an MCP configuration")

    def test_links(self):
        self.refused(".mcp.json", "an MCP configuration", link="a.txt")
        self.refused(".claude/settings.json", "Claude settings", link="../a.txt")
        self.refused(".claude", NOT_A_FOLDER, link="sub")

    def test_a_third_entry_in_another_letter_case(self):
        with third_entry():
            self.refused(".OTHER/x", "a .other entry that is not a plain folder of that name")


class ThirdEntryCloneTests(workspace_tests.Base):
    files = workspace_tests.Base.files | {
        ".other/a": "a\n", ".other/B.txt": "b\n", ".mcp.json": "{}\n",
    }

    def test_its_files_are_withheld_from_the_clone(self):
        with third_entry():
            work = self.make()
            for name in (".other/a", ".other/B.txt", ".mcp.json"):
                self.assertFalse((work.clone / name).exists(), name)
            base = workspace_tests.git(self.repo, "rev-parse", "HEAD^{tree}").strip()
            self.assertEqual(work.tree(), base)


class ThirdEntryGateTests(gate_tests.GateCase):
    def test_a_change_to_its_files_is_refused(self):
        with third_entry():
            for name in (".other/x", ".mcp.json"):
                with self.subTest(name):
                    self.write(name, "{}")
                    self.assertIn("protected", self.refusal(self.arguments(files=[name])))
                    problems = verify(None, self.ws, gate_tests.CONTRACT)
                    self.assertIn(ProblemKind.PROTECTED, [p.kind for p in problems])
                    (self.ws.clone / name).unlink()

    def test_without_the_entry_the_file_may_be_added(self):
        self.write(".other/x")
        self.assertIsInstance(self.submit(self.arguments(files=[".other/x"])), Accepted)


class KindTests(unittest.TestCase):
    def test_the_old_form_of_the_project_file_gives_the_kind_claude(self):
        project = Project.model_validate({"models": {"coder": "c", "reviewer": "r"}})
        self.assertEqual(known.OLD_FORM_KIND, "claude")
        for role in (Role.CODER, Role.REVIEWER):
            self.assertEqual(project.worker(role).kind, "claude")

    def test_the_known_kinds(self):
        self.assertEqual(set(KINDS), {"claude", "python"})
        self.assertIsNone(KINDS["python"].read_quota)
        self.assertTrue(KINDS["python"].runs_scripts)
        self.assertFalse(KINDS["claude"].runs_scripts)
        # By identity: a kind without its own `decide` has a default that refuses all.
        self.assertIs(KINDS["claude"].decide, claude.decide)
        self.assertEqual(KINDS["claude"].log_parts, claude.LOG_PARTS)


class NeutralTests(unittest.TestCase):
    def test_no_vendor_is_named_outside_the_adapters(self):
        package = SOURCE / "botbattery"
        files = [
            path for path in sorted(package.rglob("*.py"))
            if path.relative_to(package).parts[0] != "adapters"
        ]
        self.assertGreaterEqual(len(files), 20)
        found = [
            f"{path.relative_to(package)}:{number}: {line.strip()}"
            for path in files
            for number, line in enumerate(path.read_text("utf-8").splitlines(), 1)
            if VENDOR_WORDS.search(line)
        ]
        self.assertEqual(found, [], "\n".join(found))

    def test_no_module_imports_the_tools_of_this_repository(self):
        found = []
        for path in sorted((SOURCE / "botbattery").rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text("utf-8"))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    names = [node.module]
                else:
                    continue
                found += [
                    f"{path.name}:{node.lineno}: {name}"
                    for name in names if name.split(".")[0] == "tools"
                ]
        self.assertEqual(found, [], "\n".join(found))


class ImportTests(unittest.TestCase):
    def test_no_circle(self):
        env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(SOURCE)}
        for module in ("botbattery.adapters.registry", "botbattery.workspace",
                       "botbattery.worker"):
            with self.subTest(module):
                done = subprocess.run(
                    [sys.executable, "-c", f"import {module}"], env=env,
                    capture_output=True, text=True, timeout=60, check=False,
                )
                self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
