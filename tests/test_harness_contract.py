"""Tests for botbattery.contract."""

import tempfile
import unittest
from pathlib import Path

from botbattery.contract import (
    ContractError,
    load_contract,
    load_task,
    protected_changes,
    run_limits,
)
from botbattery.workspace import Workspace, git

TASK = 'id = "t-1"\ntitle = "T"\ncontract = "default"\nprompt = "Do it"\n'
CONTRACT = """\
version = 1
protected = ["tests/**", "**/*.lock", "setup.py"]
[limits]
minutes = 10
turns = 20
tokens = 1000
[[checks]]
name = "unit"
command = ["python", "-m", "unittest"]
timeout_seconds = 60
env = { LANG = "C" }
"""


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.path = self.repo / ".harness" / "contracts" / "default.toml"
        self.path.parent.mkdir(parents=True)
        git(self.repo, "init", "--quiet")

    def commit(self, text=CONTRACT):
        self.path.write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "--quiet", "--allow-empty", "-m", "c")
        return git(self.repo, "rev-parse", "HEAD").decode().strip()

    def contract(self, text=CONTRACT):
        return load_contract(self.repo, self.commit(text), "default")

    def task(self, text=TASK):
        (self.root / "task.toml").write_text(text)
        return load_task(self.root / "task.toml")


class ContractTests(Base):
    def test_valid(self):
        contract = self.contract()
        self.assertEqual(contract.limits.minutes, 10)
        self.assertEqual(contract.checks[0].env, {"LANG": "C"})

    def test_errors_name_the_key(self):
        cases = (
            ("version = 1", "version = 2", "version"),
            ("version = 1", "version = true", "version"),
            ("minutes = 10", "minutes = 61", "limits.minutes"),
            ("turns = 20", "turns = 61", "limits.turns"),
            ("tokens = 1000", 'tokens = "1000"', "limits.tokens"),
            ("tokens = 1000", "tokens = 1000\nmoney = 1", "limits.money"),
            ('name = "unit"', 'name = "unit"\nshell = true', "checks.0.shell"),
            ('command = ["python", "-m", "unittest"]', 'command = "make test"', "checks.0.command"),
            ('command = ["python", "-m", "unittest"]', "command = []", "checks.0.command"),
            ("timeout_seconds = 60", "timeout_seconds = 1.5", "checks.0.timeout_seconds"),
            ("timeout_seconds = 60", "timeout_seconds = 1801", "checks.0.timeout_seconds"),
            ('env = { LANG = "C" }', 'env = { "A=B" = "C" }', "checks.0.env"),
            ('env = { LANG = "C" }', 'env = { LANG = "a\\nb" }', "checks.0.env.LANG"),
            ('"tests/**"', '"/etc"', "protected.0"),
            ('"tests/**"', '"a/../b"', "protected.0"),
            ('"tests/**"', '"tests/"', "protected.0"),
            ('"tests/**"', '"a**"', "protected.0"),
            ("[[checks]]", "[[other]]", "checks"),
        )
        for old, new, key in cases:
            with self.subTest(new), self.assertRaisesRegex(ContractError, key):
                self.contract(CONTRACT.replace(old, new))

    def test_duplicate_check_and_no_checks(self):
        check = CONTRACT[CONTRACT.index("[[checks]]"):]
        with self.assertRaisesRegex(ContractError, "duplicate"):
            self.contract(CONTRACT + check)
        with self.assertRaisesRegex(ContractError, "checks"):
            self.contract("checks = []\n" + CONTRACT.replace(check, ""))

    def test_not_toml_too_large_or_missing(self):
        with self.assertRaisesRegex(ContractError, "TOML"):
            self.contract("[")
        with self.assertRaisesRegex(ContractError, "bytes"):
            self.contract(CONTRACT + "#" * 70_000)
        base = self.commit()
        for name in ("other", "../default", "a/b", "Default"):
            with self.assertRaises(ContractError):
                load_contract(self.repo, base, name)
        with self.assertRaises(ContractError):
            load_contract(self.repo, "0" * 40, "default")

    def test_huge_integer(self):
        huge = "9" * 5000
        with self.assertRaisesRegex(ContractError, "TOML"):
            self.contract(CONTRACT.replace("tokens = 1000", f"tokens = {huge}"))
        with self.assertRaisesRegex(ContractError, "TOML"):
            self.task(TASK + f"[limits]\ntokens = {huge}\n")

    def test_huge_hexadecimal_integer(self):
        # Hexadecimal has no digit limit in Python, so the model must bound it.
        huge = "0x" + "f" * 5000
        with self.assertRaisesRegex(ContractError, "tokens"):
            self.contract(CONTRACT.replace("tokens = 1000", f"tokens = {huge}"))
        with self.assertRaisesRegex(ContractError, "tokens"):
            self.task(TASK + f"[limits]\ntokens = {huge}\n")
        with self.assertRaisesRegex(ContractError, "minutes"):
            self.task(TASK + f"[limits]\nminutes = {huge}\n")

    def test_longest_timeout_is_allowed(self):
        self.contract(CONTRACT.replace("timeout_seconds = 60", "timeout_seconds = 1800"))

    def test_longest_minutes_are_allowed_in_contract_and_task(self):
        contract = self.contract(CONTRACT.replace("minutes = 10", "minutes = 60"))
        self.assertEqual(contract.limits.minutes, 60)
        task = self.task(TASK + "[limits]\nminutes = 60\n")
        self.assertEqual(run_limits(task, contract).minutes, 60)
        with self.assertRaisesRegex(ContractError, "limits.minutes"):
            run_limits(self.task(TASK + "[limits]\nminutes = 61\n"), contract)

    def test_link_is_not_a_contract(self):
        self.path.symlink_to("x")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "--quiet", "-m", "c")
        with self.assertRaisesRegex(ContractError, "no contract file"):
            load_contract(self.repo, "HEAD", "default")

    def test_edit_in_the_clone_or_working_folder_has_no_effect(self):
        base = self.commit()
        work = Workspace.create(self.repo, self.root / "data", "r", base)
        weak = CONTRACT.replace("minutes = 10", "minutes = 30")
        self.path.write_text(weak)
        (work.clone / ".harness" / "contracts" / "default.toml").write_text(weak)
        for source in (work.judge, self.repo):
            self.assertEqual(load_contract(source, base, "default").limits.minutes, 10)

    def test_protected_changes(self):
        changed = ["a.py", "Tests/x.py", "tests", "x.lock", "d/e/y.LOCK", "setup.py",
                   "d/setup.py", ".harness/contracts/default.toml", ".HARNESS"]
        self.assertEqual(protected_changes(self.contract(), changed),
                         ["Tests/x.py", "x.lock", "d/e/y.LOCK", "setup.py",
                          ".harness/contracts/default.toml", ".HARNESS"])


