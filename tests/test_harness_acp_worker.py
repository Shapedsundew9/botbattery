"""Tests for tools.harness.acp_worker, against the fake agent over real pipes."""

import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tools.harness import acp_worker as module
from tools.harness.acp_worker import AcpSession, Timings
from tools.harness.contract import Limits
from tools.harness.permissions import worker_options
from tools.harness.worker import Handlers, StopReason, Usage, WorkerError, WorkerSpec

TEST_TIMEOUT = 30
AGENT = str(Path(__file__).with_name("fake_acp_agent.py"))
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
# The grace is long for agents that answer a cancel, and short for those that never do.
QUICK = Timings(start=10, cancel_grace=5, close_wait=0.2, cancel_poll=0.02)
DEAF = Timings(start=10, cancel_grace=0.3, close_wait=0.2, cancel_poll=0.02)


def stop_test(signum, frame):
    raise AssertionError(f"the test took over {TEST_TIMEOUT} s")


def alive(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rpartition(")")[2].split()[0] != "Z"


class SessionCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, stop_test))
        self.addCleanup(signal.alarm, 0)
        signal.alarm(TEST_TIMEOUT)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.records, self.asked, self.submitted = [], [], []
        self.allow = True
        self.answers = []
        self.cancel = False

    def permission(self, name, tool_input):
        self.asked.append((name, tool_input))
        if isinstance(self.allow, Exception):
            raise self.allow
        return self.allow

    def submit(self, arguments):
        self.submitted.append(arguments)
        answer = self.answers.pop(0) if self.answers else {"accepted": True}
        if isinstance(answer, Exception):
            raise answer
        return answer

    def session(self, **kwargs):
        handlers = Handlers(
            self.permission, self.submit,
            lambda kind, data: self.records.append((kind, data)), lambda: self.cancel,
        )
        spec = WorkerSpec("run-1", self.root, str(self.root), "some-model",
                          Limits(minutes=1, turns=1, tokens=1))
        kwargs.setdefault("timings", QUICK)
        session = AcpSession([sys.executable, AGENT], ENV, spec, handlers, **kwargs)
        self.addCleanup(session.close)
        return session

    def prompt(self, session, *steps, seconds=10, turns=100, tokens=None):
        return session.prompt(json.dumps(steps), seconds=seconds, turns=turns, tokens=tokens)

    def notes(self, *steps, session=None):
        result = self.prompt(session or self.session(), *steps)
        self.assertEqual(result.stop_reason, StopReason.FINISHED)
        return json.loads(result.text)

    def dropped(self):
        return [data["reason"] for kind, data in self.records if kind == "acp.dropped"]


