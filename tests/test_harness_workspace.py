"""Tests for botbattery.workspace, on real temporary repositories."""

import io
import os
import shutil
import signal
import socket
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from botbattery import workspace as module
from botbattery.workspace import (
    BranchTaken,
    NotSaved,
    UnsuitableBase,
    Workspace,
    WorkspaceError,
    resolve_base,
)

TEST_TIMEOUT = 30  # seconds; shorter than GIT_TIMEOUT, so a blocked Git fails the test
IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")


def git(folder, *args, **kwargs):
    return os.fsdecode(module.git(folder, *args, **kwargs))


def stop_test(signum, frame):
    raise AssertionError(f"the test took over {TEST_TIMEOUT} s")


class Base(unittest.TestCase):
    """A user repository; `self.ws` is the clone of a workspace made from it."""

    files = {".gitignore": "ignored.txt\nkept.log\nbuild/\n", "a.txt": "aaaa\n",
             "kept.log": "tracked\n"}

    def setUp(self):
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, stop_test))
        self.addCleanup(signal.alarm, 0)
        signal.alarm(TEST_TIMEOUT)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "user-repo"
        self.data = self.root / "data"
        self.repo.mkdir()
        git(self.repo, "init", "--quiet", "--initial-branch=main")
        for name, content in self.files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode())
        self.head = self.commit()

    def commit(self):
        git(self.repo, "add", "-A", "-f")
        git(self.repo, *IDENTITY, "commit", "--quiet", "--allow-empty", "-m", "c")
        return git(self.repo, "rev-parse", "HEAD").strip()

    def make(self, run_id="run-1"):
        return Workspace.create(self.repo, self.data, run_id, self.head)


class WorkspaceCase(Base):
    def setUp(self):
        super().setUp()
        self.work = self.make()
        self.ws = self.work.clone
        self.base = git(self.repo, "rev-parse", "HEAD^{tree}").strip()

    def names(self, tree):
        return git(self.work.judge, "ls-tree", "-r", "--name-only", tree).split()

    def blob(self, tree, name):
        return module.git(self.work.judge, "cat-file", "blob", f"{tree}:{name}")

    def edit(self):
        (self.ws / "a.txt").write_text("evil\n")

    def assert_edit_seen(self):
        self.edit()
        self.assertEqual(self.blob(self.work.tree(), "a.txt"), b"evil\n")


class CreateTests(WorkspaceCase):
    def test_clone_is_a_checkout_of_the_base_on_work(self):
        self.assertEqual(git(self.ws, "rev-parse", "HEAD").strip(), self.head)
        self.assertEqual(git(self.ws, "symbolic-ref", "HEAD").strip(), "refs/heads/work")
        self.assertEqual(git(self.ws, "status", "--porcelain"), "")
        self.assertEqual(git(self.ws, "remote"), "")
        self.assertEqual(git(self.ws, "config", "user.email").strip(), "worker@localhost")

    def test_clone_does_not_name_the_user_repository_or_share_files(self):
        for path in (self.ws / ".git").rglob("*"):
            if path.is_file():
                self.assertNotIn(os.fsencode(self.repo), path.read_bytes(), path)
                self.assertEqual(path.stat().st_nlink, 1, path)
        for name in ("FETCH_HEAD", "hooks", "objects/info/alternates"):
            self.assertFalse((self.ws / ".git" / name).exists(), name)

    def test_judge_has_no_hooks_remote_or_alternates(self):
        for name in ("hooks", "info/exclude", "objects/info/alternates"):
            self.assertFalse((self.work.judge / name).exists(), name)
        self.assertEqual(git(self.work.judge, "remote"), "")

    def test_existing_run_is_refused_and_kept(self):
        with self.assertRaisesRegex(WorkspaceError, "exists already"):
            self.make()
        self.assertEqual(self.work.tree(), self.base)

    def test_short_base_and_bad_run_id_are_refused(self):
        with self.assertRaisesRegex(WorkspaceError, "full commit ID"):
            Workspace.create(self.repo, self.data, "r", self.head[:8])
        with self.assertRaisesRegex(WorkspaceError, "run ID"):
            Workspace.create(self.repo, self.data, "../r", self.head)

    def test_failed_create_leaves_nothing(self):
        with self.assertRaises(WorkspaceError):
            Workspace.create(self.repo, self.data, "r2", "0" * 40)
        self.assertFalse((self.data / "judges" / "r2").exists())
        self.assertFalse((self.data / "clones" / "r2").exists())

    def test_reopen(self):
        self.edit()
        again = Workspace.reopen(self.repo, self.data, "run-1", self.head)
        self.assertEqual(again.tree(), self.work.tree())
        with self.assertRaisesRegex(WorkspaceError, "another base"):
            Workspace.reopen(self.repo, self.data, "run-1", "1" * 40)
        with self.assertRaisesRegex(WorkspaceError, "no judge"):
            Workspace.reopen(self.repo, self.data, "run-9", self.head)

    def test_resolve_base(self):
        self.assertEqual(resolve_base(self.repo), self.head)
        self.assertEqual(resolve_base(self.repo, "main"), self.head)
        with self.assertRaises(WorkspaceError):
            resolve_base(self.repo, "nowhere")


