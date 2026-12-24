"""Tests for scripts/unattended-run.sh, run on a copy in temporary repositories."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
SCRIPT = PROJECT / "scripts" / "unattended-run.sh"
ARGUMENTS = ["--model", "claude-opus-5-6", "--effort", "high", "--permission-mode", "auto",
             "--setting-sources", "project", "--settings", ".claude/unattended.json",
             "--strict-mcp-config"]
DISABLED = "disabled://unattended-run"
SESSION = "0f8fad5b-d9cb-469f-a165-70867728950e"


class UnattendedRunTests(unittest.TestCase):
    """The launcher, with a stub in place of claude."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = self.base / "repo"
        self.bin = self.base / "bin"
        self.home = self.base / "home"
        for directory in (self.repo / "scripts", self.repo / ".venv/bin", self.bin, self.home):
            directory.mkdir(parents=True)
        shutil.copy(SCRIPT, self.repo / "scripts")
        self.session = self.repo / ".botbattery/run-session"
        self.executable(self.repo / ".venv/bin/python", "")
        self.executable(self.bin / "claude", f"echo started > '{self.base}/started'\n")
        self.prompt = self.base / "prompt.txt"
        self.prompt.write_text("do the work", encoding="utf-8")
        self.environment = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.home)}
        self.git("init", "--quiet", "--initial-branch=work")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "commit", "--quiet", "--allow-empty", "-m", "first")

    @staticmethod
    def executable(path, body):
        path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        path.chmod(0o755)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True, env=self.environment)

    def launch(self, *args, **extra):
        return subprocess.run([str(self.repo / "scripts/unattended-run.sh"), *args],
                              capture_output=True, text=True, cwd=self.base,
                              env=self.environment | extra, timeout=30)

    def assert_refused(self, result, message):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertFalse((self.base / "started").exists())

    def test_dry_run_shows_names_only(self):
        result = self.launch("--dry-run", "prompt.txt", MADE_UP_TOKEN="s3cret-value")
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout + result.stderr
        for absent in ("MADE_UP_TOKEN", "s3cret-value", str(self.home), "do the work"):
            self.assertNotIn(absent, output)
        lines = result.stdout.splitlines()
        self.assertIn("HOME", lines)
        self.assertIn("GIT_CONFIG_COUNT", lines)
        self.assertIn("<prompt: 11 characters>", lines[-1])
        self.assertIn("--permission-mode auto", lines[-1])
        self.assertFalse((self.base / "started").exists())

    def store_session(self, content=f"{SESSION}\n"):
        self.session.parent.mkdir(exist_ok=True)
        self.session.write_text(content, encoding="utf-8")

    def test_dry_run_writes_nothing(self):
        result = self.launch("--dry-run", "prompt.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.rstrip().endswith(
            "--session-id <new> -- <prompt: 11 characters>"))
        self.assertFalse(self.session.parent.exists())

    def test_dry_run_resume(self):
        self.store_session()
        for extra, ending in (((), f"--resume {SESSION}"),
                              (("prompt.txt",), f"--resume {SESSION} -- <prompt: 11 characters>")):
            with self.subTest(extra=extra):
                result = self.launch("--dry-run", "--resume", *extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.rstrip().endswith(ending))
        self.assertEqual(self.session.read_text(encoding="utf-8"), f"{SESSION}\n")

    def arguments(self, *args, **extra):
        """Launch with a stub that records its arguments and environment."""
        self.executable(self.bin / "claude",
                        f"env > '{self.base}/env'\nprintf '%s\\0' \"$@\" > '{self.base}/args'\n")
        result = self.launch(*args, **extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return (self.base / "args").read_text().split("\0")[:-1]

    def test_prompt_is_passed_exactly(self):
        for prompt in ('/goal say "yes"\nand \'no\' at $HOME\n\nend', "-p is not an option"):
            with self.subTest(prompt=prompt):
                self.prompt.write_text(prompt, encoding="utf-8")
                arguments = self.arguments(str(self.prompt))
                session = self.session.read_text(encoding="utf-8").strip()
                self.assertEqual(arguments, [*ARGUMENTS, "--session-id", session, "--", prompt])

    def test_each_start_stores_a_new_session(self):
        sessions = []
        for _ in range(2):
            arguments = self.arguments(str(self.prompt))
            session = self.session.read_text(encoding="utf-8").strip()
            self.assertEqual(str(uuid.UUID(session)), session)
            self.assertEqual(arguments[len(ARGUMENTS):][:2], ["--session-id", session])
            sessions.append(session)
        self.assertNotEqual(*sessions)

    def test_resume_arguments(self):
        self.store_session()
        self.assertEqual(self.arguments("--resume"), [*ARGUMENTS, "--resume", SESSION])
        self.assertEqual(self.arguments("--resume", "prompt.txt"),
                         [*ARGUMENTS, "--resume", SESSION, "--", "do the work"])
        self.assertEqual(self.session.read_text(encoding="utf-8"), f"{SESSION}\n")

    def test_resume_refuses_missing_session(self):
        self.assert_refused(self.launch("--resume"), "run-session is missing")
        self.assert_refused(self.launch("--resume", "prompt.txt"), "run-session is missing")

    def test_resume_refuses_corrupt_session(self):
        for content in ("", "not-a-uuid\n", f"{SESSION}x\n", f"{SESSION}\n{SESSION}\n"):
            with self.subTest(content=content):
                self.store_session(content)
                self.assert_refused(self.launch("--resume"), "does not hold a UUID")

    def test_resume_refuses_bad_prompt(self):
        self.store_session()
        self.assert_refused(self.launch("--resume", "absent.txt"), "not found")
        self.prompt.write_text("", encoding="utf-8")
        self.assert_refused(self.launch("--resume", "prompt.txt"), "empty")

    def test_environment_is_clean(self):
        self.arguments(str(self.prompt), MADE_UP_TOKEN="s3cret-value")
        self.assertNotIn("MADE_UP_TOKEN", (self.base / "env").read_text())

    def test_refuses_main_and_master(self):
        for branch in ("main", "master"):
            with self.subTest(branch=branch):
                self.git("switch", "--quiet", "-C", branch)
                self.assert_refused(self.launch(str(self.prompt)), f"refusing to run on {branch}")

    def test_refuses_missing_python(self):
        (self.repo / ".venv/bin/python").unlink()
        self.assert_refused(self.launch(str(self.prompt)), ".venv/bin/python is missing")

    def test_refuses_missing_claude(self):
        (self.bin / "claude").unlink()
        for tool in ("bash", "git", "dirname", "env"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.assert_refused(self.launch(str(self.prompt), PATH=str(self.bin)),
                            "claude is not on PATH")

    def test_refuses_bad_prompt(self):
        self.assert_refused(self.launch(), "PROMPT_FILE is required")
        self.assert_refused(self.launch("absent.txt"), "not found")
        self.prompt.write_text("", encoding="utf-8")
        self.assert_refused(self.launch(str(self.prompt)), "empty")

    def test_every_push_fails(self):
        self.git("remote", "add", "origin", "git@example.invalid:a/b.git")
        self.git("remote", "add", "other", "https://example.invalid/c.git")
        self.git("remote", "set-url", "--push", "other", "git@example.invalid:c/d.git")
        targets = ("origin", "other", "https://example.invalid/e.git",
                   "http://example.invalid/e.git", "ssh://git@example.invalid/e.git",
                   "git@example.invalid:e/f.git", "git://example.invalid/e.git")
        lines = [f"cd '{self.repo}'"]
        for number, target in enumerate(targets):
            lines.append(f"git push {target} work > '{self.base}/push{number}' 2>&1")
            lines.append(f"echo $? >> '{self.base}/push{number}'")
        for remote in ("origin", "other"):
            lines.append(f"git remote get-url --push --all {remote} > '{self.base}/{remote}'")
        self.executable(self.bin / "claude", "\n".join(lines) + "\n")
        result = self.launch(str(self.prompt))
        self.assertEqual(result.returncode, 0, result.stderr)
        for number, target in enumerate(targets):
            with self.subTest(target=target):
                output = (self.base / f"push{number}").read_text()
                self.assertNotEqual(output.split()[-1], "0")
                # Git got as far as looking for the helper of the disabled scheme only.
                self.assertIn("remote-disabled", output)
                self.assertNotIn("ssh", output)
        for remote in ("origin", "other"):
            self.assertEqual((self.base / remote).read_text().splitlines(), [DISABLED])


class SettingsTests(unittest.TestCase):
    """The committed settings files."""

    DENY = ["Bash(git push *)", "Bash(git push)"]
    COMMAND = '"$CLAUDE_PROJECT_DIR"/.venv/bin/python -m tools.command_guard'

    @staticmethod
    def load(name):
        return json.loads((PROJECT / ".claude" / name).read_text(encoding="utf-8"))

    def test_project_settings(self):
        settings = self.load("settings.json")
        self.assertEqual(settings["permissions"]["deny"], self.DENY)
        self.assertEqual(settings["hooks"]["PreToolUse"], [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": self.COMMAND, "timeout": 10}]}])

    def test_unattended_settings(self):
        settings = self.load("unattended.json")
        permissions = settings["permissions"]
        self.assertIs(permissions["denyInsteadOfPrompting"], True)
        self.assertEqual(permissions["deny"],
                         [*self.DENY, "Edit(/.shared/**)", "Edit(/.devcontainer/**)"])
        self.assertEqual(settings["hooks"]["PreToolUse"], [{
            "matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit",
            "hooks": [{"type": "command", "command": f"{self.COMMAND} --unattended",
                       "timeout": 10, "onFailure": "block"}]}])


if __name__ == "__main__":
    unittest.main()