class TurnTests(SessionCase):
    def test_a_full_turn_with_an_accepted_submission(self):
        session = self.session()
        result = self.prompt(
            session, {"write": "new.txt", "content": "x"}, {"submit": {"outcome": "done"}},
            {"usage": {"inputTokens": 1, "outputTokens": 2, "cachedReadTokens": 3,
                       "cachedWriteTokens": 4}},
        )
        self.assertEqual(result.stop_reason, StopReason.FINISHED)
        self.assertEqual(result.usage, Usage(1, 2, 3, 4))
        self.assertEqual((self.root / "new.txt").read_text(), "x")
        self.assertEqual(self.submitted, [{"outcome": "done"}])
        discover, tools, answer = json.loads(result.text)
        self.assertEqual(discover["supportedVersions"], ["2026-07-28"])
        self.assertEqual(tools, ["submit"])
        self.assertEqual(json.loads(answer["content"][0]["text"]), {"accepted": True})
        self.assertIn("acp.received", [kind for kind, _ in self.records])

    def test_refused_and_then_accepted(self):
        self.answers = [{"accepted": False}]
        self.notes({"submit": 1, "if_refused": [{"submit": [2]}]})
        self.assertEqual(self.submitted, [1, [2]])

    def test_a_failing_submit_handler_gives_no_details(self):
        self.answers = [RuntimeError("secret path")]
        answer = self.notes({"submit": {}})[2]
        self.assertTrue(answer["isError"])
        self.assertEqual(answer["content"][0]["text"], "internal error, try again")

    def test_two_prompts_in_one_session(self):
        session = self.session()
        self.assertEqual(self.prompt(session, {"text": "one"}).text, "one")
        self.assertEqual(self.prompt(session, {"text": "two"}).text, "two")

    def test_the_session_is_set_up_before_the_first_prompt(self):
        [history] = self.notes({"history": True})
        self.assertEqual(
            [message["method"] for message in history],
            ["initialize", "session/new", "session/set_mode", "session/prompt"],
        )
        new = history[1]["params"]
        self.assertEqual(new["cwd"], str(self.root))
        self.assertEqual(new["mcpServers"][0]["type"], "acp")
        self.assertEqual(new["_meta"]["claudeCode"]["options"],
                         worker_options() | {"model": "some-model"})
        self.assertEqual(history[2]["params"]["modeId"], "default")

    def test_the_environment_is_exactly_the_given_one(self):
        with mock.patch.dict(os.environ, {"HARNESS_SECRET": "s"}):
            self.assertEqual(self.notes({"env": True}), [sorted(ENV)])

    def test_an_unknown_method_is_refused(self):
        [response] = self.notes({"request": "fs/read_text_file"})
        self.assertEqual(response["error"]["code"], -32601)

    def test_a_lone_surrogate_in_the_text_is_replaced(self):
        result = self.prompt(self.session(), {"text": "a\ud800b"})
        self.assertEqual(result.text, "a?b")

    def test_an_answer_sent_before_the_prompt_is_not_taken(self):
        early = [
            json.dumps({"id": number, "result": {"stopReason": "end_turn"}})
            for number in range(20)
        ]
        session = self.session()
        self.prompt(session, {"after": early})
        self.assertEqual(self.prompt(session, {"sleep": 0.2}, {"text": "ok"}).text, "ok")

    def test_another_server_id_is_refused(self):
        call = {"serverId": "other", "method": "tools/call", "params": {"name": "submit"}}
        [response] = self.notes({"request": "mcp/message", "params": call})
        self.assertEqual(response["result"]["error"]["code"], -32602)
        self.assertEqual(self.submitted, [])

    def test_text_is_the_last_message_and_is_cut(self):
        result = self.prompt(self.session(), {"text": "first"}, {"text": "y" * 9000})
        self.assertEqual(result.text, "y" * 4000)

    def test_odd_usage_counts_as_zero(self):
        result = self.prompt(self.session(), {"usage": {
            "inputTokens": -1, "outputTokens": "9", "cachedReadTokens": 10**30,
            "cachedWriteTokens": True,
        }})
        self.assertEqual(result.usage, Usage())

    def test_stderr_is_redacted_and_limited(self):
        log = self.root / "err.log"
        script = "import sys; sys.stderr.write('a tok-123 b' + 'z' * 5000)"
        spec = WorkerSpec("r", self.root, "/", "m", Limits(minutes=1, turns=1, tokens=1))
        handlers = Handlers(self.permission, self.submit, lambda *a: None, lambda: False)
        with mock.patch.object(module, "MAX_STDERR", 100), self.assertRaises(WorkerError):
            AcpSession([sys.executable, "-c", script], ENV, spec, handlers,
                       timings=QUICK, stderr_path=log, secrets=["tok-123"])
        self.assertEqual(log.read_text(), ("a [redacted] b" + "z" * 100)[:100])

    def test_a_worker_that_cannot_start(self):
        spec = WorkerSpec("r", self.root, "/", "m", Limits(minutes=1, turns=1, tokens=1))
        handlers = Handlers(self.permission, self.submit, lambda *a: None, lambda: False)
        for command in (["/nonexistent"], ["true"], ["sleep", "20"]):
            with self.subTest(command), self.assertRaises(WorkerError):
                AcpSession(command, ENV, spec, handlers,
                           timings=Timings(start=0.3, close_wait=0.1))

    def test_a_closed_session_takes_no_prompt(self):
        session = self.session()
        session.close()
        session.close()
        with self.assertRaises(WorkerError):
            self.prompt(session)