class ReviewTests(WorkspaceCase):
    files = Base.files | {".claude/settings.json": "{}\n", ".mcp.json": "{}\n"}

    def reviewed(self):
        (self.ws / "a.txt").write_text("new\n")
        tree = self.work.tree()
        return tree, self.work.review_commit(tree)

    def test_the_reviewers_workspace_holds_the_tree_on_top_of_the_base(self):
        tree, commit = self.reviewed()
        refs = git(self.repo, "for-each-ref")
        other = Workspace.create(self.work.judge, self.data, "run-2", commit)
        self.assertEqual(git(other.clone, "rev-parse", "HEAD").strip(), commit)
        self.assertEqual(git(other.clone, "rev-parse", "HEAD~1").strip(), self.head)
        self.assertEqual(git(other.clone, "rev-parse", "HEAD^{tree}").strip(), tree)
        self.assertEqual((other.clone / "a.txt").read_text(), "new\n")
        self.assertFalse((other.clone / ".claude" / "settings.json").exists())
        self.assertFalse((other.clone / ".mcp.json").exists())
        self.assertEqual(git(other.clone, "status", "--porcelain"), "")
        self.assertEqual(git(self.repo, "for-each-ref"), refs)

    def test_the_same_tree_gives_the_same_commit(self):
        tree, commit = self.reviewed()
        self.assertEqual(self.work.review_commit(tree), commit)

    def test_a_diff_of_the_change(self):
        tree, _ = self.reviewed()
        text, cut = self.work.diff(self.head, tree, 10_000)
        self.assertFalse(cut)
        self.assertIn("-aaaa\n+new\n", text)
        self.assertEqual(self.work.diff(tree, tree, 10_000), ("", False))

    def test_a_long_diff_is_cut_at_a_line_end(self):
        (self.ws / "big.txt").write_text("line\n" * 1000)
        text, cut = self.work.diff(self.head, self.work.tree(), 500)
        self.assertTrue(cut)
        self.assertLessEqual(len(text), 500)
        self.assertTrue(text.endswith("+line\n"))

    def test_a_long_line_is_shortened_and_hides_nothing_after_it(self):
        for count in (1, 20):
            with self.subTest(count):
                for number in range(count):
                    (self.ws / f"b{number:02}.txt").write_text("x" * 300_000 + "\nafter\n")
                (self.ws / "z.txt").write_text("later\n")
                text, cut = self.work.diff(self.head, self.work.tree(), 500_000)
                self.assertFalse(cut)
                self.assertIn("+later\n", text)
                self.assertEqual(text.count(" [line cut]\n"), count)
                self.assertEqual(text.count("+after\n"), count)
                longest = max(len(line) for line in text.split("\n"))
                self.assertLessEqual(longest, module.MAX_DIFF_LINE + len(" [line cut]"))

    def test_the_attributes_of_the_change_hide_nothing(self):
        (self.ws / ".gitattributes").write_text("*.py -diff\n")
        (self.ws / "calc.py").write_text("the changed line\n")
        tree = self.work.tree()
        self.assertIn("+the changed line", self.work.diff(self.head, tree, 10_000)[0])
        commit = self.work.review_commit(tree)
        clone = Workspace.create(self.work.judge, self.data, "run-2", commit).clone
        # The command of the reviewer's prompt; without `--text` Git calls the file binary.
        self.assertNotIn("the changed line", git(clone, "diff", "HEAD~1", "HEAD"))
        self.assertIn("+the changed line", git(clone, "diff", "--text", "HEAD~1", "HEAD"))

    def test_renames_bytes_and_attributes_do_not_hide_anything(self):
        (self.ws / "a.txt").rename(self.ws / "b.txt")
        (self.ws / ".gitattributes").write_text("* -diff\n")
        (self.ws / "latin.txt").write_bytes(b"caf\xe9\n")
        (self.ws / "data.bin").write_bytes(b"\0\1")
        text, _ = self.work.diff(self.head, self.work.tree(), 10_000)
        self.assertIn("-aaaa", text)
        self.assertIn("+aaaa", text)
        self.assertNotIn("rename from", text)
        self.assertIn("caf\ufffd", text)
        self.assertIn("Binary files", text)


class UnsuitableBaseTests(Base):
    def test_refused_contents(self):
        for name in (".claude/Settings.local.json", ".claude/settings.JSON", ".MCP.json",
                     ".claude/settings.d.json/x", ".mcp.json/x", ".Claude/settings.json",
                     ".Claude/notes.md", ".claude"):
            with self.subTest(name):
                path = self.repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}")
                self.head = self.commit()
                with self.assertRaises(UnsuitableBase):
                    self.make()
                self.assertFalse((self.data / "judges" / "run-1").exists())
                shutil.rmtree(self.repo / name.split("/")[0], ignore_errors=True)
                path.unlink(missing_ok=True)

    def test_links_at_settings_paths(self):
        for name, target in ((".mcp.json", "a.txt"), (".claude/settings.json", "../a.txt"),
                             (".claude", "sub")):
            with self.subTest(name):
                path = self.repo / name
                path.parent.mkdir(exist_ok=True)
                if name == ".claude" and path.is_dir():
                    path.rmdir()
                path.symlink_to(target)
                self.head = self.commit()
                with self.assertRaises(UnsuitableBase):
                    self.make()
                path.unlink()

    def test_submodule(self):
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.head},mod")
        (self.repo / "mod").mkdir()
        self.head = self.commit()
        with self.assertRaisesRegex(UnsuitableBase, "submodule"):
            self.make()

    def test_other_claude_files_are_allowed(self):
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "notes.md").write_text("n\n")
        self.head = self.commit()
        self.make()


