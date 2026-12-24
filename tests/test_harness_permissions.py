"""Tests for the permission decision and the adapter options."""

import unittest

from tools.harness import permissions
from tools.harness.permissions import SUBMIT_TOOL, decide

ROOT = "/work/repo"


def ask(tool, tool_input, *, in_container=True, root=ROOT):
    return decide(tool, tool_input, workspace_root=root, in_container=in_container)


def write(path):
    return ask("Write", {"file_path": path, "content": "x"})


class DecideTests(unittest.TestCase):
    def test_files_below_the_root_are_allowed(self):
        self.assertTrue(write("new.txt"))
        self.assertTrue(write("sub/deeper/new.txt"))
        self.assertTrue(write(f"{ROOT}/a b"))
        self.assertTrue(ask("Read", {"file_path": "a", "limit": 3}))
        self.assertTrue(ask("Edit", {"file_path": "a", "old_string": "a", "new_string": "b"}))

    def test_paths_outside_the_root_are_denied(self):
        for path in (
            "/work/repo-other/a", "/work", ROOT, "/etc/passwd", "//etc/passwd", ".", "..",
            "../outside/a", "sub/../../outside/a", "sub/../a", "~/a", "~root/a",
        ):
            with self.subTest(path=path):
                self.assertFalse(write(path))

    def test_odd_text_is_denied(self):
        for path in (
            "", " /etc/passwd", "\n/etc/passwd", "a ", "\ta", "\u00a0a", "a\nb", "a\rb",
            "a\x1bb", "a\x7fb", "a\0b",
        ):
            with self.subTest(path=path):
                self.assertFalse(write(path))

    def test_configuration_paths_are_denied_at_any_level_and_case(self):
        for path in (
            ".claude", ".claude/settings.json", "sub/.claude/skills/x/SKILL.md",
            ".CLAUDE/settings.json", ".mcp.json", "sub/.Mcp.Json", ".git", ".git/config",
            "sub/.GIT/hooks/pre-commit",
        ):
            with self.subTest(path=path):
                for tool_path in (path, f"{ROOT}/{path}"):
                    self.assertFalse(write(tool_path))
                    self.assertFalse(ask("Read", {"file_path": tool_path}))
                    self.assertFalse(ask("Grep", {"pattern": "x", "path": tool_path}))
        self.assertTrue(write(".gitignore"))

    def test_searching_below_the_root_is_allowed(self):
        self.assertTrue(ask("Glob", {"pattern": "**/*.{py,toml}"}))
        self.assertTrue(ask("Glob", {"pattern": "*.py", "path": ROOT}))
        self.assertTrue(ask("Grep", {"pattern": r"^/etc\.\./.*"}))
        self.assertTrue(ask("Grep", {"pattern": "x", "path": "src", "glob": "*.py"}))

    def test_searching_elsewhere_is_denied(self):
        for tool, tool_input in (
            ("Glob", {"pattern": "/etc/*"}),
            ("Glob", {"pattern": "../*"}),
            ("Glob", {"pattern": "{..,a}/*"}),
            ("Glob", {"pattern": "{/etc,a}/*"}),
            ("Glob", {"pattern": "a/{b,/etc}"}),
            ("Glob", {"pattern": ".git/**"}),
            ("Glob", {"pattern": "*", "path": "/etc"}),
            ("Glob", {"pattern": "*", "path": None}),
            ("Grep", {"pattern": "x", "path": "/"}),
            ("Grep", {"pattern": "x", "glob": "../*"}),
            ("Glob", {"path": "a"}),
            ("Grep", {"pattern": 1}),
        ):
            with self.subTest(tool=tool, tool_input=tool_input):
                self.assertFalse(ask(tool, tool_input))

    def test_patterns_that_could_escape_or_name_configuration_are_denied(self):
        for pattern in (
            "{,}/etc/*", "{a,}/etc/passwd", "{.,}./{.,}./etc/*", r"\.\./x", r"a\b",
            "{.git,x}/config", "{x,.claude}/*", ".{git,x}/*", ".[g]it/config", ".gi?/config",
            "sub/.cl*/x", "*.{git,x}/config", "{a,{b,c}}", "a{b", "a}b",
        ):
            with self.subTest(pattern=pattern):
                self.assertFalse(ask("Glob", {"pattern": pattern}))
                self.assertFalse(ask("Grep", {"pattern": "x", "glob": pattern}))

    def test_grep_glob_holds_one_pattern(self):
        for glob in ("x,.git/config", "x .git/config", "a .claude/**", "a,.mcp.json", "a /etc/*"):
            with self.subTest(glob=glob):
                self.assertFalse(ask("Grep", {"pattern": "x", "glob": glob}))

    def test_ordinary_patterns_are_allowed(self):
        for pattern in (
            "**/*.py", "src/*.{ts,tsx}", "*.{js,json}", "{src,tests}/**", ".gitignore",
            "test_[ab]?.py",
        ):
            with self.subTest(pattern=pattern):
                self.assertTrue(ask("Glob", {"pattern": pattern}))
                self.assertTrue(ask("Grep", {"pattern": "x", "glob": pattern}))

    def test_bash_only_in_a_container(self):
        self.assertTrue(ask("Bash", {"command": "ls"}))
        self.assertFalse(ask("Bash", {"command": "ls"}, in_container=False))
        self.assertFalse(ask("Bash", {"command": 1}))

    def test_the_submit_tool_is_allowed(self):
        self.assertTrue(ask(SUBMIT_TOOL, {"outcome": "done"}, in_container=False))

    def test_other_tools_are_denied(self):
        tool_input = {"file_path": "a", "content": "x", "command": "ls", "pattern": "a"}
        for tool in (
            "Monitor", "WebFetch", "WebSearch", "NotebookEdit", "EnterPlanMode", "Task",
            "mcp__x__y", f"{SUBMIT_TOOL}x", "write", "", "?",
        ):
            with self.subTest(tool=tool):
                self.assertFalse(ask(tool, tool_input))

    def test_unknown_shapes_are_denied(self):
        for tool_input in (
            None, "a", ["a"], {}, {"file_path": "a"}, {"file_path": 1, "content": "x"},
            {"path": "a", "content": "x"},
        ):
            with self.subTest(tool_input=tool_input):
                self.assertFalse(ask("Write", tool_input))
                if not isinstance(tool_input, dict):
                    self.assertFalse(ask(SUBMIT_TOOL, tool_input))
                    self.assertFalse(ask("Bash", tool_input))

    def test_an_exception_means_no(self):
        self.assertFalse(ask("Write", {"file_path": "a", "content": "x"}, root=None))
        self.assertFalse(ask(["Write"], {}))


class OptionTests(unittest.TestCase):
    def test_worker_options_are_those_of_step_7(self):
        self.assertEqual(permissions.worker_options(), {
            "settingSources": [],
            "settings": {"permissions": {
                "ask": [
                    "Bash", "Write", "Edit", "NotebookEdit", "Monitor", "WebFetch",
                    "WebSearch", "mcp__botbattery__submit",
                ],
                "deny": ["EnterPlanMode", "EnterWorktree", "ExitWorktree"],
                "disableAutoMode": "disable",
                "disableBypassPermissionsMode": "disable",
            }},
            "tools": ["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
        })

    def test_the_settings_file_holds_the_disable_keys(self):
        self.assertEqual(permissions.worker_settings_file(), {"permissions": {
            "disableAutoMode": "disable", "disableBypassPermissionsMode": "disable",
        }})


if __name__ == "__main__":
    unittest.main()