class PermissionTests(SessionCase):
    def outcome(self, **step):
        step.setdefault("name", "Bash")
        step.setdefault("input", {"command": "ls"})
        [outcome] = self.notes({"permission": step})
        return outcome.get("optionId", outcome["outcome"])

    def test_allowed_is_once_and_never_always(self):
        self.assertEqual(self.outcome(), "id-allow_once")
        self.assertEqual(self.asked, [("Bash", {"command": "ls"})])

    def test_only_true_allows(self):
        for self.allow in (False, "yes", RuntimeError("x")):
            with self.subTest(self.allow):
                self.assertEqual(self.outcome(), "id-reject_once")

    def test_no_fitting_option_is_cancelled(self):
        options = [{"optionId": "a", "kind": "allow_always"}, {"optionId": "b"}, "x"]
        self.assertEqual(self.outcome(options=options), "cancelled")
        self.assertEqual(self.outcome(options=7), "cancelled")

    def test_a_subagent_names_the_tool_in_meta(self):
        self.assertEqual(self.outcome(name=None, meta_name="Read"), "id-allow_once")
        self.assertEqual(self.asked[0][0], "Read")

    def test_another_session_id_is_denied(self):
        self.assertEqual(self.outcome(session="other"), "id-reject_once")
        self.assertEqual(self.asked, [])

    def test_a_request_while_cancelling_is_answered_cancelled(self):
        session = self.session()
        self.cancel = True
        ask = {"name": "Bash", "input": {"command": "ls"}}
        result = self.prompt(
            session, {"ignore_cancel": True}, {"sleep": 1}, {"permission": ask},
            {"ignore_cancel": False},
        )
        self.assertEqual(result.stop_reason, StopReason.CANCELLED)
        self.assertEqual(json.loads(result.text), [{"outcome": "cancelled"}])
        self.assertEqual(self.asked, [])

    def test_names_that_disagree_are_denied(self):
        self.assertEqual(self.outcome(meta_name="Read"), "id-reject_once")
        self.assertEqual(self.asked, [])


class LimitTests(SessionCase):
    def check(self, reason, *steps, timings=QUICK, cancel=False, **limits):
        session = self.session(timings=timings)
        self.cancel = cancel  # only now: a cancel request also ends a start-up
        start = time.monotonic()
        result = self.prompt(session, *steps, **limits)
        self.assertEqual(result.stop_reason, reason)
        self.assertLess(time.monotonic() - start, 10)
        return session

    def test_time(self):
        session = self.check(StopReason.TIME_LIMIT, {"sleep": 20}, seconds=0.2)
        self.assertEqual(self.prompt(session, {"text": "ok"}).text, "ok")

    def test_an_agent_that_ignores_cancel(self):
        session = self.check(
            StopReason.TIME_LIMIT, {"ignore_cancel": True}, {"sleep": 20}, seconds=0.2,
            timings=DEAF,
        )
        again = self.prompt(session, {"text": "no"})
        self.assertEqual(again.stop_reason, StopReason.PROTOCOL_ERROR)

    def test_turns_by_message(self):
        steps = [{"text": "a"}, {"text": "b"}, {"text": "c"}, {"sleep": 20}]
        self.check(StopReason.TURN_LIMIT, *steps, turns=2)

    def test_turns_by_tool_call(self):
        steps = [{"tool_call": "1"}, {"tool_call": "2"}, {"sleep": 20}]
        self.check(StopReason.TURN_LIMIT, *steps, turns=1)

    def test_turns_within_the_limit(self):
        self.check(StopReason.FINISHED, {"text": "a"}, {"text": "b"}, turns=2)

    def test_the_result_counts_the_turns(self):
        session = self.session(timings=QUICK)
        self.assertEqual(self.prompt(session, {"text": "a"}, {"text": "b"}).turns, 2)

    def test_tokens(self):
        usage = {"usage": {"inputTokens": 6, "outputTokens": 5}}
        self.check(StopReason.TOKEN_LIMIT, usage, tokens=10)
        self.check(StopReason.FINISHED, usage, tokens=11)

    def test_cancel(self):
        self.check(StopReason.CANCELLED, {"sleep": 20}, cancel=True)

    def test_the_first_reason_wins(self):
        self.check(
            StopReason.CANCELLED, {"ignore_cancel": True}, {"sleep": 20}, seconds=0.2,
            timings=DEAF, cancel=True,
        )

    def test_death_in_mid_turn(self):
        session = self.check(StopReason.DIED, {"text": "a"}, {"exit": 1})
        self.assertEqual(self.prompt(session).stop_reason, StopReason.DIED)

    def test_death_while_a_child_holds_the_pipes(self):
        self.check(StopReason.DIED, {"child": 20}, {"exit": 0})

    def test_an_agent_that_does_not_read(self):
        self.answers = [{"big": "x" * 4_000_000}]
        session = self.check(
            StopReason.TIME_LIMIT, {"deaf": 20}, seconds=0.5, timings=DEAF
        )
        session.close()

    def test_unsent_answers_are_bounded(self):
        self.answers = [{"big": "x" * 100_000} for _ in range(100)]
        with mock.patch.object(module, "MAX_PENDING", 300_000):
            session = self.check(
                StopReason.TIME_LIMIT, {"deaf": 20, "times": 100}, seconds=1, timings=DEAF
            )
        self.assertLess(len(self.submitted), 10)
        self.assertLess(len(session._out), 500_000)


