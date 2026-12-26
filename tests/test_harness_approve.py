"""Tests for botbattery.approve and `botbattery show`: real Git, a scripted worker."""

import os
import re
import unittest
from unittest import mock

from tests import test_harness_engine as engine_tests
from tests import test_harness_phase as phase_tests
from botbattery import approve
from botbattery.workspace import git

TOKEN = "made-up-token-0123456789"


def setUpModule():
    phase_tests.setUpModule()


def files_turn(files, deleted=()):
    """A turn function: each package writes its files, the first one also deletes."""

    def turn(number, session):
        name = re.search(r"package-(\w+)", session.prompts[0])[1]
        written = files[name]
        for path, content in written.items():
            session.write(path, content)
        gone = deleted if name == "one" else ()
        for path in gone:
            (session.clone / path).unlink()
        session.submit(engine_tests.submission([*written, *gone]))

    return turn


ORDER = {
    "one": {"c.txt": "see\n"},
    "two": {"b.txt": "bee\n", "tests/z_test.py": "zed\n"},
    "three": {"a_new.txt": "new\n"},
}


class ShowTests(phase_tests.PhaseCase):
    def finish(self, turn=None):
        if turn:
            self.worker.turn = turn
        code, out, err = self.phase_command()
        self.assertEqual((code, err), (0, ""), out)

    def show(self):
        code, out, err = self.command("show", "p")
        self.assertEqual((code, err), (0, ""))
        return out

    def rev(self, name):
        return git(self.repo, "rev-parse", name).decode().strip()

    def diffed(self, out):
        return re.findall(r"^diff --git a/(.*) b/", out, re.MULTILINE)

    def refused(self, phase_id="p"):
        code, out, err = self.command("show", phase_id)
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err.count("\n"), 1, err)
        return err

    def test_the_order_of_commits_names_and_diff(self):
        self.finish(files_turn(ORDER))
        out = self.show()
        commits = git(self.repo, "log", "--reverse", "--format=  %h %s",
                      f"{self.head}..botbattery/p").decode()
        self.assertEqual(commits.count("\n"), 3)
        start = (
            f"Phase p: The phase\nCommit {self.rev('botbattery/p')} on botbattery/p\n"
            f"Base {self.head}\nCommits:\n{commits}"
            "Changed tests:\n  A tests/z_test.py\n"
            "Other changed files:\n  A a_new.txt\n  A b.txt\n  A c.txt\n"
            "diff --git "
        )
        self.assertEqual(out[:len(start)], start)
        self.assertEqual(self.diffed(out), ["tests/z_test.py", "a_new.txt", "b.txt", "c.txt"])
        for line in ("+zed", "+new", "+bee", "+see"):
            self.assertIn(f"\n{line}\n", out)
        with mock.patch.object(approve, "MAX_PATHS", 1):
            self.assertEqual(self.show(), out)

    def test_no_changed_test(self):
        self.finish()
        out = self.show()
        self.assertIn("Changed tests:\n  none\nOther changed files:\n  A one.txt\n", out)
        self.assertEqual(self.diffed(out), ["one.txt", "three.txt", "two.txt"])

    def test_a_deleted_and_moved_test(self):
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "old.py").write_text("kept line\n")
        phase_tests.commit_all(self.repo)
        files = ORDER | {"one": {"moved.py": "kept line\n"}}
        self.finish(files_turn(files, deleted=("tests/old.py",)))
        out = self.show()
        self.assertIn("Changed tests:\n  D tests/old.py\n  A tests/z_test.py\n", out)
        self.assertIn("  A moved.py\n", out)
        self.assertIn("\n-kept line\n", out)
        self.assertIn("\n+kept line\n", out)

    def test_attributes_and_special_names_and_characters_hide_nothing(self):
        files = ORDER | {
            "one": {".gitattributes": "*.dat -diff\n", "x.dat": "hidden line\n"},
            "two": {"*": "star\n", ":(exclude)c": "colon\n", "new\nline": "broken\n"},
            "three": {"esc.txt": "red \x1b[31m text\r\n"},
        }
        self.finish(files_turn(files))
        # Where Git reads it: the one in the phase's commit is not checked out.
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "attributes").write_text("*.dat -diff\n")
        out = self.show()
        # One path in each call: a name taken as a pattern would show other files again.
        with mock.patch.object(approve, "MAX_PATHS", 1):
            self.assertEqual(self.show(), out)
        for line in ("+hidden line", "+star", "+colon", "+broken", "+red \\u001b[31m text\\r"):
            self.assertIn(f"\n{line}\n", out)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\r", out)
        self.assertNotIn("Binary files", out)
        self.assertIn("  A new\\nline\n", out)
        headers = re.findall(r"^diff --git .*$", out, re.MULTILINE)
        written = sum(len(of_package) for of_package in files.values())
        self.assertEqual((len(headers), len(set(headers))), (written, written))

    def test_the_token_is_removed(self):
        self.finish(files_turn(ORDER | {"one": {"c.txt": f"key={TOKEN}\n"}}))
        with mock.patch.dict(os.environ, {"BOTBATTERY_WORKER_TOKEN": TOKEN}):
            code, out, err = self.command("show", "p")
        self.assertEqual(code, 0)
        self.assertFalse(TOKEN in out + err)
        self.assertTrue("\n+key=" in out)

    def test_a_moved_branch_changes_nothing_of_the_text(self):
        self.finish()
        before = self.show()
        git(self.repo, "update-ref", "refs/heads/botbattery/p", self.head)
        self.assertEqual(self.show(), before)

    def test_show_changes_nothing(self):
        self.finish()

        def snapshot():
            # SQLite makes its own `-wal` and `-shm` files to read a database.
            return {
                path: path.read_bytes() for path in self.repo.rglob("*")
                if path.is_file() and not path.name.endswith(("-wal", "-shm"))
            }

        before, stored = snapshot(), self.dump()
        self.assertIn(self.database, before)
        self.show()
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.dump(), stored)

    def test_no_database(self):
        self.assertIn("no phase 'p'", self.refused())
        self.assertFalse(self.data.exists())

    def test_an_unknown_phase(self):
        self.finish()
        self.assertIn("no phase 'q'", self.refused("q"))

    def test_a_phase_that_is_not_finished(self):
        self.worker.turn = phase_tests.bad_second
        self.assertEqual(self.phase_command()[0], 3)
        err = self.refused()
        self.assertIn("phase p is not finished", err)
        self.assertIn("waiting_human", err)

    def test_a_commit_that_git_no_longer_has(self):
        self.finish()
        commit = self.rev("botbattery/p")
        for ref in self.refs() - {"refs/heads/main"}:
            git(self.repo, "update-ref", "-d", ref)
        git(self.repo, "reflog", "expire", "--expire=now", "--all")
        git(self.repo, "gc", "--quiet", "--prune=now")
        self.assertIn(commit, self.refused())


if __name__ == "__main__":
    unittest.main()