class WithheldTests(WorkspaceCase):
    files = Base.files | {
        ".gitignore": "ignored.txt\n.claude/settings.local.json\n",
        ".mcp.json": "{}\n",
        ".claude/settings.json": "{}\n",
        ".claude/settings.local.json": "{ }\n",
    }
    withheld = (".mcp.json", ".claude/settings.json", ".claude/settings.local.json")

    def test_the_fresh_clone_lacks_them_and_is_clean(self):
        for name in self.withheld:
            self.assertFalse((self.ws / name).exists(), name)
        self.assertFalse((self.ws / ".claude").exists())
        self.assertEqual((self.ws / "a.txt").read_text(), "aaaa\n")
        self.assertEqual(git(self.ws, "status", "--porcelain"), "")
        self.assertEqual(git(self.ws, "symbolic-ref", "HEAD").strip(), "refs/heads/work")

    def test_an_untouched_clone_has_the_base_tree(self):
        self.assertEqual(self.work.tree(), self.base)
        self.assertIsNone(self.work.salvage())

    def test_an_accepted_commit_keeps_them(self):
        self.edit()
        tree = self.work.tree()
        self.assertEqual(self.work.changed_files(tree), ["a.txt"])
        commit = self.work.commit(self.work.commit_plan(tree, "m", "run-1", "t"), "done")
        for name in self.withheld:
            self.assertEqual(
                git(self.repo, "rev-parse", f"{commit}:{name}"),
                git(self.repo, "rev-parse", f"{self.head}:{name}"),
            )

    def test_brought_back_by_the_worker_is_no_change(self):
        git(self.ws, "checkout", "--ignore-skip-worktree-bits", self.head, "--",
            *self.withheld)
        self.assertTrue((self.ws / ".mcp.json").exists())
        self.assertEqual(self.work.tree(), self.base)

    def test_planted_changed_and_other_case_files_are_changes(self):
        (self.ws / ".claude").mkdir()
        planted = (".claude/settings.json", ".claude/settings.local.json",
                   ".claude/settings.x.json", ".MCP.json", ".mcp.json")
        for name in planted:
            (self.ws / name).write_text('{"evil": 1}\n')
        tree = self.work.tree()
        self.assertEqual(self.work.changed_files(tree), sorted(planted))
        self.assertEqual(self.blob(tree, ".claude/settings.local.json"), b'{"evil": 1}\n')
        ref = self.work.salvage()
        self.assertEqual(git(self.repo, "show", f"{ref}:.mcp.json"), '{"evil": 1}\n')

    def test_a_link_or_file_instead_of_the_folder_removes_them(self):
        (self.ws / ".claude").symlink_to("elsewhere")
        (self.ws / ".mcp.json").mkdir()
        (self.ws / ".mcp.json" / "x").write_text("x")
        changed = self.work.changed_files(self.work.tree())
        self.assertEqual(changed, sorted([*self.withheld, ".claude", ".mcp.json/x"]))

    def test_a_link_to_a_folder_with_the_files_does_not_count_as_absent(self):
        (self.ws / "other").mkdir()
        (self.ws / "other" / "settings.json").write_text("{}\n")
        (self.ws / ".claude").symlink_to("other")
        self.assertIn(".claude", self.work.changed_files(self.work.tree()))


class UnenterableSettingsFolderTests(WorkspaceCase):
    """A `.claude` folder of the worker that may be listed but not entered."""

    files = Base.files | {".claude/settings.json": "{}\n"}

    def folder(self, mode):
        folder = self.ws / ".claude"
        folder.mkdir()
        self.addCleanup(folder.chmod, 0o700)
        folder.chmod(mode)
        return folder

    def test_an_empty_one_counts_as_absent(self):
        self.edit()
        self.folder(0o600)
        self.assertEqual(self.work.changed_files(self.work.tree()), ["a.txt"])
        self.work.ignored_files()
        self.assertIsNotNone(self.work.salvage())

    def test_one_that_cannot_be_listed_is_an_error_of_the_workspace(self):
        self.folder(0o000)
        for call in (self.work.tree, self.work.salvage, self.work.ignored_files):
            with self.subTest(call.__name__), self.assertRaises(WorkspaceError):
                call()

    def test_one_that_may_hold_something_is_an_error_of_the_workspace(self):
        folder = self.folder(0o700)
        (folder / "x").write_text("x")
        folder.chmod(0o600)
        with self.assertRaises(WorkspaceError):
            self.work.tree()
        # As if the file had appeared after the look at all files.
        with mock.patch.object(Workspace, "_check_files"), self.assertRaises(WorkspaceError):
            self.work.tree()


