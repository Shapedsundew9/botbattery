"""Tests for botbattery.message."""

import json
import subprocess
import time
import unittest
from unittest import mock

from botbattery import message as message_module
from botbattery.contract import MessageField
from botbattery.message import (
    MAX_MESSAGE,
    match_patterns,
    message_schema,
    message_violations,
)


def field(type, **values):
    return MessageField(type=type, description="D.", **values)


TEXT = "a text, not blank, of at most 5 characters"
LIST = "a list of at most 2 texts, each not blank, of at most 5 characters"
INTEGER = "an integer of at most 2**53 in size"
NUMBER = "a finite number; an integer may be at most 2**53 in size"
FIELDS = {
    "text": field("text", max_length=5),
    "integer": field("integer"),
    "number": field("number"),
    "boolean": field("boolean"),
    "texts": field("texts", max_length=5, max_items=2),
}
OPTIONAL = {name: value.model_copy(update={"required": False})
            for name, value in FIELDS.items()}


def check(message, fields=OPTIONAL, done=True):
    return message_violations(message, fields, done=done)


class SchemaTests(unittest.TestCase):
    def test_each_type_and_the_pattern_in_the_description(self):
        fields = FIELDS | {
            "one": field("text", pattern="a+", required=False),
            "many": field("texts", pattern="b+"),
        }
        schema = message_schema(fields)
        text = {"type": "string", "minLength": 1, "maxLength": 5}
        self.assertEqual(schema["properties"]["text"], text | {"description": "D."})
        self.assertEqual(schema["properties"]["texts"], {
            "type": "array", "items": text, "maxItems": 2, "description": "D.",
        })
        for name in ("integer", "number", "boolean"):
            self.assertEqual(schema["properties"][name], {"type": name, "description": "D."})
        self.assertEqual(
            schema["properties"]["one"]["description"],
            "D. The whole text must match this Python regular expression: a+",
        )
        self.assertEqual(
            schema["properties"]["many"]["description"],
            "D. Each whole text must match this Python regular expression: b+",
        )
        self.assertNotIn("pattern", schema["properties"]["one"])
        self.assertEqual(list(schema["properties"]), list(fields))
        self.assertEqual(schema["required"], [*FIELDS, "many"])
        self.assertFalse(schema["additionalProperties"])


class ViolationTests(unittest.TestCase):
    def assert_wrong(self, name, value, expected):
        self.assertEqual(check({name: value}), [expected])

    def test_right_values(self):
        for name, value in (
            ("text", "abcde"), ("integer", -(2**53)), ("integer", 0), ("number", 2**53),
            ("number", 1.5), ("boolean", False), ("texts", []), ("texts", ["a", "b"]),
        ):
            with self.subTest(name=name, value=value):
                self.assertEqual(check({name: value}), [])

    def test_wrong_texts(self):
        for value in ("", "  \n", "abcdef", 1, None, ["a"]):
            with self.subTest(value=value):
                self.assert_wrong("text", value, f"message.text must be {TEXT}")

    def test_wrong_integers(self):
        for value in (True, 1.0, "1", None, 2**53 + 1, 10**400):
            with self.subTest(value=str(value)[:20]):
                self.assert_wrong("integer", value, f"message.integer must be {INTEGER}")

    def test_wrong_numbers(self):
        for value in (True, "1", None, float("nan"), float("inf"), float("-inf"), 10**400):
            with self.subTest(value=str(value)[:20]):
                self.assert_wrong("number", value, f"message.number must be {NUMBER}")

    def test_wrong_booleans(self):
        for value in (0, 1, "true", None):
            with self.subTest(value=value):
                self.assert_wrong("boolean", value, "message.boolean must be true or false")

    def test_wrong_lists(self):
        for value in ("a", None, ["a", "b", "c"]):
            with self.subTest(value=value):
                self.assert_wrong("texts", value, f"message.texts must be {LIST}")

    def test_a_wrong_item_is_numbered(self):
        for value in (["a", 7], ["a", " "], ["a", "abcdef"], ["a", None]):
            with self.subTest(value=value):
                self.assert_wrong(
                    "texts", value, f"message.texts: item 2 is wrong; expected {LIST}"
                )

    def test_a_missing_or_null_message_lacks_each_required_field(self):
        fields = {"text": FIELDS["text"], "integer": FIELDS["integer"],
                  "boolean": OPTIONAL["boolean"]}
        expected = [
            f"message.text is missing: give {TEXT}",
            f"message.integer is missing: give {INTEGER}",
        ]
        self.assertEqual(check(None, fields), expected)
        self.assertEqual(check({}, fields), expected)
        self.assertEqual(check(None, fields, done=False), [])

    def test_a_message_that_is_no_object(self):
        for value in ([], "x", 1, False):
            with self.subTest(value=value):
                self.assertEqual(
                    check(value),
                    ["message must be an object with the fields that its schema describes"],
                )

    def test_all_optional_and_missing(self):
        self.assertEqual(check(None), [])
        self.assertEqual(check({}), [])

    def test_blocked_checks_what_is_given(self):
        self.assertEqual(check(None, FIELDS, done=False), [])
        self.assertEqual(
            check({"boolean": 1}, FIELDS, done=False),
            ["message.boolean must be true or false"],
        )

    def test_an_unknown_field(self):
        self.assertEqual(
            check({"other": "secret-value"}),
            ["message has unknown fields, leave them out: 'other'"],
        )

    def test_many_unknown_fields_are_one_short_violation(self):
        (violation,) = check({f"f{number:04}": 1 for number in range(1000)})
        self.assertTrue(violation.endswith("'f0019' and 980 more"), violation)
        self.assertNotIn("f0020", violation)

    def test_a_long_name_is_cut(self):
        violations = check({"x" * 100_000: 1})
        self.assertEqual(
            violations[0], f"message has unknown fields, leave them out: '{'x' * 200}'"
        )
        self.assertLess(len("".join(violations)), 400)

    def test_the_size_of_the_whole(self):
        fields = {"text": field("text", max_length=20_000, pattern="z"),
                  "texts": field("texts", max_length=20_000)}
        rest = len(json.dumps({"text": "", "texts": ["a" * 20_000, "a" * 20_000]}))
        message = {"text": "é" * (MAX_MESSAGE - rest), "texts": ["a" * 20_000] * 2}
        self.assertEqual(
            check(message, fields),
            ["message.text must match as a whole this Python regular expression: z"],
        )
        message["text"] += "é"
        with mock.patch.object(message_module, "match_patterns") as match:
            self.assertEqual(
                check(message, fields),
                [f"message is over {MAX_MESSAGE} characters as JSON: shorten it"],
            )
        match.assert_not_called()

    def test_what_json_cannot_write_is_too_long_and_not_an_error(self):
        deep = []
        for _ in range(100_000):
            deep = [deep]
        for value in (10**5000, deep):
            self.assertIn("is over", check({"integer": value})[-1])


