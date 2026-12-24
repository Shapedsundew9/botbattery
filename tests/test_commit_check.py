import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import commit_check


def clean_env() -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


class RepoTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.repo = self.temp / "repo"
        self.repo.mkdir()
        env = clean_env()
        env["GIT_CEILING_DIRECTORIES"] = str(self.temp)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("init", "--quiet", "--template=", "--initial-branch=main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def write(self, name: str, text: str = "content\n") -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, *names: str) -> str:
        for name in names:
            self.write(name)
        self.git("add", "--all", "--force")
        self.git("commit", "--quiet", "--allow-empty", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def check(self, *args: str, cwd: Path | None = None) -> tuple[int, list[str], str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.chdir(cwd or self.repo), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = commit_check.main(list(args))
        return code, out.getvalue().splitlines(), err.getvalue()

    def assert_offences(self, expected_paths: list[str], *args: str) -> None:
        code, lines, err = self.check(*args)
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(sorted(line.rsplit(": ", 1)[0] for line in lines), sorted(expected_paths))

    def assert_clean(self, count: int, *args: str) -> None:
        code, lines, err = self.check(*args)
        self.assertEqual((code, len(lines), err), (0, 1, ""), lines)
        self.assertIn(f" {count} changed path(s)", lines[0])

    def assert_error(self, *args: str, cwd: Path | None = None) -> None:
        code, lines, err = self.check(*args, cwd=cwd)
        self.assertEqual((code, lines), (2, []))
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertNotIn("Traceback", err)


class PathTests(RepoTestCase):
    def test_clean_commit_names_hash_and_count(self) -> None:
        self.commit("start")
        head = self.commit("a.txt", "src/b.txt")
        self.assert_clean(2)
        self.assertIn(head[:12], self.check()[1][0])

    def test_each_forbidden_directory(self) -> None:
        self.commit("start")
        for directory in commit_check.FORBIDDEN:
            with self.subTest(directory):
                self.commit(f"{directory}/deep/file")
                self.assert_offences([f"{directory}/deep/file"])

    def test_forbidden_name_as_a_file(self) -> None:
        self.commit("scratchpad")
        self.assert_offences(["scratchpad"])

    def test_look_alike_names_are_allowed(self) -> None:
        self.commit("scratchpad-notes.md", "docs/scratchpad/x", ".shared2/y")
        self.assert_clean(3)

    def test_first_commit_is_checked(self) -> None:
        self.commit(".shared/a", "ok")
        self.assert_offences([".shared/a"])

    def test_deleted_file(self) -> None:
        self.commit(".devcontainer/a", "keep")
        (self.repo / ".devcontainer/a").unlink()
        self.commit()
        self.assert_offences([".devcontainer/a"])

    def test_mode_change(self) -> None:
        self.commit(".shared/run")
        (self.repo / ".shared/run").chmod(0o755)
        self.commit()
        self.assert_offences([".shared/run"])

    def test_pure_rename_out_of_and_into_forbidden_directory(self) -> None:
        self.commit(".shared/a")
        self.git("config", "diff.renames", "true")
        self.git("mv", ".shared/a", "moved")
        self.commit()
        self.assert_offences([".shared/a"])
        (self.repo / ".botbattery").mkdir()
        self.git("mv", "moved", ".botbattery/a")
        self.commit()
        self.assert_offences([".botbattery/a"])

    def test_several_offences_give_one_line_each(self) -> None:
        self.commit(".shared/a", "scratchpad/b", ".botbattery/c", "fine")
        self.assert_offences([".shared/a", "scratchpad/b", ".botbattery/c"])

    def test_unusual_names_are_one_line_each(self) -> None:
        self.commit("scratchpad/a b", "scratchpad/é", "scratchpad/new\nline", os.fsdecode(b"scratchpad/bad\xff"))
        self.assert_offences(["scratchpad/a b", "scratchpad/é", "scratchpad/new\\nline", "scratchpad/bad\\xff"])

    def test_unusual_names_can_be_expected(self) -> None:
        names = ["a b", "é", "new\nline", os.fsdecode(b"bad\xff")]
        self.commit(*names)
        self.assert_clean(4, *(part for name in names for part in ("--expect", name)))

    def test_gitlink_change_with_submodules_ignored(self) -> None:
        first = self.commit("start")
        second = self.commit("more")
        for target in (first, second):
            self.git("update-index", "--add", "--cacheinfo", f"160000,{target},scratchpad")
            self.git("commit", "--quiet", "-m", "gitlink")
        self.git("config", "diff.ignoreSubmodules", "all")
        # diff-tree ignores the setting above, but obeys this one.
        self.write(".gitmodules", '[submodule "s"]\n\tpath = scratchpad\n\turl = ./s\n\tignore = all\n')
        self.assert_offences(["scratchpad"])

    def test_git_dir_and_work_tree_do_not_redirect_the_check(self) -> None:
        self.commit(".shared/a")
        other = self.temp / "other"
        self.git("init", "--quiet", "--template=", str(other))
        identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false")
        self.git("-C", str(other), *identity, "commit", "--quiet", "--allow-empty", "-m", "clean")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
            self.assert_offences([".shared/a"])

    def test_subdirectory_with_diff_settings(self) -> None:
        self.commit("sub/keep", ".shared/a")
        self.git("config", "diff.relative", "true")
        self.git("config", "diff.renames", "true")
        self.git("mv", ".shared/a", "sub/a")
        self.commit()
        code, lines, _ = self.check(cwd=self.repo / "sub")
        self.assertEqual((code, len(lines)), (1, 1))
        self.assertTrue(lines[0].startswith(".shared/a: "))


class ExpectTests(RepoTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.commit("start")

    def test_satisfied_repeated_and_untouched(self) -> None:
        self.commit("a", "b")
        self.assert_clean(2, "--expect", "a", "--expect", "b", "--expect", "a", "--expect", "untouched")

    def test_violated(self) -> None:
        self.commit("a", "dir/b")
        self.assert_offences(["dir/b"], "--expect", "a")
        self.assert_offences(["a", "dir/b"], "--expect", "b")

    def test_does_not_excuse_forbidden_and_gives_one_line(self) -> None:
        self.commit(".shared/a", "scratchpad/b")
        self.assert_offences([".shared/a", "scratchpad/b"], "--expect", ".shared/a")


class RevisionTests(RepoTestCase):
    def test_explicit_rev(self) -> None:
        self.commit("start")
        bad = self.commit(".shared/a")
        self.commit("later")
        self.assert_clean(1)
        self.assert_offences([".shared/a"], bad)
        self.assert_offences([".shared/a"], "HEAD~1")

    def test_search_text_and_annotated_tag(self) -> None:
        self.commit("start")
        self.write(".shared/a")
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", "hello there")
        self.git("tag", "-a", "-m", "release", "v1")
        self.commit("later")
        self.assert_offences([".shared/a"], ":/hello")
        self.assert_offences([".shared/a"], "v1")

    def test_merge_commit(self) -> None:
        for side_file, offending in (("clean", []), (".shared/a", [".shared/a"])):
            with self.subTest(side_file):
                self.commit(f"base-{len(offending)}")
                self.git("checkout", "--quiet", "-b", f"side-{len(offending)}")
                self.commit(side_file)
                self.git("checkout", "--quiet", "main")
                self.commit(f"main-{len(offending)}")
                self.git("merge", "--quiet", "--no-ff", "-m", "merge", f"side-{len(offending)}")
                head = self.git("rev-parse", "HEAD")
                self.assert_offences([f"commit {head[:12]}", *offending])

    def test_bad_revisions(self) -> None:
        self.commit("a")
        blob = self.git("rev-parse", "HEAD:a")
        tree = self.git("rev-parse", "HEAD^{tree}")
        bad = (["no-such-rev"], [":/no such text"], ["^HEAD"],
               [blob], [tree], [""], ["--all"], ["--", "--all"], ["a\nb"])
        for args in bad:
            with self.subTest(args):
                self.assert_error(*args)

    def test_outside_a_repository(self) -> None:
        outside = self.temp / "outside"
        outside.mkdir()
        self.assert_error(cwd=outside)

    def test_git_cannot_be_run(self) -> None:
        with mock.patch.object(commit_check.subprocess, "run", side_effect=FileNotFoundError("git")):
            self.assert_error()


class ModuleTests(RepoTestCase):
    def run_module(self, *args: str, **env: str) -> subprocess.CompletedProcess[bytes]:
        command = [sys.executable, "-m", "tools.commit_check", *args]
        return subprocess.run(command, cwd=self.repo, capture_output=True, env=os.environ | env, check=False)

    def test_exit_codes(self) -> None:
        self.commit("a")
        self.assertEqual(self.run_module().returncode, 0)
        self.assertEqual(self.run_module("--expect", "b").returncode, 1)
        result = self.run_module("no-such-rev")
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertNotIn(b"Traceback", result.stderr)

    def test_non_ascii_with_ascii_stdout_is_escaped(self) -> None:
        self.commit("scratchpad/é")
        result = self.run_module(PYTHONIOENCODING="ascii")
        self.assertEqual(result.returncode, 1)
        self.assertTrue(result.stdout.startswith(b"scratchpad/\\xe9: "), result.stdout)


if __name__ == "__main__":
    unittest.main()
