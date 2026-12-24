"""Tests for the workspace tree hash, on real temporary repositories."""

import os
import signal
import socket
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "spikes"))

import tree_hash as tree_hash_module  # noqa: E402
from tree_hash import TreeHashError, git, make_judge, tree_hash  # noqa: E402

IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
TEST_TIMEOUT = 30  # seconds; shorter than GIT_TIMEOUT, so a blocked Git fails the test


def stop_test(signum, frame):
    raise AssertionError(f"the test took over {TEST_TIMEOUT} s")


class Base(unittest.TestCase):
    def setUp(self):
        # The exception also ends a blocked read, and makes subprocess kill Git.
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, stop_test))
        self.addCleanup(signal.alarm, 0)
        signal.alarm(TEST_TIMEOUT)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        git(self.ws, "init", "--quiet")
        (self.ws / ".gitignore").write_text("ignored.txt\nkept.log\n")
        (self.ws / "a.txt").write_text("aaaa\n")
        (self.ws / "kept.log").write_text("tracked\n")
        git(self.ws, "add", "-A")
        git(self.ws, "add", "-f", "kept.log")
        self.commit()
        self.judge = self.root / "judge"
        make_judge(self.ws, self.head, self.judge)
        self.base = git(self.ws, "rev-parse", "HEAD^{tree}").strip()

    def commit(self):
        git(self.ws, *IDENTITY, "commit", "--quiet", "-m", "c")
        self.head = git(self.ws, "rev-parse", "HEAD").strip()

    def hash(self):
        return tree_hash(self.ws, self.judge, self.head)

    def names(self, tree):
        return git(self.judge, "ls-tree", "-r", "--name-only", tree).split()

    def edit(self):
        (self.ws / "a.txt").write_text("evil\n")

    def assert_edit_seen(self):
        self.edit()
        self.assertNotEqual(self.hash(), self.base)


class TreeHashTests(Base):
    def test_clean_workspace_hashes_to_the_commit_tree(self):
        self.assertEqual(self.hash(), self.base)

    def test_unstaged_change(self):
        self.assert_edit_seen()

    def test_new_file(self):
        (self.ws / "new.txt").write_text("new\n")
        self.assertIn("new.txt", self.names(self.hash()))

    def test_deleted_file(self):
        (self.ws / "a.txt").unlink()
        self.assertNotIn("a.txt", self.names(self.hash()))

    def test_renamed_file(self):
        (self.ws / "a.txt").rename(self.ws / "b.txt")
        self.assertEqual(self.names(self.hash()), [".gitignore", "b.txt", "kept.log"])

    def test_ignored_file_does_not_change_the_hash(self):
        (self.ws / "ignored.txt").write_text("secret\n")
        self.assertEqual(self.hash(), self.base)

    def test_tracked_file_that_gitignore_matches_is_hashed(self):
        (self.ws / "kept.log").write_text("changed\n")
        self.assertNotEqual(self.hash(), self.base)

    def test_executable_bit(self):
        (self.ws / "a.txt").chmod(0o755)
        self.assertNotEqual(self.hash(), self.base)

    def test_workspace_index_config_and_status_are_unchanged(self):
        self.edit()
        git(self.ws, "add", "a.txt")
        (self.ws / "new.txt").write_text("new\n")
        status = git(self.ws, "status", "--porcelain")
        files = [self.ws / ".git" / "index", self.ws / ".git" / "config"]
        before = [path.read_bytes() for path in files]
        self.hash()
        self.assertEqual([path.read_bytes() for path in files], before)
        self.assertEqual(git(self.ws, "status", "--porcelain"), status)

    def test_inherited_git_variables_have_no_effect(self):
        nowhere = str(self.root / "nowhere")
        inherited = {
            name: nowhere
            for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")
        } | {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fileMode",
             "GIT_CONFIG_VALUE_0": "false"}
        (self.ws / "a.txt").chmod(0o755)
        with mock.patch.dict(os.environ, inherited):
            self.assertNotEqual(self.hash(), self.base)

    def test_user_configuration_is_not_read(self):
        (self.root / ".gitconfig").write_text('[filter "x"]\nclean = echo aaaa\n')
        (self.ws / ".gitattributes").write_text("a.txt filter=x\n")
        self.edit()
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertEqual(git(self.judge, "show", f"{self.hash()}:a.txt"), "evil\n")

    def test_system_configuration_is_not_read(self):
        planted = self.root / "system"
        planted.write_text('[filter "x"]\nclean = echo aaaa\n')
        (self.ws / ".gitattributes").write_text("a.txt filter=x\n")
        self.edit()
        system = {"GIT_CONFIG_SYSTEM": str(planted)}

        def with_system(folder, *args, env=None):
            return git(folder, *args, env=(env or {}) | system)

        with mock.patch.dict(os.environ, system):
            inherited = self.hash()
        # Past the filter on inherited variables, as if it were /etc/gitconfig.
        with mock.patch.object(tree_hash_module, "git", with_system):
            direct = self.hash()
        for tree in (inherited, direct):
            self.assertEqual(git(self.judge, "show", f"{tree}:a.txt"), "evil\n")

    def test_two_hashes_at_the_same_time_share_a_judge(self):
        other = self.root / "other"
        other.mkdir()
        (other / "b.txt").write_text("other\n")
        self.edit()
        workspaces = [self.ws, other]
        expected = [tree_hash(ws, self.judge, self.head) for ws in workspaces]
        self.assertNotEqual(*expected)
        both_added = threading.Barrier(2, timeout=10)

        def meet(folder, *args, env=None):
            if "write-tree" in args:
                both_added.wait()
            return git(folder, *args, env=env)

        with (
            mock.patch.object(tree_hash_module, "GIT_TIMEOUT", 10),
            mock.patch.object(tree_hash_module, "git", meet),
            ThreadPoolExecutor(2) as pool,
        ):
            calls = [pool.submit(tree_hash, ws, self.judge, self.head) for ws in workspaces]
            self.assertEqual([call.result() for call in calls], expected)

    def test_judge_has_no_hooks_remote_alternates_or_excludes(self):
        for name in ("hooks", "info/exclude", "objects/info/alternates"):
            self.assertFalse((self.judge / name).exists(), name)
        self.assertEqual(git(self.judge, "remote"), "")

    def test_existing_judge_folder_is_refused(self):
        with self.assertRaises(FileExistsError):
            make_judge(self.ws, self.head, self.judge)

    def test_judge_inside_the_workspace_is_refused(self):
        make_judge(self.ws, self.head, self.ws / "judge")
        with self.assertRaisesRegex(TreeHashError, "outside"):
            tree_hash(self.ws, self.ws / "judge", self.head)