class PatternTests(unittest.TestCase):
    def violations(self, value, pattern="[0-9]+ ms", type="text"):
        return check({"f": value}, {"f": field(type, pattern=pattern)})

    def test_the_whole_text_must_match(self):
        wrong = ["message.f must match as a whole this Python regular expression: [0-9]+ ms"]
        self.assertEqual(self.violations("12 ms"), [])
        for value in ("12 ms\n", "about 12 ms", "12 ms!"):
            with self.subTest(value=value):
                self.assertEqual(self.violations(value), wrong)

    def test_the_first_wrong_item_of_a_list(self):
        self.assertEqual(
            self.violations(["1 ms", "one", "two"], type="texts"),
            ["message.f: item 2 must match as a whole this Python regular expression: "
             "[0-9]+ ms"],
        )

    def test_a_lone_surrogate(self):
        self.assertEqual(self.violations("\ud800", pattern="."), [])
        self.assertEqual(len(self.violations("\ud800")), 1)

    def test_a_slow_pattern_ends_and_keeps_what_was_decided(self):
        started = []
        real = subprocess.Popen

        def popen(*args, **options):
            started.append(real(*args, **options))
            return started[-1]

        items = [
            ("a", "x", "x"), ("b", "x", "y"), ("c", "(a+)+", "a" * 40 + "b"), ("d", "x", "x"),
        ]
        start = time.monotonic()
        with mock.patch.object(subprocess, "Popen", popen):
            self.assertEqual(match_patterns(items, 1.0), {0: True, 1: False})
        self.assertLess(time.monotonic() - start, 5)
        (child,) = started
        self.assertIsNotNone(child.returncode)

    def test_an_undecided_text_is_a_violation_of_its_own(self):
        with mock.patch.object(message_module, "PATTERN_SECONDS", 0.5):
            self.assertEqual(
                self.violations("a" * 40 + "b", pattern="(a+)+"),
                ["message.f took too long to check against its pattern: "
                 "write it shorter or simpler"],
            )

    def test_the_child_is_shut_off(self):
        with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
            self.assertEqual(match_patterns([("a", "x", "x")], 1.0), {0: True})
        (command,), options = popen.call_args
        self.assertEqual(command[1:4], ["-I", "-S", "-c"])
        self.assertEqual((options["env"], options["cwd"]), ({}, "/"))

    def test_too_much_memory_is_undecided(self):
        # A repeat of a group keeps a state for each round.
        items = [("a", "(?:(a)|b)*", "a" * 20_000_000), ("b", "x", "x")]
        self.assertEqual(match_patterns(items, 1.0), {1: True})

    def test_without_a_pattern_no_process_is_started(self):
        with mock.patch.object(subprocess, "Popen") as popen:
            self.assertEqual(check({"text": "a"}), [])
            self.assertEqual(match_patterns([], 1.0), {})
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