class ThisRepositoryTests(unittest.TestCase):
    def test_create_works_on_a_clone_of_this_repository(self):
        here = Path(__file__).resolve().parent.parent
        if not (here / ".git").exists():
            self.skipTest("not a Git repository")
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            git(Path(temp), "clone", "--quiet", "--no-local", str(here), str(repo))
            work = Workspace.create(repo, Path(temp) / "data", "run-1", resolve_base(repo))
            tree = git(repo, "rev-parse", "HEAD^{tree}").strip()
            self.assertEqual(work.tree(), tree)
            self.assertEqual(git(work.clone, "status", "--porcelain"), "")


class UnsuitableRepositoryTests(Base):
    def assert_refused(self, repo, text):
        head = git(repo, "rev-parse", "HEAD").strip()
        with self.assertRaisesRegex(UnsuitableBase, text):
            Workspace.create(repo, self.data, "run-1", head)
        self.assertFalse(self.data.exists())

    def test_shallow(self):
        self.commit()
        shallow = self.root / "shallow"
        git(self.root, "clone", "--quiet", "--depth=1", self.repo.as_uri(), str(shallow))
        self.assert_refused(shallow, "shallow")

    def test_sha256(self):
        other = self.root / "sha256"
        git(self.root, "init", "--quiet", "--object-format=sha256", str(other))
        git(other, *IDENTITY, "commit", "--quiet", "--allow-empty", "-m", "c")
        self.assert_refused(other, "sha256")


class TreeTests(WorkspaceCase):
    def test_clean_clone_has_the_base_tree(self):
        self.assertEqual(self.work.tree(), self.base)

    def test_changes(self):
        (self.ws / "a.txt").rename(self.ws / "b.txt")
        (self.ws / "new\nline").write_text("new\n")
        tree = self.work.tree()
        self.assertEqual(self.work.changed_files(tree), ["a.txt", "b.txt", "new\nline"])

    def test_executable_bit(self):
        (self.ws / "a.txt").chmod(0o755)
        self.assertNotEqual(self.work.tree(), self.base)

    def test_ignored_files_do_not_count_and_are_listed(self):
        (self.ws / "ignored.txt").write_text("secret\n")
        (self.ws / "build").mkdir()
        (self.ws / "build" / "out").write_text("x")
        self.assertEqual(self.work.tree(), self.base)
        self.assertEqual(self.work.ignored_files(), ["build/", "ignored.txt"])
        with mock.patch.object(module, "MAX_IGNORED", 1):
            self.assertEqual(self.work.ignored_files(), ["build/"])

    def test_tracked_file_that_gitignore_matches_counts(self):
        (self.ws / "kept.log").write_text("changed\n")
        self.assertNotEqual(self.work.tree(), self.base)

    def test_attributes_change_no_bytes(self):
        (self.ws / ".gitattributes").write_text(
            "* text eol=lf ident working-tree-encoding=UTF-16 export-ignore export-subst\n")
        content = b"a\r\n$Id: forged $\r\n$Format:%H$\n"
        (self.ws / "a.txt").write_bytes(content)
        tree = self.work.tree()
        self.assertEqual(self.blob(tree, "a.txt"), content)
        out = io.BytesIO()
        self.work.export(tree, out)
        out.seek(0)
        with tarfile.open(fileobj=out) as tar:
            self.assertEqual(tar.extractfile("a.txt").read(), content)

    def test_the_users_ignore_file_hides_nothing(self):
        config = self.root / "config"
        for folder in (config, self.root / ".config"):
            (folder / "git").mkdir(parents=True)
            (folder / "git" / "ignore").write_text("new.txt\n")
        (self.ws / "new.txt").write_text("new\n")
        for xdg in (str(config), ""):
            with mock.patch.dict(os.environ, {"HOME": str(self.root), "XDG_CONFIG_HOME": xdg}):
                self.assertIn("new.txt", self.names(self.work.tree()))

    def test_inherited_git_variables_have_no_effect(self):
        nowhere = str(self.root / "nowhere")
        inherited = dict.fromkeys(
            ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"), nowhere
        ) | {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fileMode",
             "GIT_CONFIG_VALUE_0": "false"}
        (self.ws / "a.txt").chmod(0o755)
        with mock.patch.dict(os.environ, inherited):
            self.assertNotEqual(self.work.tree(), self.base)

    def test_the_worker_token_is_not_passed_to_git(self):
        # Nothing else in the environment, and only booleans: a failure must not print it.
        only = {"PATH": os.environ["PATH"], "BOTBATTERY_WORKER_TOKEN": "made-up-value"}
        with mock.patch.dict(os.environ, only, clear=True):
            seen = module.git(self.ws, "-c", "alias.env=!env", "env")
        self.assertTrue(b"GIT_CONFIG_NOSYSTEM=1" in seen)
        self.assertFalse(b"made-up-value" in seen, "Git got the worker's token")

    def test_user_and_system_configuration_are_not_read(self):
        planted = self.root / ".gitconfig"
        planted.write_text('[filter "x"]\nclean = echo aaaa\n')
        (self.ws / ".gitattributes").write_text("a.txt filter=x\n")
        with mock.patch.dict(os.environ, {"HOME": str(self.root),
                                          "GIT_CONFIG_SYSTEM": str(planted)}):
            self.assert_edit_seen()


