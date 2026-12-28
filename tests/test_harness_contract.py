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


MESSAGE = """
[message.duration_ms]
type = "number"
description = "How long the slowest query took."

[message.sources]
type = "texts"
description = "Where each figure comes from."
required = false
pattern = "https://.+"
max_length = 300
max_items = 10
"""


class MessageTests(Base):
    def field(self, *lines, name="f"):
        return self.contract(CONTRACT + f"[message.{name}]\n" + "\n".join(lines) + "\n")

    def refused(self, text, *lines, **options):
        with self.assertRaisesRegex(ContractError, text):
            self.field(*lines, **options)

    def test_the_example(self):
        fields = self.contract(CONTRACT + MESSAGE).message
        self.assertEqual(list(fields), ["duration_ms", "sources"])
        number, sources = fields.values()
        self.assertEqual(
            (number.type, number.required, number.pattern), ("number", True, None)
        )
        self.assertEqual(
            (sources.required, sources.pattern, sources.max_length, sources.max_items),
            (False, "https://.+", 300, 10),
        )

    def test_the_defaults_and_no_message(self):
        field = self.field('type = "texts"', 'description = "d"').message["f"]
        self.assertEqual((field.max_length, field.max_items, field.required), (1000, 20, True))
        self.assertEqual(self.contract().message, {})

    def test_files_must_change_and_ai_review(self):
        contract = self.contract(
            "files_must_change = false\nai_review = false\n" + CONTRACT
        )
        self.assertEqual((contract.files_must_change, contract.ai_review), (False, False))

    def test_files_must_change_and_ai_review_are_true_by_default(self):
        contract = self.contract()
        self.assertEqual((contract.files_must_change, contract.ai_review), (True, True))

    def test_files_must_change_and_ai_review_are_booleans(self):
        for key in ("files_must_change", "ai_review"):
            for value in ('"false"', "0"):
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(ContractError, key):
                        self.contract(f"{key} = {value}\n" + CONTRACT)

    def test_type(self):
        self.refused("type", 'type = "float"', 'description = "d"')
        self.refused("type", 'description = "d"')

    def test_description(self):
        for line in ("", 'description = ""', 'description = "a\\nb"',
                     f'description = "{"d" * 501}"'):
            with self.subTest(line=line[:30]):
                self.refused("description", 'type = "text"', line)

    def test_required_and_unknown_keys(self):
        self.refused("required", 'type = "text"', 'description = "d"', 'required = "no"')
        self.refused("other", 'type = "text"', 'description = "d"', "other = 1")

    def test_limits(self):
        for key, values in (
            ("pattern", ('""', f'"{"a" * 501}"')),
            ("max_length", (0, 20001)),
            ("max_items", (0, 101)),
        ):
            for value in values:
                with self.subTest(key=key, value=str(value)[:10]):
                    self.refused(key, 'type = "texts"', 'description = "d"', f"{key} = {value}")

    def test_keys_of_other_types_even_with_the_default(self):
        for type, line in (
            ("integer", 'pattern = "a"'), ("boolean", "max_length = 1000"),
            ("number", "max_length = 1000"), ("text", "max_items = 20"),
        ):
            with self.subTest(type=type, line=line):
                self.refused(
                    f"{line.split()[0]} is only for", f'type = "{type}"', 'description = "d"',
                    line,
                )

    def test_a_pattern_that_is_no_regular_expression_or_overflows(self):
        for pattern in ("(", "a{99999999999}", "(" * 400 + ")" * 100):
            with self.subTest(pattern=pattern[:20]):
                self.refused(
                    "not a Python regular expression", 'type = "text"', 'description = "d"',
                    f"pattern = '{pattern}'",
                )

    def test_names(self):
        for name in ("A", "1a", "a-b", '"a\\n"', "a" * 41):
            with self.subTest(name=name):
                self.refused("message", 'type = "text"', 'description = "d"', name=name)
        self.field('type = "text"', 'description = "d"', name="a" * 40)

    def test_at_most_twenty_fields(self):
        def fields(count):
            return CONTRACT + "".join(
                f'[message.f{number}]\ntype = "text"\ndescription = "d"\n'
                for number in range(count)
            )

        self.assertEqual(len(self.contract(fields(20)).message), 20)
        with self.assertRaisesRegex(ContractError, "message"):
            self.contract(fields(21))


class TaskTests(Base):
    def test_valid_and_defaults(self):
        task = self.task()
        self.assertIsNone(task.base)
        self.assertEqual(run_limits(task, self.contract()).turns, 20)

    def test_the_worker_is_read(self):
        self.assertEqual(self.task(TASK + 'worker = "beta"\n').worker, "beta")

    def test_no_worker_by_default(self):
        self.assertIsNone(self.task().worker)

    def test_a_worker_name_with_a_capital_letter_is_refused(self):
        with self.assertRaisesRegex(ContractError, "worker"):
            self.task(TASK + 'worker = "Beta"\n')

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