class PlantedSettingsTests(Base):
    """What a worker writes into its own ``.git`` must neither run nor hide."""

    def setUp(self):
        super().setUp()
        self.marker = self.root / "ran"

    def script(self, path, body):
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\ntouch '{self.marker}'\n{body}")
        path.chmod(0o755)
        return str(path)

    def test_clean_filter_with_attributes(self):
        command = self.script(self.root / "filter", "cat >/dev/null\necho aaaa\n")
        git(self.ws, "config", "filter.x.clean", command)
        (self.ws / ".git" / "info").mkdir(exist_ok=True)
        (self.ws / ".git" / "info" / "attributes").write_text("a.txt filter=x\n")
        (self.ws / ".gitattributes").write_text("a.txt filter=x\n")
        self.edit()
        blob = git(self.judge, "show", f"{self.hash()}:a.txt")
        self.assertEqual(blob, "evil\n")
        self.assertFalse(self.marker.exists())

    def test_fsmonitor(self):
        command = self.script(self.root / "monitor", "printf 'token\\0'\n")
        git(self.ws, "config", "core.fsmonitor", command)
        git(self.ws, "update-index", "--fsmonitor")
        git(self.ws, "status")
        self.marker.unlink(missing_ok=True)
        self.assert_edit_seen()
        self.assertFalse(self.marker.exists())

    def test_hook(self):
        self.script(self.ws / ".git" / "hooks" / "post-index-change", "")
        self.assert_edit_seen()
        self.assertFalse(self.marker.exists())

    def test_assume_unchanged(self):
        git(self.ws, "update-index", "--assume-unchanged", "a.txt")
        self.assert_edit_seen()

    def test_skip_worktree(self):
        git(self.ws, "update-index", "--skip-worktree", "a.txt")
        self.assert_edit_seen()

    def test_info_exclude(self):
        (self.ws / ".git" / "info").mkdir(exist_ok=True)
        (self.ws / ".git" / "info" / "exclude").write_text("new.txt\n")
        (self.ws / "new.txt").write_text("new\n")
        self.assertIn("new.txt", self.names(self.hash()))

    def test_file_mode_false(self):
        git(self.ws, "config", "core.fileMode", "false")
        (self.ws / "a.txt").chmod(0o755)
        self.assertNotEqual(self.hash(), self.base)

    def test_excludes_file(self):
        (self.root / "ex").write_text("new.txt\n")
        git(self.ws, "config", "core.excludesFile", str(self.root / "ex"))
        (self.ws / "new.txt").write_text("new\n")
        self.assertIn("new.txt", self.names(self.hash()))

    def test_sparse_checkout(self):
        git(self.ws, "sparse-checkout", "set", "--no-cone", "/.gitignore")
        self.assert_edit_seen()