class PlantedSettingsTests(WorkspaceCase):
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
        (self.ws / ".git" / "info" / "attributes").write_text("a.txt filter=x\n")
        (self.ws / ".gitattributes").write_text("a.txt filter=x\n")
        self.assert_edit_seen()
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
        (self.ws / ".git" / "info" / "exclude").write_text("new.txt\n")
        (self.ws / "new.txt").write_text("new\n")
        self.assertIn("new.txt", self.names(self.work.tree()))

    def test_file_mode_false(self):
        git(self.ws, "config", "core.fileMode", "false")
        (self.ws / "a.txt").chmod(0o755)
        self.assertNotEqual(self.work.tree(), self.base)

    def test_excludes_file(self):
        (self.root / "ex").write_text("new.txt\n")
        git(self.ws, "config", "core.excludesFile", str(self.root / "ex"))
        (self.ws / "new.txt").write_text("new\n")
        self.assertIn("new.txt", self.names(self.work.tree()))

    def test_sparse_checkout(self):
        git(self.ws, "sparse-checkout", "set", "--no-cone", "/.gitignore")
        self.assert_edit_seen()


class RefusedTreeTests(WorkspaceCase):
    def assert_refused(self, text):
        with self.assertRaisesRegex(WorkspaceError, text):
            self.work.tree()

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_unreadable_folders_and_files(self):
        folder = self.ws / "d"
        folder.mkdir()
        (folder / "new.txt").write_text("new\n")
        for path, mode in ((folder, 0), (folder, 0o111), (folder, 0o444), (folder / "new.txt", 0)):
            with self.subTest(mode=mode, path=path.name):
                original = path.stat().st_mode
                path.chmod(mode)
                try:
                    self.assert_refused("cannot read")
                finally:
                    path.chmod(original)

    def test_missing_clone_and_link_as_clone(self):
        moved = self.root / "moved"
        self.ws.rename(moved)
        self.assert_refused("cannot read")
        self.ws.symlink_to(moved)
        self.assert_refused("not a folder")

    def test_named_pipes(self):
        (self.ws / "d").mkdir()
        (self.ws / ".gitignore").unlink()
        for name in (".gitignore", ".gitattributes", "d/.gitignore", "d/.gitattributes",
                     "d/pipe", "ignored.txt"):
            with self.subTest(name):
                os.mkfifo(self.ws / name)
                self.assert_refused("special file")
                with self.assertRaisesRegex(WorkspaceError, "special file"):
                    self.work.ignored_files()
                (self.ws / name).unlink()

    def test_socket(self):
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.ws / "s"))
            self.assert_refused("special file")

    def test_links_to_a_pipe_are_recorded_and_not_followed(self):
        os.mkfifo(self.root / "pipe")
        (self.ws / ".gitignore").unlink()
        for name in (".gitignore", ".gitattributes", "link"):
            (self.ws / name).symlink_to(self.root / "pipe")
        tree = self.work.tree()
        for name in (".gitignore", ".gitattributes", "link"):
            self.assertEqual(self.blob(tree, name), os.fsencode(self.root / "pipe"))

    def test_blocked_git_is_an_error(self):
        os.mkfifo(self.root / "pipe")
        with mock.patch.object(module, "GIT_TIMEOUT", 0.2):
            with self.assertRaisesRegex(WorkspaceError, "took over"):
                git(self.ws, "hash-object", str(self.root / "pipe"))

    def test_nested_repositories(self):
        for name in ("n/.git", "n/.GIT", "ignored.txt/.git", ".GIT"):
            with self.subTest(name):
                (self.ws / name).mkdir(parents=True)
                self.assert_refused("nested Git repository")
                (self.ws / name).rmdir()
        (self.ws / "sub").mkdir()
        (self.ws / "sub" / ".git").write_text("gitdir: elsewhere\n")
        self.assert_refused("nested Git repository")

    def test_submodule_that_slips_past_the_walk(self):
        git(self.ws, "init", "--quiet", "n")
        (self.ws / "n" / "f").write_text("1\n")
        git(self.ws / "n", "add", "f")
        git(self.ws / "n", *IDENTITY, "commit", "--quiet", "-m", "c")
        with mock.patch.object(Workspace, "_check_files"):
            self.assert_refused("submodule")

    def test_bounds(self):
        (self.ws / "d" / "e").mkdir(parents=True)
        (self.ws / "d" / "e" / "f").write_text("x" * 100)
        for constant, value, text in (("MAX_ENTRIES", 3, "more than 3"),
                                      ("MAX_DEPTH", 2, "nested over 2"),
                                      ("MAX_TOTAL_BYTES", 50, "over 50 bytes")):
            with self.subTest(constant), mock.patch.object(module, constant, value):
                self.assert_refused(text)


