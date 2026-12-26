"""Tests for botbattery.approve, `botbattery show` and `approve`: real Git, a scripted worker."""

import os
import re
import unittest
from unittest import mock

from tests import test_harness_engine as engine_tests
from tests import test_harness_phase as phase_tests
from botbattery import approve
from botbattery.workspace import WorkspaceError, git, merge_commit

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


class FinishedCase(phase_tests.PhaseCase):
    """A case that can finish the phase."""

    def finish(self, turn=None):
        if turn:
            self.worker.turn = turn
        code, out, err = self.phase_command()
        self.assertEqual((code, err), (0, ""), out)

    def rev(self, name):
        return git(self.repo, "rev-parse", name).decode().strip()


class ShowTests(FinishedCase):
    def show(self):
        code, out, err = self.command("show", "p")
        self.assertEqual((code, err), (0, ""))
        return out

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


HOOKS = ("pre-merge-commit", "commit-msg", "post-merge")


class ApproveTests(FinishedCase):
    def setUp(self):
        super().setUp()
        git(self.repo, "config", "user.name", "Ada User")
        git(self.repo, "config", "user.email", "ada@example.org")
        self.questions = []

    def approve(self, answer="yes"):
        """Run `approve p`. An answer that is an exception is raised by the question."""

        def ask(question):
            self.questions.append(question)
            print("<asked>")
            if isinstance(answer, BaseException):
                raise answer
            return answer

        return self.command("approve", "p", ask=ask)

    def merged(self):
        code, out, err = self.approve()
        self.assertEqual((code, err), (0, ""), out)
        return out

    def state(self):
        """Return all that a refusal must leave alone."""
        files = {
            path: path.read_bytes() for path in self.repo.rglob("*")
            if path.is_file() and ".git" not in path.parts
            and not path.name.endswith(("-wal", "-shm"))
        }
        return (
            (self.repo / ".git" / "HEAD").read_bytes(),
            git(self.repo, "for-each-ref"),
            git(self.repo, "ls-files", "--stage"),
            (self.repo / ".git" / "config").read_bytes(),
            files,
        )

    def assert_merge(self, old):
        commit = self.rev("botbattery/p")
        self.assertEqual(self.rev("HEAD^1"), old)
        self.assertEqual(self.rev("HEAD^2"), commit)
        for name in ("one.txt", "two.txt", "three.txt"):
            self.assertEqual(
                (self.repo / name).read_bytes(), git(self.repo, "show", f"{commit}:{name}")
            )
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")

    def test_yes_merges(self):
        self.finish()
        old, stored = self.rev("HEAD"), self.dump()
        other = git(self.repo, "for-each-ref", "refs/heads/botbattery")
        out = self.merged()
        self.assert_merge(old)
        log = git(self.repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>|%B").decode()
        user = "Ada User <ada@example.org>"
        self.assertEqual(log.strip(), f"{user}|{user}|Merge phase p: The phase")
        self.assertEqual(len(self.questions), 1)
        self.assertNotIn("\n", self.questions[0])
        for part in ("phase p", "into main", "Only yes"):
            self.assertIn(part, self.questions[0])
        self.assertTrue(out.endswith(f"<asked>\nmerged into main: commit {self.rev('HEAD')}\n"))
        self.assertEqual(git(self.repo, "for-each-ref", "refs/heads/botbattery"), other)
        self.assertEqual(self.dump(), stored)

    def test_space_around_yes_and_a_branch_that_moved_on(self):
        self.finish()
        (self.repo / "mine.txt").write_text("mine\n")
        phase_tests.commit_all(self.repo)
        old = self.rev("HEAD")
        self.assertEqual(self.approve(" yes \n")[0], 0)
        self.assert_merge(old)
        self.assertEqual((self.repo / "mine.txt").read_text(), "mine\n")

    def test_every_other_answer_changes_nothing(self):
        self.finish()
        before = self.state()
        for answer in ("y", "YES", "", "no", "yes please", EOFError()):
            with self.subTest(answer=answer):
                code, out, err = self.approve(answer)
                self.assertEqual((code, err), (1, ""))
                self.assertTrue(out.endswith("\nnot merged\n"))
                self.assertEqual(self.state(), before)

    def test_the_text_of_show_comes_before_the_question(self):
        self.finish(files_turn(ORDER | {"one": {"c.txt": f"key={TOKEN}\n"}}))
        with mock.patch.dict(os.environ, {"BOTBATTERY_WORKER_TOKEN": TOKEN}):
            shown = self.command("show", "p")[1]
            out = self.approve("no")[1]
        self.assertFalse(TOKEN in out)
        self.assertTrue(out == f"{shown}<asked>\nnot merged\n")

    def test_merged_already(self):
        self.finish()
        self.merged()
        before = self.state()
        self.questions.clear()
        code, out, err = self.approve()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "phase p is merged into main already\n")
        self.assertEqual((self.questions, self.state()), ([], before))

    def refused(self):
        before = self.state()
        code, out, err = self.approve()
        self.assertEqual((code, out, self.questions), (2, "", []))
        self.assertEqual(err.count("\n"), 1, err)
        self.assertEqual(self.state(), before)
        return err

    def test_a_detached_head(self):
        self.finish()
        git(self.repo, "update-ref", "--no-deref", "HEAD", self.rev("HEAD"))
        self.assertIn("detached", self.refused())

    def test_no_identity(self):
        self.finish()
        empty = self.data.parent / "empty-home"
        empty.mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, {"HOME": str(empty), "XDG_CONFIG_HOME": str(empty)}):
            git(self.repo, "config", "--unset", "user.email")
            err = self.refused()
            self.assertIn("no user.email", err)
            self.assertIn("git config --global user.email", err)
            self.assertNotIn("user.name", err)
            git(self.repo, "config", "user.name", "")
            self.assertIn("no user.name and no user.email", self.refused())
            # The global configuration counts.
            git(self.repo, "config", "--unset", "user.name")
            (empty / ".gitconfig").write_text(
                "[user]\n\tname = Global\n\temail = global@example.org\n"
            )
            self.merged()
        log = git(self.repo, "log", "-1", "--format=%an <%ae>").decode().strip()
        self.assertEqual(log, "Global <global@example.org>")

    def test_hooks_do_not_run(self):
        self.finish()
        ran = self.data.parent / "hook-ran"
        (self.repo / ".git" / "hooks").mkdir(exist_ok=True)
        for name in HOOKS:
            hook = self.repo / ".git" / "hooks" / name
            hook.write_text(f"#!/bin/sh\ntouch '{ran}'\nexit 1\n")
            hook.chmod(0o755)
        old = self.rev("HEAD")
        self.merged()
        self.assert_merge(old)
        self.assertFalse(ran.exists())

    def test_the_configuration_changes_nothing_of_the_merge(self):
        self.finish()
        old = self.rev("HEAD")
        # A change in the stash, which no setting may touch.
        (self.repo / ".harness" / "tasks" / "one.toml").write_text("stashed\n")
        git(self.repo, "stash", "push", "--quiet", env={
            "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@b",
        })
        stash = git(self.repo, "stash", "list")
        git(self.repo, "branch", "other")
        git(self.repo, "branch", "-m", "a=b")
        plain = (self.repo / ".git" / "config").read_bytes()
        settings = (
            ("merge.log", "true"),
            ("merge.verifySignatures", "true"),
            ("merge.ff", "only"),
            ("pull.twohead", "ours"),
            ("branch.a=b.mergeOptions", "--squash"),
            ("branch.a=b.mergeOptions", "-s ours"),
            ("commit.cleanup", "strip"),
        )
        for key, value in settings:
            with self.subTest(key=key, value=value):
                git(self.repo, "config", key, value)
                if key == "commit.cleanup":
                    git(self.repo, "config", "core.commentChar", "M")
                config = (self.repo / ".git" / "config").read_bytes()
                others = git(self.repo, "for-each-ref", "refs/heads/other", "refs/heads/botbattery")
                self.merged()
                self.assert_merge(old)
                message = git(self.repo, "log", "-1", "--format=%B").decode().strip()
                self.assertEqual(message, "Merge phase p: The phase")
                self.assertEqual((self.repo / ".git" / "config").read_bytes(), config)
                self.assertEqual(git(self.repo, "stash", "list"), stash)
                self.assertEqual(
                    git(self.repo, "for-each-ref", "refs/heads/other", "refs/heads/botbattery"),
                    others,
                )
                git(self.repo, "reset", "--quiet", "--hard", old)
                (self.repo / ".git" / "config").write_bytes(plain)

    def test_autostash_does_not_move_the_users_change(self):
        shared = self.repo / "shared.txt"
        shared.write_text("base\n")
        phase_tests.commit_all(self.repo)
        self.finish(files_turn(ORDER | {"one": {"shared.txt": "phase\n"}}))
        git(self.repo, "config", "merge.autostash", "true")
        shared.write_text("unstaged\n")
        before = self.state()
        identity = approve.user_identity(self.repo)
        # Not through the command: what is tested is the merge itself, with a changed file.
        with self.assertRaises(WorkspaceError):
            merge_commit(self.repo, self.rev("botbattery/p"), "message", identity)
        self.assertEqual(self.state(), before)
        self.assertEqual(git(self.repo, "stash", "list"), b"")


if __name__ == "__main__":
    unittest.main()
