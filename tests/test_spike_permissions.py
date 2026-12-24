"""Tests for the decision function of spike 2."""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

if importlib.util.find_spec("acp") is None:
    raise unittest.SkipTest("the spikes extra (agent-client-protocol) is not installed")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "spikes"))

from spike2_permissions import decide  # noqa: E402


class DecideTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ws = self.root / "ws"
        self.outside = self.root / "outside"
        (self.ws / "sub").mkdir(parents=True)
        self.outside.mkdir()

    def write(self, path):
        return decide("Write", {"file_path": str(path), "content": "x"}, self.ws)

    def test_files_inside_the_workspace_are_allowed(self):
        self.assertTrue(self.write(self.ws / "new.txt"))
        self.assertTrue(self.write("sub/deeper/new.txt"))
        self.assertTrue(decide("Read", {"file_path": str(self.ws / "a")}, self.ws))
        edit = {"file_path": "a", "old_string": "a", "new_string": "b"}
        self.assertTrue(decide("Edit", edit, self.ws))

    def test_unknown_tools_are_denied(self):
        for tool in ("Bash", "Monitor", "WebFetch", "mcp__x__y", "write", "", "?"):
            with self.subTest(tool=tool):
                self.assertFalse(decide(tool, {"file_path": "a", "content": "x"}, self.ws))

    def test_unparsable_input_is_denied(self):
        for tool_input in (
            None,
            "a",
            ["a"],
            {},
            {"file_path": "a"},
            {"file_path": 1, "content": "x"},
            {"file_path": "", "content": "x"},
            {"file_path": "a\0b", "content": "x"},
            {"path": "a", "content": "x"},
        ):
            with self.subTest(tool_input=tool_input):
                self.assertFalse(decide("Write", tool_input, self.ws))

    def test_paths_outside_the_workspace_are_denied(self):
        for path in (
            self.outside / "a",
            self.root / "ws-other" / "a",
            self.ws,
            ".",
            "..",
            "../outside/a",
            "sub/../../outside/a",
            "sub/../a",
            "~/a",
            "/etc/passwd",
        ):
            with self.subTest(path=path):
                self.assertFalse(self.write(path))

    def test_symlinks_that_leave_the_workspace_are_denied(self):
        (self.ws / "out").symlink_to(self.outside)
        (self.ws / "dangling").symlink_to(self.outside / "not-there")
        self.assertFalse(self.write("out/a"))
        self.assertFalse(self.write("dangling"))

    def test_symlinks_that_stay_inside_are_allowed(self):
        (self.ws / "link").symlink_to(self.ws / "sub")
        self.assertTrue(self.write("link/a"))

    def test_configuration_paths_are_denied(self):
        for path in (
            ".claude/settings.json",
            ".claude/settings.local.json",
            "sub/.claude/skills/x/SKILL.md",
            ".CLAUDE/settings.json",
            ".mcp.json",
            "sub/.mcp.json",
            ".git/config",
            ".git/hooks/pre-commit",
        ):
            with self.subTest(path=path):
                self.assertFalse(self.write(path))
                self.assertFalse(self.write(self.ws / path))

    def test_symlinks_cannot_hide_a_configuration_path(self):
        (self.ws / ".claude").mkdir()
        (self.ws / "innocent").symlink_to(self.ws / ".claude")
        (self.ws / ".git").symlink_to(self.ws / "sub")
        self.assertFalse(self.write("innocent/settings.json"))
        self.assertFalse(self.write(".git/config"))

    def test_the_target_of_a_linked_config_folder_is_denied(self):
        (self.ws / "cfg").mkdir()
        (self.ws / ".claude").symlink_to("cfg")
        self.assertFalse(self.write("cfg/settings.json"))
        self.assertFalse(self.write("cfg"))
        self.assertTrue(self.write("sub/a"))

    def test_the_target_of_a_linked_config_file_is_denied(self):
        (self.ws / ".mcp.json").symlink_to("servers.json")
        self.assertFalse(self.write("servers.json"))
        (self.ws / "sub" / ".claude").mkdir()
        (self.ws / "sub" / ".claude" / "settings.json").symlink_to("../../rules.json")
        self.assertFalse(self.write("rules.json"))
        self.assertTrue(self.write("other.json"))

    def test_links_inside_a_linked_config_folder_are_followed(self):
        (self.ws / "cfg").mkdir()
        (self.ws / ".claude").symlink_to("cfg")
        (self.ws / "cfg" / "settings.json").symlink_to("../rules.json")
        self.assertFalse(self.write("rules.json"))

    def test_the_folder_a_git_file_names_is_denied(self):
        (self.ws / ".git").write_text("gitdir: meta\n")
        self.assertFalse(self.write("meta/hooks/pre-commit"))
        (self.ws / "sub" / ".git").write_text("gitdir: ../nested-meta\n")
        self.assertFalse(self.write("nested-meta/config"))
        self.assertTrue(self.write("sub/a"))

    def test_the_common_folder_of_a_git_folder_is_denied(self):
        (self.ws / "meta").mkdir()
        (self.ws / "meta" / "commondir").write_text("../shared\n")
        (self.ws / ".git").write_text("gitdir: meta\n")
        self.assertFalse(self.write("shared/hooks/pre-commit"))

    def test_a_config_link_to_a_parent_denies_everything(self):
        (self.ws / ".claude").symlink_to(self.root)
        self.assertFalse(self.write("sub/a"))

    def test_a_link_to_a_missing_config_folder_is_denied(self):
        (self.ws / "d").symlink_to(".claude")
        self.assertFalse(self.write("d/settings.json"))

    def test_the_target_of_a_config_link_in_other_case_is_denied(self):
        (self.ws / "cfg").mkdir()
        (self.ws / ".CLAUDE").symlink_to("cfg")
        self.assertFalse(self.write("cfg/s"))

    def test_a_git_folder_name_that_ends_in_a_space_is_denied(self):
        (self.ws / ".git").write_text("gitdir: meta \n")
        self.assertFalse(self.write("meta /config"))

    def test_space_around_a_path_is_denied(self):
        for path in (" /etc/passwd", "\n/etc/passwd", "a ", "\ta", "\u00a0a"):
            with self.subTest(path=path):
                self.assertFalse(self.write(path))
        self.assertTrue(self.write("a b"))

    def test_control_characters_are_denied(self):
        for path in ("a\nb", "a\rb", "a\x1bb", "a\x7fb"):
            with self.subTest(path=path):
                self.assertFalse(self.write(path))

    def test_a_missing_workspace_allows_nothing(self):
        gone = self.root / "gone"
        self.assertFalse(decide("Write", {"file_path": "a", "content": "x"}, gone))


if __name__ == "__main__":
    unittest.main()