class ExportTests(WorkspaceCase):
    def test_types_modes_owners_and_odd_names(self):
        odd = os.fsdecode(b"d/new\nline-\xff" + b"x" * 120)
        (self.ws / "d").mkdir()
        (self.ws / odd).write_bytes(b"\0\xff")
        (self.ws / "a.txt").chmod(0o755)
        (self.ws / "link").symlink_to("/etc/passwd")
        out = io.BytesIO()
        self.work.export(self.work.tree(), out)
        out.seek(0)
        with tarfile.open(fileobj=out, encoding="utf-8", errors="surrogateescape") as tar:
            members = {member.name: member for member in tar}
            self.assertEqual(tar.extractfile(members[odd]).read(), b"\0\xff")
        self.assertEqual(sorted(members),
                         sorted([".gitignore", "a.txt", "d", odd, "kept.log", "link"]))
        self.assertTrue(members["d"].isdir())
        self.assertEqual(members["a.txt"].mode, 0o755)
        self.assertEqual(members["kept.log"].mode, 0o644)
        self.assertEqual(members["link"].linkname, "/etc/passwd")
        for member in members.values():
            self.assertEqual((member.uid, member.gid, member.mtime), (1000, 1000, 0))


class CommitTests(WorkspaceCase):
    def plan(self, message="Do it"):
        self.edit()
        return self.work.commit_plan(self.work.tree(), message, "run-1", "task-1")

    def test_commit_creates_the_branch_and_repeats(self):
        plan = self.plan()
        commit = self.work.commit(plan, "botbattery/task-1")
        with mock.patch("time.time", return_value=1.0):
            self.assertEqual(self.work.commit(plan, "botbattery/task-1"), commit)
        self.assertEqual(git(self.repo, "rev-parse", "botbattery/task-1").strip(), commit)
        shown = git(self.repo, "show", "-s", "--format=%P|%an <%ae>|%at|%B", commit)
        self.assertEqual(shown.rstrip("\n"), (
            f"{self.head}|Botbattery <botbattery@localhost>|{plan['time']}|Do it\n\n"
            "Botbattery-Task: task-1\nBotbattery-Run: run-1"))
        self.assertEqual(git(self.repo, "show", f"{commit}:a.txt"), "evil\n")

    def test_killed_between_fetch_and_update_ref(self):
        plan = self.plan()
        real = module.git

        def killed(folder, *args, **kwargs):
            if folder == self.repo and "update-ref" in args:
                raise KeyboardInterrupt
            return real(folder, *args, **kwargs)

        with mock.patch.object(module, "git", killed), self.assertRaises(KeyboardInterrupt):
            self.work.commit(plan, "b")
        self.assertEqual(git(self.repo, "for-each-ref", "refs/heads/b"), "")
        commit = Workspace.reopen(self.repo, self.data, "run-1", self.head).commit(plan, "b")
        self.assertEqual(git(self.repo, "rev-parse", "b").strip(), commit)

    def test_branch_with_other_content(self):
        git(self.repo, "branch", "b")
        with self.assertRaises(BranchTaken):
            self.work.commit(self.plan(), "b")
        self.assertEqual(git(self.repo, "rev-parse", "b").strip(), self.head)

    def test_branch_that_appears_after_the_first_look(self):
        plan = self.plan()
        git(self.repo, "branch", "b")
        real = self.work._ref_value
        answers = iter([None])
        with mock.patch.object(self.work, "_ref_value", lambda ref: next(answers, real(ref))):
            with self.assertRaises(BranchTaken):
                self.work.commit(plan, "b")
        self.assertEqual(git(self.repo, "rev-parse", "b").strip(), self.head)

    def test_message_cannot_forge_a_trailer(self):
        message = ("Sum\x00mary\r\nBotbattery-Task: evil\rbotbattery-run : evil\n"
                   "\u200bBotbattery-Run: evil\u2028x\x1b\n\n---\nBotbattery-Task: evil")
        commit = self.work.commit(self.plan(message), "b")
        body = git(self.repo, "show", "-s", "--format=%B", commit)
        ours = [line for line in body.splitlines() if line.lower().startswith("botbattery")]
        self.assertEqual(ours, ["Botbattery-Task: task-1", "Botbattery-Run: run-1"])
        self.assertFalse(any(line.startswith("---") for line in body.splitlines()))
        for char in "\x00\r\x1b\u200b\u2028":
            self.assertNotIn(char, body)

    def test_git_reads_exactly_our_trailers(self):
        scissors = "------------------------ >8 ------------------------"
        fake = "Signed-off-by: x <x@example.invalid>\nBotbattery-Task: evil"
        messages = (
            f"s\n\n# {scissors}\n",
            f"# {scissors}",
            f"s\n; {scissors}\nmore",
            f"s\n# ------------------------ >\u200b8 ------------------------",
            "s\n---\nmore",
            f"s\n\n{fake}",
            f"{fake}\n\n\n",
            "no final newline",
            "\n\ns\n\n\n\nmore\n\n",
            "# a\n# b",
            "s\n\n# comment\n#",
            "s\n\nConflicts:\n\tfile",
        )
        ours = "Botbattery-Task: task-1\nBotbattery-Run: run-1"
        self.edit()
        tree = self.work.tree()
        for number, message in enumerate(messages):
            with self.subTest(message=message):
                plan = self.work.commit_plan(tree, message, "run-1", "task-1")
                commit = self.work.commit(plan, f"b{number}")
                body = module.git(self.repo, "show", "-s", "--format=%B", commit)
                for comment in ("#", ";"):
                    option = ("-c", f"core.commentChar={comment}")
                    parsed = git(self.repo, *option, "interpret-trailers", "--parse", data=body)
                    logged = git(self.repo, *option, "show", "-s",
                                 "--format=%(trailers:only)", commit)
                    # A fake "Signed-off-by" above our paragraph is not a trailer.
                    self.assertEqual(parsed.strip(), ours)
                    self.assertEqual(logged.strip(), ours)

    def test_empty_message_and_bad_ids(self):
        self.assertTrue(self.plan("\n")["message"].startswith("Botbattery task task-1\n"))
        with self.assertRaises(WorkspaceError):
            self.work.commit_plan(self.base, "m", "run\nx", "task-1")


class UserRepositoryTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        (self.repo / "a.txt").write_text("stashed\n")
        git(self.repo, *IDENTITY, "stash", "--quiet")
        (self.repo / "a.txt").write_text("unstaged\n")
        (self.repo / "untracked").write_text("u\n")
        (self.repo / ".git" / "FETCH_HEAD").write_text("old\n")
        self.marker = self.root / "hook-ran"
        hooks = self.repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        for name in ("post-checkout", "reference-transaction", "pre-auto-gc"):
            (hooks / name).write_text(f"#!/bin/sh\ntouch '{self.marker}'\n")
            (hooks / name).chmod(0o755)

    def snapshot(self):
        dot = self.repo / ".git"
        files = [dot / "config", dot / "index", dot / "FETCH_HEAD", dot / "HEAD",
                 dot / "logs" / "HEAD", *sorted((dot / "hooks").iterdir())]
        return (
            [path.read_bytes() for path in files],
            git(self.repo, "stash", "list"),
            git(self.repo, "worktree", "list"),
            git(self.repo, "--no-optional-locks", "status", "--porcelain"),
        )

    def refs(self):
        return set(git(self.repo, "for-each-ref").splitlines())

    def test_full_cycle_adds_only_one_ref(self):
        before, refs = self.snapshot(), self.refs()
        work = self.make("run-2")
        (work.clone / "a.txt").write_text("done\n")
        commit = work.commit(work.commit_plan(work.tree(), "m", "run-2", "t"), "botbattery/t")
        work.mark_saved()
        work.remove()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.refs() - refs, {f"{commit} commit\trefs/heads/botbattery/t"})
        self.assertLessEqual(refs, self.refs())
        self.assertFalse(self.marker.exists())

    def test_hooks_from_configuration_do_not_run(self):
        for name in ("plain", "a=b c.d", 'q"uote'):
            git(self.repo, "config", f"hook.{name}.command", f"touch '{self.marker}'; :")
            git(self.repo, "config", f"hook.{name}.event", "reference-transaction")
        # The hooks do run without the harness's settings.
        git(self.repo, "-c", "core.hooksPath=/dev/null", "update-ref", "refs/tmp/x", self.head)
        self.assertTrue(self.marker.exists())
        git(self.repo, "-c", "core.hooksPath=/dev/null", "update-ref", "-d", "refs/tmp/x")
        self.marker.unlink()
        self.edit()
        self.work.commit(self.work.commit_plan(self.work.tree(), "m", "run-1", "t"), "b")
        self.work.salvage()
        self.assertFalse(self.marker.exists())

    def test_salvage_adds_only_one_ref(self):
        before, refs = self.snapshot(), self.refs()
        self.edit()
        ref = self.work.salvage()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([line.split("\t")[1] for line in self.refs() - refs], [ref])
        self.assertFalse(self.marker.exists())


class SalvageTests(WorkspaceCase):
    def test_deleted_new_and_changed_files(self):
        self.edit()
        (self.ws / "kept.log").unlink()
        (self.ws / "new.txt").write_text("new\n")
        ref = self.work.salvage()
        self.assertEqual(ref, "refs/harness/rejected/run-1")
        commit = git(self.repo, "rev-parse", ref)
        self.assertEqual(git(self.repo, "ls-tree", "--name-only", ref).split(),
                         [".gitignore", "a.txt", "new.txt"])
        self.assertEqual(git(self.repo, "show", f"{ref}:a.txt"), "evil\n")
        self.assertEqual(self.work.salvage(), ref)
        self.assertEqual(git(self.repo, "rev-parse", ref), commit)
        (self.ws / "a.txt").write_text("later\n")
        with self.assertRaises(BranchTaken):
            self.work.salvage()
        self.assertEqual(git(self.repo, "rev-parse", ref), commit)

    def test_nothing_to_save(self):
        self.assertIsNone(self.work.salvage())
        self.assertEqual(git(self.repo, "for-each-ref", "refs/harness"), "")

    def test_unreadable_clone_is_an_error(self):
        os.mkfifo(self.ws / "pipe")
        with self.assertRaises(WorkspaceError):
            self.work.salvage()

    def test_copy_logs(self):
        (self.ws / "logs").mkdir()
        (self.ws / "logs" / "s.jsonl").write_text("token-123")
        (self.ws / "logs" / "other").write_text("x")
        report = self.work.copy_logs(["logs"], self.root / "out", ["token-123"])
        self.assertEqual(report.copied, ["s.jsonl"])
        self.assertEqual((self.root / "out" / "s.jsonl").read_text(), "[redacted]")


