"""Tests for tools.command_guard."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.command_guard import check

# Refused in every session.
ALWAYS_REFUSED = [
    "git push", "git -C . push", "/usr/bin/git push", "bash -c 'git push'", "sh -lc \"git push\"",
    "true && git push", "false || git push", "ls; git push", "ls | git push", "sleep 1 & git push",
    "ls\ngit push", "(git push)", 'echo "$(git push)"', "echo `git push`", "cat <(git push)",
    "FOO=1 git push origin x", "env -i A=1 git push", "command git push", "exec git push",
    "nohup nice -n 5 git push", "time git push", "timeout -k 5 10s git push",
    "stdbuf -oL git push", "sudo -u root git push", "echo x | xargs -n 1 git push",
    "eval 'git push'", "git -c a.b=c --no-pager --git-dir /x --work-tree=/y push",
    "git send-pack origin", "git subtree push --prefix=a origin b", "if true; then git push; fi",
    "{ git push; }", "2>/dev/null git push", "git push 2>&1", "bash <<EOF\ngit push\nEOF",
    "cat <<'EOF' | bash\ngit push\nEOF", "bash <<< 'git push'", 'git push "unterminated',
]

# Refused only with --unattended.
UNATTENDED_REFUSED = [
    "git merge x", "git pull", "git rebase main", "git stash", "git stash pop", "git clean -fd",
    "git reset --hard HEAD~1", "git add -A", "git add --all", "git add -u", "git add --update",
    "git add .", "git add '*'", "git add :/", "git add -fA", "git commit -a", "git commit --all",
    "git commit -am msg", "git commit -va -m msg", "git checkout .", "git restore .",
    "git checkout -- .devcontainer/devcontainer.json", "git restore .shared/x",
    "git restore --staged .devcontainer", "git checkout main", "git switch master",
    "git switch -f main", "git checkout -B main", "gh pr create --title list", "gh pr merge 1",
    "gh repo delete x", "gh auth token", "gh api -X POST repos/a/b", "gh api --method=DELETE x",
    "gh api -XPATCH x", "gh api x -f a=b", "gh api x -F a=b", "gh api x --field a=b",
    "gh api x --raw-field=a=b", "gh api x --input f", "twine upload dist/*", "npm publish",
    "pnpm publish", "yarn publish", "uv publish", "poetry publish", "cargo +nightly publish",
    "docker push img", "docker image push img", "docker buildx build --push .", "agy",
    "gemini -p hi", "docker run --privileged img",
    "docker run -v /var/run/docker.sock:/var/run/docker.sock img",
    "docker run -v /var/run/docker-host.sock:/s img", 'git merge "unterminated',
    "git add .devcontainer/devcontainer.json", "git add src .devcontainer", "git add ./.",
    "git add $PWD", "git add '*.json'", 'git add "$(pwd)"', "git add :!x", "git add ..",
    "git add {.devcontainer,src}",
    "git commit -m x .devcontainer/devcontainer.json", "git commit -m x .",
    "git commit -i .devcontainer/devcontainer.json", "git commit -m x -- .shared",
    "git rm -f .devcontainer/devcontainer.json", "git mv .devcontainer x", "git rm -r .",
    "git checkout HEAD -- .", "git checkout -f feature", "git checkout --force feature",
    "git checkout -qf feature", "git switch -f feature", "git switch --force feature",
    "git switch --discard-changes feature", "cd .devcontainer && git add devcontainer.json",
    "cd $SOMEWHERE && git stash", "cd /tmp | git stash", "(cd /tmp); git stash",
    "echo $(cd /tmp) && git stash", "python -m twine upload dist/*",
    "python3.14 -m twine upload d", "uv run twine upload d", "uv run python -m twine upload d",
    "uv tool run twine upload d", "uvx twine upload d", "uvx twine@latest upload d",
]

ALLOWED = [
    'git commit -m "git push"', 'git commit -m "explain; git push && more"', "echo 'git push'",
    "echo git push", "grep 'git push' file", "# git push", "ls # ; git push",
    "cat <<EOF > notes\ngit push\nEOF", "git commit -F - <<'EOF'\ngit push isn't run\nEOF",
    "git commit -m \"$(cat <<'EOF'\nDon't git push (ever)\nEOF\n)\"", "command -v git",
    "git status", "git log --oneline", "git merge-base a b", "git merge-tree a b",
    "git stash list", "git add src/tools/a.py", 'git commit -m "x" -- src/a.py',
    "git commit -m -a", "git commit -mabc", "git commit --amend --no-edit", "git reset HEAD a",
    "git checkout -b feature main", "git switch -c feature", "git checkout main -- src/a.py",
    "git checkout src/a.py", "git restore src/a.py", "git diff main", "gh auth status",
    "gh pr view 1", "gh pr list", "gh pr diff 1", "gh pr checks", "gh search repos x",
    "gh status", "gh api repos/a/b", "gh api -X GET x", "docker build .", "docker run img",
    "npm install", "uv pip install x", "twine check dist/*", 'echo "unterminated',
    "git add docs/a.md src/tools", 'git commit -m "a . b"', "git commit -F - <<'EOF'\n.\nEOF",
    "git commit -m x -- docs/a.md", "git commit -C HEAD --author . --date . docs/a.md",
    "git commit --message=. --trailer . -c . docs/a.md", "git commit --message . docs/a.md",
    "git restore --source . src/a.py", "git mv docs/a.md docs/b.md", "git rm docs/a.md",
    "uv run python -m unittest", "python -m twine check d", "uvx ruff check",
]


class CheckTests(unittest.TestCase):
    """The rules, applied through check()."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.root = base / "project"
        self.outside = base / "other"
        for directory in (self.root / ".git", self.root / ".shared", self.root / ".claude",
                          self.root / ".devcontainer", self.outside / ".git"):
            directory.mkdir(parents=True)

    def bash(self, command, unattended, cwd=None):
        data = {"tool_name": "Bash", "tool_input": {"command": command},
                "cwd": str(cwd or self.root)}
        return check(data, unattended, str(self.root))

    def test_always_refused(self):
        for command in ALWAYS_REFUSED:
            for unattended in (False, True):
                with self.subTest(command=command, unattended=unattended):
                    self.assertIsNotNone(self.bash(command, unattended))

    def test_refused_only_unattended(self):
        for command in UNATTENDED_REFUSED:
            with self.subTest(command=command):
                self.assertIsNotNone(self.bash(command, True))
                self.assertIsNone(self.bash(command, False))

    def test_allowed(self):
        for command in ALLOWED:
            for unattended in (False, True):
                with self.subTest(command=command, unattended=unattended):
                    self.assertIsNone(self.bash(command, unattended))

    def test_other_repository(self):
        for command in ("git stash", "git reset --hard", "git add -A", "git checkout main"):
            with self.subTest(command=command):
                self.assertIsNone(self.bash(command, True, self.outside))
                self.assertIsNone(self.bash(f"git -C {self.outside} {command[4:]}", True))
                self.assertIsNotNone(
                    self.bash(f"git -C {self.root} {command[4:]}", True, self.outside))
        self.assertIsNotNone(self.bash("git push", True, self.outside))

    def test_cd_is_followed(self):
        for command in (f"cd {self.outside} && git init && git add -A",
                        f"cd {self.outside}; git stash", f"(cd {self.outside} && git stash)",
                        f"cd {self.outside} && bash -c 'git stash'",
                        f"cd {self.outside} && (git stash)", f"pushd {self.outside}; git stash"):
            with self.subTest(command=command):
                self.assertIsNone(self.bash(command, True))
        for command in (f"cd {self.root} && git stash", "cd $REPO && git stash",
                        "cd && cd - && git stash", "popd; git stash",
                        f"(cd {self.root}; git stash)", "git -C $REPO stash"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.bash(command, True, self.outside))

    def test_broad_add_advice(self):
        for command in ("git add -A", "git add .", "git commit -am x"):
            with self.subTest(command=command):
                self.assertIn("name the files, or use git -C DIR", self.bash(command, True))

    def test_symlinks_are_resolved(self):
        (self.outside / "link").symlink_to(self.root)
        self.assertIsNotNone(self.bash("git stash", True, self.outside / "link"))
        (self.root / "alias").symlink_to(self.root / ".shared")
        self.assertIsNotNone(self.bash("git checkout -- alias/file", True))
        data = {"tool_name": "Write", "tool_input": {"file_path": "alias/file"},
                "cwd": str(self.root)}
        self.assertIsNotNone(check(data, True, str(self.root)))

    def test_edits(self):
        refused = [".shared/a", ".devcontainer/devcontainer.json", ".claude/settings.json",
                   "src/tools/command_guard.py", "scripts/unattended-run.sh",
                   "src/../.claude/x"]
        for tool, key in (("Edit", "file_path"), ("Write", "file_path"),
                          ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")):
            for name in [*refused, "src/tools/other.py", "README.md"]:
                with self.subTest(tool=tool, name=name):
                    data = {"tool_name": tool, "tool_input": {key: str(self.root / name)},
                            "cwd": str(self.root)}
                    self.assertEqual(check(data, True, str(self.root)) is not None,
                                     name in refused)
                    self.assertIsNone(check(data, False, str(self.root)))

    def test_other_tools_are_allowed(self):
        data = {"tool_name": "Read", "tool_input": {"file_path": ".shared/a"}}
        self.assertIsNone(check(data, True, str(self.root)))

    def test_malformed_data(self):
        for data in ([], {}, {"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": {}}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                check(data, True, str(self.root))


class ModuleTests(unittest.TestCase):
    """The module run as the hook runs it."""

    def run_guard(self, text, *args):
        environment = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
        return subprocess.run([sys.executable, "-m", "tools.command_guard", *args], input=text,
                              capture_output=True, text=True, env=environment, timeout=30)

    def event(self, command):
        return json.dumps({"tool_name": "Bash", "tool_input": {"command": command},
                           "cwd": os.getcwd()})

    def test_allow_is_silent(self):
        result = self.run_guard(self.event("git status"), "--unattended")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_refusal_is_one_line(self):
        result = self.run_guard(self.event("git -C . push"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)

    def test_unattended_flag(self):
        self.assertEqual(self.run_guard(self.event("git stash")).returncode, 0)
        self.assertEqual(self.run_guard(self.event("git stash"), "--unattended").returncode, 2)

    def test_bad_json(self):
        for text in ("", "{", "[1]"):
            with self.subTest(text=text):
                self.assertEqual(self.run_guard(text).returncode, 2)


if __name__ == "__main__":
    unittest.main()