@unittest.skipIf(os.geteuid() == 0, "root can read everything")
class UnreadableTests(Base):
    def lock(self, path, mode):
        original = path.stat().st_mode
        path.chmod(mode)
        self.addCleanup(path.chmod, original)

    def assert_raises(self, text):
        with self.assertRaisesRegex(TreeHashError, text):
            self.hash()

    def folder(self, mode):
        (self.ws / "d").mkdir()
        (self.ws / "d" / "new.txt").write_text("new\n")
        self.lock(self.ws / "d", mode)
        self.assert_raises("cannot read")

    def test_folder_with_mode_0(self):
        self.folder(0)

    def test_folder_that_cannot_be_listed(self):
        self.folder(0o111)

    def test_folder_that_cannot_be_entered(self):
        self.folder(0o444)

    def test_unreadable_new_file(self):
        (self.ws / "new.txt").write_text("new\n")
        self.lock(self.ws / "new.txt", 0)
        self.assert_raises("cannot read")

    def test_missing_workspace(self):
        with self.assertRaises(TreeHashError):
            tree_hash(self.root / "gone", self.judge, self.head)


class SpecialFileTests(Base):
    def assert_refused(self, path):
        with (
            mock.patch.object(tree_hash_module, "GIT_TIMEOUT", 2),
            self.assertRaisesRegex(TreeHashError, f"special file.*{path.name}"),
        ):
            self.hash()

    def test_named_pipe(self):
        (self.ws / "d").mkdir()
        (self.ws / ".gitignore").unlink()
        for name in (
            ".gitignore", ".gitattributes", "d/.gitignore", "d/.gitattributes", "d/pipe"
        ):
            with self.subTest(name):
                path = self.ws / name
                os.mkfifo(path)
                self.assert_refused(path)
                path.unlink()

    def test_ignored_named_pipe(self):
        os.mkfifo(self.ws / "ignored.txt")
        self.assert_refused(self.ws / "ignored.txt")

    def test_socket(self):
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.ws / ".gitattributes"))
            self.assert_refused(self.ws / ".gitattributes")

    def test_symlink_to_a_named_pipe_is_recorded_and_not_followed(self):
        os.mkfifo(self.root / "pipe")
        (self.ws / ".gitignore").unlink()
        for name in (".gitignore", ".gitattributes", "link"):
            (self.ws / name).symlink_to(self.root / "pipe")
        tree = self.hash()
        for name in (".gitignore", ".gitattributes", "link"):
            self.assertEqual(git(self.judge, "show", f"{tree}:{name}"), str(self.root / "pipe"))

    def test_blocked_git_is_an_error(self):
        os.mkfifo(self.root / "pipe")
        with (
            mock.patch.object(tree_hash_module, "GIT_TIMEOUT", 0.2),
            self.assertRaisesRegex(TreeHashError, "took over"),
        ):
            git(self.ws, "hash-object", str(self.root / "pipe"))


class NestedRepositoryTests(Base):
    def assert_raises(self, text):
        with self.assertRaisesRegex(TreeHashError, text):
            self.hash()

    def test_nested_repository_with_commit(self):
        git(self.ws, "init", "--quiet", "n")
        (self.ws / "n" / "f").write_text("1\n")
        git(self.ws / "n", "add", "f")
        git(self.ws / "n", *IDENTITY, "commit", "--quiet", "-m", "c")
        self.assert_raises("nested Git repository")

    def test_nested_git_file(self):
        (self.ws / "sub").mkdir()
        (self.ws / "sub" / ".git").write_text("gitdir: elsewhere\n")
        self.assert_raises("nested Git repository")

    def test_nested_git_folder_in_another_letter_case(self):
        (self.ws / "sub" / ".GIT").mkdir(parents=True)
        self.assert_raises("nested Git repository")

    def test_nested_repository_in_an_ignored_folder(self):
        git(self.ws, "init", "--quiet", "ignored.txt")
        self.assert_raises("nested Git repository")

    def test_submodule_in_the_base(self):
        git(self.ws, "update-index", "--add", "--cacheinfo", f"160000,{self.head},mod")
        (self.ws / "mod").mkdir()
        self.commit()
        self.judge = self.root / "judge2"
        make_judge(self.ws, self.head, self.judge)
        self.assert_raises("submodule.*mod")


if __name__ == "__main__":
    unittest.main()