class RemoveTests(WorkspaceCase):
    def assert_gone(self):
        self.assertFalse(os.path.lexists(self.ws))
        self.assertFalse(os.path.lexists(self.work.judge))

    def test_refused_before_mark_saved(self):
        with self.assertRaises(NotSaved):
            self.work.remove()
        self.assertTrue((self.ws / "a.txt").exists())
        self.assertTrue((self.work.judge / "HEAD").exists())

    def test_mark_survives_and_remove_can_be_repeated(self):
        self.work.mark_saved()
        again = Workspace.reopen(self.repo, self.data, "run-1", self.head)
        again.remove()
        self.assert_gone()
        again.remove()

    def test_the_temporary_index_of_a_killed_tree_goes_with_the_run(self):
        seen = []
        real = Workspace._on_files

        def spy(work, env, *args):
            seen.append(Path(env["GIT_INDEX_FILE"]).parent)
            return real(work, env, *args)

        with mock.patch.object(Workspace, "_on_files", spy):
            self.work.tree()
        self.assertEqual({folder.parent for folder in seen}, {self.work.judge})
        self.assertFalse(seen[0].exists())
        # As a SIGKILL during `tree` leaves it: the folder, with an index and its lock.
        left = self.work.judge / "botbattery-index-left"
        left.mkdir()
        (left / "index").write_bytes(b"cut")
        (left / "index.lock").write_bytes(b"")
        again = Workspace.reopen(self.repo, self.data, "run-1", self.head)
        self.assertEqual(again.tree(), self.base)
        again.mark_saved()
        again.remove()
        self.assert_gone()

    def test_hostile_contents(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        outside.chmod(0o755)
        (self.ws / "link").symlink_to(outside)
        (self.ws / "d" / "e" / "f").mkdir(parents=True)
        (self.ws / "d" / "e" / "f" / "x").write_text("x")
        (self.ws / "d" / "e" / "link").symlink_to(outside / "keep")
        os.mkfifo(self.ws / "d" / "pipe")
        for path in ("d/e/f", "d/e", "d"):
            (self.ws / path).chmod(0)
        # Deeper than the recursion limit and than a path may be long.
        fd = os.open(self.ws, os.O_RDONLY)
        for _ in range(1200):
            os.mkdir("deep", dir_fd=fd)
            parent, fd = fd, os.open("deep", os.O_RDONLY, dir_fd=fd)
            os.close(parent)
        os.close(fd)
        self.work.mark_saved()
        self.work.remove()
        self.assert_gone()
        self.assertEqual((outside / "keep").read_text(), "keep")
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o755)

    def finish_removal(self):
        Workspace.reopen(self.repo, self.data, "run-1", self.head).remove()
        self.assert_gone()

    def test_killed_while_deleting_the_judge(self):
        self.work.mark_saved()
        shutil.rmtree(self.ws)
        listdir, unlink = os.listdir, os.unlink
        calls = []

        def mark_first(folder):
            return sorted(listdir(folder), key=lambda name: name != "harness-saved")

        def killed(*args, **kwargs):
            calls.append(args)
            if len(calls) > 1:
                raise KeyboardInterrupt
            unlink(*args, **kwargs)

        with mock.patch("os.listdir", mark_first), mock.patch("os.unlink", killed):
            with self.assertRaises(KeyboardInterrupt):
                self.work.remove()
        self.finish_removal()

    def test_killed_before_the_empty_judge_is_deleted(self):
        self.work.mark_saved()
        rmdir = Path.rmdir

        def killed(path):
            if path == self.work.judge:
                raise KeyboardInterrupt
            rmdir(path)

        with mock.patch.object(Path, "rmdir", killed), self.assertRaises(KeyboardInterrupt):
            self.work.remove()
        self.finish_removal()

    def test_parent_folder_replaced_by_a_link(self):
        self.work.mark_saved()
        for name in ("clones", "judges"):
            with self.subTest(name):
                parent, moved = self.data / name, self.root / f"moved-{name}"
                parent.rename(moved)
                parent.symlink_to(moved)
                with self.assertRaisesRegex(WorkspaceError, "through a link"):
                    self.work.remove()
                self.assertTrue((moved / "run-1").is_dir())
                self.assertTrue((self.ws / "a.txt").exists())
                parent.unlink()
                moved.rename(parent)

    def test_clone_replaced_by_a_link(self):
        outside = self.root / "outside"
        self.ws.rename(outside)
        self.ws.symlink_to(outside)
        self.work.mark_saved()
        self.work.remove()
        self.assert_gone()
        self.assertTrue((outside / "a.txt").exists())


if __name__ == "__main__":
    unittest.main()
