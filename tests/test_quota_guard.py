"""Tests for tools.quota_guard. None of them calls claude or sleeps."""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from botbattery.adapters import claude_quota
from tools import quota_guard

SAMPLE = """You are currently using your subscription to power your Claude Code usage

Current session: 35% used · 2h 45m of 5h · resets Dec 24, 5:10pm (UTC)
Current week (all models): 54% used · day 6 of 7 · resets Dec 26, 4am (UTC)

What's contributing to your usage?
Approximate · sessions on this machine only · shares overlap

Last 24h · 29 requests · 2 sessions
  26%  Start fresh when you switch tasks · run /clear
  Top subagents: general-purpose 4%
  Top MCP servers: plugin:claude-platform:docs 5%
"""


def usage(session_used=35, week_used=54):
    return f"Current session: {session_used}% used\nCurrent week (all models): {week_used}% used\n"


def done(text=SAMPLE, returncode=0, stdout=None, is_error=False):
    if stdout is None:
        stdout = json.dumps({"is_error": is_error, "total_cost_usd": 0, "result": text})
    return subprocess.CompletedProcess([], returncode, stdout, "")


OK = done()
LOW = done(usage(session_used=95))
BAD = done(returncode=1)


class Fake:
    """A runner, clock and sleep that replay prepared replies."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.now = datetime(2026, 12, 24, 12, tzinfo=UTC)
        self.sleeps = []
        self.elapsed = 0.0

    def runner(self, command, timeout):
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)
        self.elapsed += seconds

    def monotonic(self):
        return self.elapsed


class ParseTests(unittest.TestCase):
    def test_real_sample(self):
        session, week = quota_guard.parse_usage(SAMPLE)
        self.assertEqual(session, quota_guard.Limit(65, "Dec 24, 5:10pm (UTC)"))
        self.assertEqual(week, quota_guard.Limit(46, "Dec 26, 4am (UTC)"))

    def test_no_reset_text_and_decimals(self):
        session, week = quota_guard.parse_usage(usage(0, 12.5))
        self.assertEqual(session, quota_guard.Limit(100, None))
        self.assertEqual(week, quota_guard.Limit(87.5, None))

    def test_several_week_lines_take_least_remaining(self):
        text = usage(week_used=20) + "Current week (Opus): 93% used · resets Friday\n" + "Current week (Sonnet): 5% used\n"
        week = quota_guard.parse_usage(text)[1]
        self.assertEqual(week, quota_guard.Limit(7, "Friday"))

    def test_unrelated_percentages_ignored(self):
        text = usage() + "  99% used elsewhere\n  Note: Current week: 99% used\n"
        self.assertEqual([limit.remaining for limit in quota_guard.parse_usage(text)], [65, 46])

    def test_several_session_lines_take_least_remaining(self):
        text = usage(session_used=10) + "Current session: 85% used · resets soon\n"
        self.assertEqual(quota_guard.parse_usage(text)[0], quota_guard.Limit(15, "soon"))

    def test_lone_surrogate_in_reset_text_is_printable(self):
        text = usage().replace("35% used", "35% used · resets \ud800")
        session = quota_guard.parse_usage(text)[0]
        self.assertEqual(session.resets, "?")


class RunCommandTests(unittest.TestCase):
    def test_passes_timeout_and_closes_stdin(self):
        with mock.patch.object(claude_quota.subprocess, "run") as run:
            quota_guard.run_command(["claude"], 12.5)
        self.assertEqual(run.call_args.kwargs["timeout"], 12.5)
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)


class DecisionTests(unittest.TestCase):
    def read(self, reply, session_min=20, week_min=10):
        return quota_guard.take_reading(session_min, week_min, Fake(reply).runner)

    def test_thresholds_are_inclusive(self):
        for session_used, week_used, status in (
            (80, 0, "pause"),
            (0, 90, "pause"),
            (79.5, 89.5, "ok"),
            (100, 100, "pause"),
        ):
            with self.subTest(session_used=session_used, week_used=week_used):
                self.assertEqual(self.read(done(usage(session_used, week_used))).status, status)

    def test_pause_names_the_limit(self):
        self.assertIn("five-hour", self.read(done(usage(90, 0))).reason)
        self.assertIn("week", self.read(done(usage(0, 95))).reason)

    def test_thresholds_are_configurable(self):
        self.assertEqual(self.read(OK, session_min=65).status, "pause")
        self.assertEqual(self.read(OK, week_min=46).status, "pause")

    def test_each_kind_of_unknown(self):
        replies = {
            "missing command": FileNotFoundError("claude"),
            "timeout": subprocess.TimeoutExpired("claude", 60),
            "exit status": done(returncode=1),
            "invalid JSON": done(stdout="not json"),
            "not an object": done(stdout="[]"),
            "is_error": done(is_error=True),
            "no result": done(stdout='{"is_error": false}'),
            "no is_error": done(stdout=json.dumps({"result": SAMPLE})),
            "deeply nested": done(stdout="[" * 100_000),
            "no session line": done("Current week (all models): 5% used"),
            "no week line": done("Current session: 5% used"),
            "unreadable week line": done(usage() + "Current week (Opus): full"),
        }
        for name, reply in replies.items():
            with self.subTest(name):
                reading = self.read(reply)
                self.assertEqual(reading.status, "unknown")
                self.assertTrue(reading.reason)


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.log = self.directory / "sub" / "quota.jsonl"

    def run_main(self, fake, *argv, log=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = quota_guard.main(
                [*argv, "--log", str(log or self.log)],
                runner=fake.runner,
                clock=fake.clock,
                sleep=fake.sleep,
                monotonic=fake.monotonic,
            )
        return code, out.getvalue().splitlines(), err.getvalue()

    def records(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_check_exit_codes_and_output(self):
        for reply, expected, prefix in ((OK, 0, "ok: "), (LOW, 10, "pause: "), (BAD, 11, "unknown: ")):
            with self.subTest(prefix):
                code, lines, _ = self.run_main(Fake(reply), "check")
                self.assertEqual(code, expected)
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith(prefix), lines[0])

    def test_default_line(self):
        _, lines, _ = self.run_main(Fake(OK), "check")
        self.assertEqual(
            lines,
            ["ok: 5h 65% left (resets Dec 24, 5:10pm (UTC)); week 46% left (resets Dec 26, 4am (UTC))"],
        )

    def test_json_output_and_log(self):
        _, lines, _ = self.run_main(Fake(OK), "check", "--json", "--label", "wp-1")
        record = json.loads(lines[0])
        self.assertEqual(self.records(), [record])
        self.assertEqual(record["timestamp"], "2026-12-24T12:00:00+00:00")
        self.assertEqual(
            (record["command"], record["label"], record["status"], record["session_remaining"], record["week_remaining"]),
            ("check", "wp-1", "ok", 65, 46),
        )

    def test_wait_returns_after_manual_reset(self):
        fake = Fake(LOW, LOW, OK)
        code, lines, _ = self.run_main(fake, "wait")
        self.assertEqual(code, 0)
        self.assertEqual(fake.sleeps, [600, 600])
        self.assertEqual(len(lines), 3)
        self.assertEqual([record["command"] for record in self.records()], ["wait"] * 3)

    def test_wait_max_unknown(self):
        fake = Fake(*[BAD] * 6)
        code, lines, _ = self.run_main(fake, "wait")
        self.assertEqual(code, 11)
        self.assertEqual(len(lines), 6)
        self.assertEqual(len(fake.sleeps), 5)

    def test_known_reading_resets_unknown_count(self):
        fake = Fake(BAD, LOW, BAD, OK)
        code, _, _ = self.run_main(fake, "wait", "--max-unknown", "2")
        self.assertEqual(code, 0)

    def test_wait_max_wait(self):
        fake = Fake(LOW, LOW, LOW)
        code, lines, _ = self.run_main(fake, "wait", "--interval", "100", "--max-wait", "150")
        self.assertEqual(code, 12)
        self.assertEqual(fake.sleeps, [100, 50])
        self.assertEqual(len(lines), 3)

    def test_max_wait_ignores_wall_clock_steps(self):
        fake = Fake(LOW, LOW, LOW)

        def sleep(seconds):
            fake.sleep(seconds)
            fake.now -= timedelta(days=3)

        with contextlib.redirect_stdout(io.StringIO()):
            code = quota_guard.main(
                ["wait", "--interval", "100", "--max-wait", "150", "--log", str(self.log)],
                runner=fake.runner,
                clock=fake.clock,
                sleep=sleep,
                monotonic=fake.monotonic,
            )
        self.assertEqual(code, 12)
        self.assertEqual(fake.sleeps, [100, 50])

    def test_unwritable_log_keeps_exit_status(self):
        blocker = self.directory / "file"
        blocker.write_text("")
        for reply, expected in ((OK, 0), (LOW, 10)):
            code, lines, err = self.run_main(Fake(reply), "check", log=blocker / "quota.jsonl")
            self.assertEqual(code, expected)
            self.assertEqual(len(lines), 1)
            self.assertIn("cannot write log", err)

    def test_bad_arguments(self):
        for argv in ([], ["check", "--session-min", "nan"], ["wait", "--interval", "0"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    forbidden = mock.Mock(side_effect=AssertionError("must not be called"))
                    quota_guard.main(argv, runner=forbidden, sleep=forbidden)
                self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
