"""Tests for the harness recorder."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.harness.recorder import (
    MAX_EVENT_BYTES,
    Recorder,
    RecorderError,
    read_transcript,
    redact,
)

SECRET = 'pa"ss\\wörd'


class RecorderTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runs = Path(folder.name) / "runs"

    def recorder(self, secrets=()) -> Recorder:
        recorder = Recorder(self.runs, "run-1", secrets)
        self.addCleanup(recorder.close)
        return recorder

    def events(self) -> tuple[list, int]:
        transcript = read_transcript(self.runs / "run-1" / "transcript.jsonl")
        return list(transcript), transcript.unreadable


class RecorderTests(RecorderTestCase):
    def test_events_are_numbered_timed_and_visible_at_once(self):
        recorder = self.recorder()
        recorder.write("start", {"a": [1, "b", None, True, 1.5]})
        recorder.write("stop", "end")
        events, unreadable = self.events()
        self.assertEqual(unreadable, 0)
        self.assertEqual([event["seq"] for event in events], [1, 2])
        self.assertEqual([event["kind"] for event in events], ["start", "stop"])
        self.assertEqual(events[0]["data"], {"a": [1, "b", None, True, 1.5]})
        self.assertTrue(events[0]["time"].endswith("+00:00"))
        self.assertLessEqual(events[0]["monotonic"], events[1]["monotonic"])
        self.assertNotIn("cut", events[0])

    def test_modes(self):
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)
        path = self.recorder().path
        self.assertEqual(path, self.runs / "run-1" / "transcript.jsonl")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)

    def test_bad_run_id(self):
        for run_id in ("", "../x", "A", "a/b"):
            with self.subTest(run_id), self.assertRaises(RecorderError):
                Recorder(self.runs, run_id)

    def test_sync_and_close_call_fsync(self):
        recorder = self.recorder()
        with mock.patch("os.fsync") as fsync:
            recorder.write("a", 1)
            self.assertEqual(fsync.call_count, 0)
            recorder.sync()
            recorder.close()
            recorder.close()
        self.assertEqual(fsync.call_count, 2)
        with self.assertRaises(RecorderError):
            recorder.write("a", 1)

    def test_a_failed_write_raises_and_stops_the_recorder(self):
        for failure in (OSError("no space"), None):
            with self.subTest(failure=failure):
                recorder = self.recorder()
                with mock.patch("os.write", side_effect=failure, return_value=3):
                    with self.assertRaises(RecorderError):
                        recorder.write("a", 1)
                with self.assertRaisesRegex(RecorderError, "earlier"):
                    recorder.write("a", 2)


    def test_a_failed_sync_raises_and_stops_the_recorder(self):
        recorder = self.recorder()
        with mock.patch("os.fsync", side_effect=OSError("io error")):
            with self.assertRaises(RecorderError):
                recorder.sync()
        with self.assertRaisesRegex(RecorderError, "earlier"):
            recorder.write("a", 1)


class RedactionTests(RecorderTestCase):
    def test_keys_that_become_equal_are_all_kept(self):
        recorder = self.recorder(["one", "two"])
        recorder.write("a", {"one": 1, "two": 2, "[redacted]": 3})
        events, _ = self.events()
        self.assertEqual(
            events[0]["data"],
            {"[redacted]": 1, "[redacted] (2)": 2, "[redacted] (3)": 3},
        )

    def test_secret_is_removed_however_it_is_escaped(self):
        recorder = self.recorder([SECRET, ""])
        embedded = [
            json.dumps({"token": SECRET}),
            json.dumps({"token": SECRET}, ensure_ascii=False),
        ]
        recorder.write(SECRET, {SECRET: [f"x {SECRET} y", *embedded]})
        self.assertNotIn("w\\u00f6rd", recorder.path.read_text("ascii"))
        events, _ = self.events()
        data = events[0]["data"]["[redacted]"]
        self.assertEqual(data[0], "x [redacted] y")
        self.assertEqual(data[1:], ['{"token": "[redacted]"}'] * 2)
        self.assertEqual(events[0]["kind"], "[redacted]")

    def test_empty_secret_changes_nothing(self):
        self.assertEqual(redact("abc", [""]), "abc")

    def test_secret_at_the_size_limit_leaves_no_part_behind(self):
        recorder = self.recorder(["SECRETVALUE"])
        recorder.write("a", "x" * (MAX_EVENT_BYTES - 5) + "SECRETVALUE")
        self.assertNotIn(b"SECRE", recorder.path.read_bytes())


class HostileDataTests(RecorderTestCase):
    def written(self, data) -> dict:
        recorder = self.recorder()
        recorder.write("a", data)
        self.assertLessEqual(recorder.path.stat().st_size, MAX_EVENT_BYTES)
        events, unreadable = self.events()
        self.assertEqual(unreadable, 0)
        return events[0]

    def test_values_json_cannot_hold(self):
        data = self.written(
            [b"x", {1, 2}, float("nan"), 10**5000, {(1,): 2, 3: "\ud800"}]
        )["data"]
        self.assertEqual(data[0], "<not serialisable: bytes>")
        self.assertEqual(data[1], "<not serialisable: set>")
        self.assertEqual(data[2], "<float nan>")
        self.assertEqual(data[3], "<integer too large>")
        self.assertEqual(data[4], {"[1]": 2, "3": "\ud800"})

    def test_very_deep_data(self):
        deep: list = []
        for _ in range(100_000):
            deep = [deep]
        event = self.written(deep)
        self.assertTrue(event["cut"])
        self.assertIn("nested too deeply", json.dumps(event))

    def test_data_that_contains_itself(self):
        loop: list = []
        loop.extend([loop, loop])
        self.assertTrue(self.written(loop)["cut"])

    def test_huge_data_is_cut_and_marked(self):
        cases = {
            "long string": "x" * (2 * MAX_EVENT_BYTES),
            "many items": [0] * 3_000_000,
            "grows when escaped": "é" * (MAX_EVENT_BYTES // 2),
        }
        for name, data in cases.items():
            with self.subTest(name):
                (self.runs / "run-1" / "transcript.jsonl").unlink(missing_ok=True)
                self.assertTrue(self.written(data)["cut"])


class ReopenTests(RecorderTestCase):
    def test_sequence_continues(self):
        with Recorder(self.runs, "run-1") as recorder:
            recorder.write("a", 1)
        self.recorder().write("b", 2)
        events, unreadable = self.events()
        self.assertEqual(([e["seq"] for e in events], unreadable), ([1, 2], 0))

    def test_cut_last_line_stays_unreadable(self):
        whole = b'{"seq": 2, "kind": "lost", "data": "x"}'
        # Cut inside a string, inside the object, and just before the newline.
        for tail in (whole[:-3], whole[:-1], whole):
            with self.subTest(tail=tail):
                path = self.runs / "run-1" / "transcript.jsonl"
                path.unlink(missing_ok=True)
                with Recorder(self.runs, "run-1") as recorder:
                    recorder.write("a", 1)
                with path.open("ab") as file:
                    file.write(tail)
                events, unreadable = self.events()
                self.assertEqual((len(events), unreadable), (1, 1))
                with Recorder(self.runs, "run-1") as recorder:
                    recorder.write("b", 2)
                events, unreadable = self.events()
                self.assertEqual([e["kind"] for e in events], ["a", "b"])
                self.assertEqual([e["seq"] for e in events], [1, 2])
                self.assertEqual(unreadable, 1)

    def test_lines_that_are_no_events_are_counted(self):
        path = self.recorder().path
        path.write_bytes(b'garbage\n\xff\n[1]\n{"a": 1}\n' + b"[" * 100_000 + b"\n")
        self.assertEqual(self.events(), ([], 5))


if __name__ == "__main__":
    unittest.main()