class HostileTests(SessionCase):
    def test_junk_and_odd_messages_are_dropped(self):
        odd = ["junk", "[1]", '{"id": 999, "result": {}}', '{"id": {}, "method": "x"}',
               '{"id": 1' + "0" * 5000 + "}", '{"method": "session/update", "params": 3}',
               '{"method": "session/update", "params": {"update": []}}', "\xff"]
        result = self.prompt(self.session(), *[{"raw": line} for line in odd], {"text": "ok"})
        self.assertEqual((result.stop_reason, result.text), (StopReason.FINISHED, "ok"))
        self.assertEqual(len(self.dropped()), 6)

    def test_a_second_response_and_wrong_types(self):
        answer = {"stopReason": ["x"], "usage": 1}
        session = self.session()
        result = self.prompt(session, {"answer": answer, "times": 2})
        self.assertEqual(result.stop_reason, StopReason.PROTOCOL_ERROR)
        self.assertEqual(self.prompt(session, {"text": "ok"}).text, "ok")
        self.assertIn("unexpected message", self.dropped())

    def test_utf_16_and_32_cannot_get_past_the_depth_limit(self):
        # In these encodings, U+0122 holds the byte of a quote, which hides the brackets.
        deep = "[" * 200 + "]" * 200
        text = '{"method": "deep", "params": {"\u0122": ' + deep + "}}"
        lines = [text.encode(name).decode("latin-1") for name in ("utf-16-le", "utf-32-le")]
        result = self.prompt(self.session(), *[{"bytes": line} for line in lines], {"text": "ok"})
        self.assertEqual(result.text, "ok")
        methods = [data.get("method") for kind, data in self.records if kind == "acp.received"]
        self.assertNotIn("deep", methods)

    def test_a_huge_line_is_dropped(self):
        with mock.patch.object(module, "MAX_LINE", 100_000):
            result = self.prompt(self.session(), {"huge": 300_000}, {"text": "ok"})
        self.assertEqual(result.text, "ok")
        self.assertEqual(self.dropped(), ["line too long"])

    def test_deep_nesting_is_dropped_before_parsing(self):
        brackets = json.dumps({"method": "x", "params": {"s": "[{" * 200}})
        result = self.prompt(
            self.session(), {"deep": 101}, {"deep": 1_000_000}, {"raw": brackets}, {"text": "ok"}
        )
        self.assertEqual(result.text, "ok")
        self.assertEqual(self.dropped(), ["nested too deeply"] * 2)

    def test_too_many_bad_lines_end_the_session(self):
        session = self.session()
        result = self.prompt(session, {"raw": "junk", "times": 1100}, {"sleep": 20})
        self.assertEqual(result.stop_reason, StopReason.PROTOCOL_ERROR)
        self.assertEqual(len(self.dropped()), 1001)

    def test_a_flood_waits_in_a_bounded_queue(self):
        sizes = []
        session = self.session()
        record = session._update

        def slow(params):
            sizes.append(session._queue.qsize())
            if len(sizes) == 1:  # stop reading until the queue is full, or for 5 s
                deadline = time.monotonic() + 5
                while not session._queue.full() and time.monotonic() < deadline:
                    time.sleep(0.01)
                time.sleep(0.1)
                sizes.append(session._queue.qsize())
            record(params)

        session._update = slow
        result = self.prompt(session, {"flood": 3000})
        self.assertEqual(result.stop_reason, StopReason.FINISHED)
        self.assertEqual(max(sizes), module.QUEUE_SIZE)

    def test_a_flood_does_not_hold_off_the_time_limit(self):
        result = self.prompt(self.session(timings=DEAF), {"flood": 10**9}, seconds=0.3)
        self.assertEqual(result.stop_reason, StopReason.TIME_LIMIT)


class CloseTests(SessionCase):
    def test_an_agent_that_ignores_sigterm(self):
        session = self.session(timings=DEAF)
        pid = session._process.pid
        self.prompt(session, {"ignore_sigterm": True}, {"ignore_cancel": True},
                    {"linger": 20}, seconds=1)
        session.close()
        self.assertFalse(alive(pid))
        self.assertIsNotNone(session._process.returncode)

    def test_a_child_left_behind_is_killed(self):
        session = self.session()
        [child] = self.notes({"child": 20}, session=session)
        self.assertTrue(alive(child))
        session.close()
        deadline = time.monotonic() + 2
        while alive(child) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(alive(child))
        self.assertFalse(session._reader.is_alive() or session._drainer.is_alive())


if __name__ == "__main__":
    unittest.main()