class TaskTests(Base):
    def test_valid_and_defaults(self):
        task = self.task()
        self.assertIsNone(task.base)
        self.assertEqual(run_limits(task, self.contract()).turns, 20)

    def test_limits_may_only_lower(self):
        contract = self.contract()
        lower = run_limits(self.task(TASK + "[limits]\nturns = 5\n"), contract)
        self.assertEqual((lower.turns, lower.minutes), (5, 10))
        with self.assertRaisesRegex(ContractError, "limits.tokens"):
            run_limits(self.task(TASK + "[limits]\ntokens = 1001\n"), contract)

    def test_errors_name_the_key(self):
        cases = (
            (TASK.replace("t-1", "T_1"), "id"),
            (TASK.replace("t-1", "a" * 41), "id"),
            (TASK.replace('"default"', '"../default"'), "contract"),
            (TASK.replace('"Do it"', '""'), "prompt"),
            (TASK.replace('title = "T"\n', ""), "title"),
            (TASK + "base = 1\n", "base"),
            (TASK + "extra = 1\n", "extra"),
            (TASK + "[limits]\nminutes = 0\n", "limits.minutes"),
        )
        for text, key in cases:
            with self.subTest(text), self.assertRaisesRegex(ContractError, key):
                self.task(text)

    def test_missing_file(self):
        with self.assertRaisesRegex(ContractError, "cannot read"):
            load_task(self.root / "none.toml")


if __name__ == "__main__":
    unittest.main()
