"""Tests for botbattery.acp_worker, against the fake agent over real pipes."""

import gc
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from botbattery import acp_worker as module
from botbattery.acp_worker import AcpSession, Timings
from botbattery.adapters.claude import DIALECT, worker_options
from botbattery.contract import Limits, MessageField
from botbattery.store import Role
from botbattery.worker import (
    Handlers,
    QuotaWindow,
    StopReason,
    Usage,
    WorkerError,
    WorkerSpec,
)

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

    def session(self, role=Role.CODER, message={}, **kwargs):
        handlers = Handlers(
            self.permission, self.submit,
            lambda kind, data: self.records.append((kind, data)), lambda: self.cancel,
        )
        spec = WorkerSpec("run-1", self.root, str(self.root), "some-model",
                          Limits(minutes=1, turns=1, tokens=1), role=role,
                          message=message)
        kwargs.setdefault("timings", QUICK)
        kwargs.setdefault("dialect", DIALECT)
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

    def test_each_role_is_served_its_own_submit_tool(self):
        for role, fields in [
            (Role.CODER,
             ["contract_version", "decisions", "files_changed", "outcome", "summary"]),
            (Role.REVIEWER, ["answer", "findings"]),
        ]:
            with self.subTest(role):
                ((tool,),) = self.notes({"tools": True}, session=self.session(role))
                self.assertEqual(tool["name"], "submit")
                self.assertEqual(sorted(tool["inputSchema"]["properties"]), fields)

    def test_only_a_coder_is_served_the_fields_of_the_message(self):
        fields = {"note": MessageField(type="text", description="d")}
        for role, served in ((Role.CODER, True), (Role.REVIEWER, False)):
            with self.subTest(role):
                session = self.session(role, message=fields)
                ((tool,),) = self.notes({"tools": True}, session=session)
                properties = tool["inputSchema"]["properties"]
                self.assertEqual("message" in properties, served)
                if served:
                    self.assertEqual(list(properties["message"]["properties"]), ["note"])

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


# The six model requests of a real run: input, output, cache read, cache write.
REAL_REQUESTS = (
    (2, 131, 0, 10321), (2, 2441, 10321, 9241), (2, 721, 19562, 2621),
    (2, 299, 22183, 775), (2, 700, 22958, 500), (2, 325, 23458, 737),
)


def counts(inp=None, out=None, read=None, write=None):
    names = ("input_tokens", "output_tokens", "cache_read_input_tokens",
             "cache_creation_input_tokens")
    return {name: value for name, value in zip(names, (inp, out, read, write))
            if value is not None}


def start(message_id, usage, **step):
    message = {"id": message_id, "usage": usage}
    return {"stream": {"type": "message_start", "message": message}, **step}


def delta(usage, **step):
    return {"stream": {"type": "message_delta", "usage": usage}, **step}


def cost(amount, currency="USD"):
    update = {"sessionUpdate": "usage_update", "cost": {"amount": amount, "currency": currency}}
    return {"notify": "session/update", "params": {"update": update}}


def quota(*meters, pool="plan"):
    return {"notify": "quota/status_update",
            "params": {"pools": [{"poolId": pool, "state": "available", "meters": list(meters)}]}}


class LiveCase(SessionCase):
    def setUp(self):
        super().setUp()
        self.live, self.windows = [], []

    def session(self, env=ENV, record=None, **kwargs):
        handlers = Handlers(
            self.permission, self.submit,
            record or (lambda kind, data: self.records.append((kind, data))), lambda: self.cancel,
            usage=self.live.append, quota=self.windows.append,
        )
        spec = WorkerSpec("run-1", self.root, str(self.root), "some-model",
                          Limits(minutes=1, turns=1, tokens=1))
        kwargs.setdefault("timings", QUICK)
        kwargs.setdefault("dialect", DIALECT)
        session = AcpSession([sys.executable, AGENT], env, spec, handlers, **kwargs)
        self.addCleanup(session.close)
        return session

    def sent(self):
        return [data for kind, data in self.records if kind == "acp.sent"]


class WireTests(LiveCase):
    def test_the_exact_start_up_messages(self):
        session = self.session()
        [history] = self.notes({"history": True}, session=session)
        server_id = history[1]["params"]["mcpServers"][0]["serverId"]
        self.assertEqual([message["params"] for message in history[:3]], [
            {"protocolVersion": 1, "clientCapabilities": {"fs": {}, "auth": {}}},
            {
                "cwd": str(self.root),
                "mcpServers": [{"type": "acp", "name": "botbattery", "serverId": server_id}],
                "_meta": {"claudeCode": {
                    "options": worker_options() | {"model": "some-model"},
                    "emitRawSDKMessages": [{"type": "stream_event"}],
                }},
            },
            {"sessionId": "fake-session", "modeId": "default"},
        ])
        ids = [message["id"] for message in history]
        self.assertEqual(len(set(ids)), 4)
        self.assertGreater(min(ids), 1000)  # not what the SDK counts
        self.assertEqual(history[3]["params"]["prompt"][0]["type"], "text")

    def test_the_ids_that_the_sdk_counts_are_not_taken(self):
        guesses = [{"raw": json.dumps({"id": number, "result": {"stopReason": "refusal"}})}
                   for number in range(10)]
        session = self.session()
        result = self.prompt(session, *guesses, {"text": "ok"})
        self.assertEqual((result.stop_reason, result.text), (StopReason.FINISHED, "ok"))
        self.assertEqual(self.dropped(), ["unexpected message"] * 10)

    def test_odd_fields_of_responses_are_tolerated(self):
        session = self.session()
        for answer in ({"stopReason": "end_turn", "usage": "x", "_meta": 3, "userMessageId": 7},
                       {"stopReason": "end_turn", "_meta": {"quota": []}}):
            with self.subTest(answer):
                result = self.prompt(session, {"answer": answer})
                self.assertEqual(result.stop_reason, StopReason.FINISHED)


class LiveCountTests(LiveCase):
    def real_run(self):
        steps = []
        for number, (inp, out, read, write) in enumerate(REAL_REQUESTS):
            steps.append(start(f"msg_{number}", counts(inp, 1, read, write)))
            steps.append(delta(counts(out=out)))
        return steps

    def test_the_six_requests_of_a_real_run(self):
        row = {"model": "m", "token_count": {
            "inputTokens": 2338, "outputTokens": 4633, "cachedInputTokens": 98482,
            "cachedWriteTokens": 24195, "totalTokens": 1}}
        result = self.prompt(
            self.session(), *self.real_run(), {"meta": {"quota": {"model_usage": [row]}}},
            {"usage": {"inputTokens": 12, "outputTokens": 4617, "cachedReadTokens": 98482,
                       "cachedWriteTokens": 24195}},
        )
        self.assertEqual(self.live[-1].total, 127_306)
        self.assertEqual(result.usage, Usage(2338, 4633, 98482, 24195))
        self.assertEqual(result.usage.total, 129_648)
        self.assertEqual(result.turns, 6)

    def test_the_rows_of_all_models_are_summed(self):
        row = {"token_count": {"inputTokens": 1, "outputTokens": 2, "cachedInputTokens": 3,
                               "cachedWriteTokens": 2**53 - 1}}
        meta = {"quota": {"model_usage": [row, row]}}
        result = self.prompt(self.session(), {"meta": meta})
        self.assertEqual(result.usage, Usage(2, 4, 6, 2**53))

    def test_odd_rows_fall_back_to_usage(self):
        usage = {"usage": {"inputTokens": 5}}
        session = self.session()
        good = {"inputTokens": 1, "outputTokens": 2, "cachedInputTokens": 3,
                "cachedWriteTokens": 4}
        for meta in ({}, [], {"quota": 1}, {"quota": {"model_usage": []}},
                     {"quota": {"model_usage": "x"}}, {"quota": {"model_usage": [1]}},
                     {"quota": {"model_usage": [{"token_count": []}]}},
                     {"quota": {"model_usage": [{"token_count": good | {"inputTokens": -1}}]}},
                     {"quota": {"model_usage": [{"token_count": good | {"inputTokens": True}}]}},
                     {"quota": {"model_usage": [{"token_count": good}, {"token_count": {}}]}}):
            with self.subTest(meta):
                result = self.prompt(session, {"meta": meta}, usage)
                self.assertEqual(result.usage, Usage(5))

    def test_live_counts_when_there_is_no_better_result(self):
        step = start("a", counts(1, 2, 3, 4))
        cases = {
            "death": ([step, {"exit": 1}], {}),
            "error": ([step, {"fail": {"code": 1, "message": "x"}}], {}),
            "no answer": ([step, {"ignore_cancel": True}, {"sleep": 20}], {"seconds": 0.3}),
            "a smaller result": ([step, {"usage": {"inputTokens": 1}}], {}),
        }
        for name, (steps, limits) in cases.items():
            with self.subTest(name):
                result = self.prompt(self.session(timings=DEAF), *steps, **limits)
                self.assertEqual(result.usage, Usage(1, 2, 3, 4))

    def test_counts_are_of_one_turn(self):
        session = self.session()
        self.prompt(session, start("a", counts(10)))
        self.assertEqual(self.prompt(session, start("b", counts(1))).usage, Usage(1))

    def test_values_replace_and_odd_ones_keep(self):
        self.prompt(
            self.session(),
            start("a", counts(5, 1, 7, 9)), start("a", counts(5, 1, 7, 9)),
            delta(counts(None, 40)), delta({"output_tokens": None, "input_tokens": "8"}),
            delta(counts(-1, float("nan"), float("inf"), True)), delta(counts(10**30, 1.5)),
            delta(None), delta([1]),
        )
        self.assertEqual(self.live, [Usage(5, 1, 7, 9), Usage(5, 40, 7, 9)])

    def test_each_agent_has_its_own_last_message(self):
        self.prompt(
            self.session(), start("a", counts(out=1)), start("b", counts(out=1), parent="t"),
            delta(counts(out=10)), delta(counts(out=20), parent="t"),
            delta(counts(out=99), parent="unknown"),
        )
        self.assertEqual(self.live[-1], Usage(output=30))

    def test_a_delta_does_not_go_to_the_message_before_an_unusable_start(self):
        self.prompt(self.session(), start("a", counts(out=1)), start(7, counts(out=1)),
                    delta(counts(out=50)))
        self.assertEqual(self.live, [Usage(output=1)])

    def test_hostile_stream_messages_are_harmless(self):
        def raw(params):
            return {"notify": "_claude/sdkMessage", "params": params}

        def message(event):
            return {"sessionId": "fake-session", "message": {"type": "stream_event",
                                                             "event": event}}

        odd = [3, None, [], {}, "x", True]
        steps = [raw(value) for value in odd]
        steps += [raw({"sessionId": "fake-session", "message": value}) for value in odd]
        steps += [raw(message(value)) for value in odd]
        steps += [raw(message({"type": value})) for value in odd]
        steps += [raw(message({"type": "message_start", "message": value})) for value in odd]
        steps += [start(value, counts(1)) for value in odd if not isinstance(value, str)]
        steps += [start("a", value) for value in odd]
        steps += [start("b", counts(1), parent=value) for value in odd]
        steps.append(start("other", counts(1000), session="other"))
        result = self.prompt(self.session(), *steps, {"text": "ok"})
        self.assertEqual((result.stop_reason, result.text), (StopReason.FINISHED, "ok"))
        self.assertEqual(result.usage, Usage(1))

    def test_sums_are_bounded(self):
        steps = [start(str(number), counts(2**53 - 1)) for number in range(5)]
        result = self.prompt(self.session(), *steps)
        self.assertEqual(result.usage, Usage(2**53))

    def test_thousands_of_ids_count_as_turns_and_are_bounded(self):
        steps = [start(f"m{number}", counts(out=1), parent=f"p{number}")
                 for number in range(3000)]
        session = self.session()
        result = self.prompt(session, *steps, {"sleep": 20}, turns=5)
        self.assertEqual(result.stop_reason, StopReason.TURN_LIMIT)
        self.assertEqual((result.turns, result.usage), (6, Usage(output=6)))

    def test_passing_the_token_limit_cancels_the_turn(self):
        session = self.session()
        begin = time.monotonic()
        result = self.prompt(session, start("a", counts(8, 5)), {"sleep": 20}, tokens=10)
        self.assertLess(time.monotonic() - begin, 10)
        self.assertEqual((result.stop_reason, result.usage), (StopReason.TOKEN_LIMIT, Usage(8, 5)))
        [history] = self.notes({"history": True}, session=session)
        self.assertIn("session/cancel", [message["method"] for message in history])

    def test_only_the_counting_events_are_recorded(self):
        other = {"stream": {"type": "content_block_delta", "delta": {"text": "long"}}}
        self.prompt(self.session(), start("a", counts(1)), other, delta(counts(out=1)))
        kinds = [data["params"]["message"]["event"]["type"] for kind, data in self.records
                 if kind == "acp.received" and data.get("method") == "_claude/sdkMessage"]
        self.assertEqual(kinds, ["message_start", "message_delta"])


class RecordedSessionTests(LiveCase):
    """A real Haiku session, replayed: its notifications, then its response."""

    def recorded(self):
        path = Path(__file__).parent / "fixtures" / "haiku_session.jsonl"
        events = [json.loads(line) for line in path.read_text().splitlines()]
        [at] = [n for n, event in enumerate(events) if event["kind"] == "acp.sent"
                and event["data"].get("method") == "session/prompt"]
        prompt = events[at]["data"]
        received = [e["data"] for e in events[at + 1:] if e["kind"] == "acp.received"]
        [result] = [data["result"] for data in received if data.get("id") == prompt["id"]
                    and "method" not in data]
        notifications = [data for data in received if "method" in data and "id" not in data]
        # The recording's session ID becomes the fake agent's.
        lines = [json.dumps(data).replace(prompt["params"]["sessionId"], "fake-session")
                 for data in notifications]
        return lines, result

    def test_the_replay_gives_the_recorded_counts_cost_and_quota(self):
        lines, response = self.recorded()
        result = self.prompt(self.session(), *[{"raw": line} for line in lines],
                             {"answer": response})

        usage = response["usage"]
        self.assertEqual(self.live[-1], Usage(
            usage["inputTokens"], usage["outputTokens"], usage["cachedReadTokens"],
            usage["cachedWriteTokens"],
        ))
        self.assertEqual(self.live[-1], Usage(8, 406, 27601, 9551))
        self.assertEqual(self.live[-1].total, 37_566)

        [row] = response["_meta"]["quota"]["model_usage"]
        count = row["token_count"]
        self.assertEqual(result.usage, Usage(
            count["inputTokens"], count["outputTokens"], count["cachedInputTokens"],
            count["cachedWriteTokens"],
        ))
        self.assertEqual(result.usage, Usage(1273, 429, 27601, 9551))
        self.assertEqual(result.usage.total, 38_854)
        self.assertAlmostEqual(result.cost, 0.00252801, places=10)
        self.assertEqual((result.stop_reason, result.turns), (StopReason.FINISHED, 4))

        windows = self.windows[-1]
        self.assertEqual([(w.pool, w.meter) for w in windows],
                         [("plan", "five_hour"), ("plan", "seven_day")])
        for window in windows:
            self.assertIsNotNone(window.used_percent)
            self.assertIsNotNone(window.resets_at.utcoffset())


class CompleteTests(LiveCase):
    def test_only_final_counts_that_cover_the_live_ones_are_complete(self):
        step = start("a", counts(1, 2, 3, 4))
        usage = {"usage": {"inputTokens": 100, "outputTokens": 100}}
        sleep = {"sleep": 20}
        cases = {
            "final counts": ([step, usage], {}, True),
            "no counts": ([step], {}, False),
            "half the counts": ([step, {"usage": {"inputTokens": 100}}], {}, False),
            "below the live ones": (
                [step, {"usage": {"inputTokens": 1, "outputTokens": 1}}], {}, False),
            "ignores the cancel": (
                [step, {"ignore_cancel": True}, sleep], {"seconds": 0.3}, False),
            "dies after the cancel": (
                [step, {"ignore_cancel": True}, {"sleep": 0.6}, {"exit": 1}],
                {"seconds": 0.3}, False),
            "answers the cancel with counts": ([usage, step, sleep], {"seconds": 0.5}, True),
            "answers the cancel without": ([step, sleep], {"seconds": 0.5}, False),
        }
        for name, (steps, limits, complete) in cases.items():
            with self.subTest(name):
                timings = DEAF if "ignores" in name else QUICK
                result = self.prompt(self.session(timings=timings), *steps, **limits)
                self.assertIs(result.complete, complete)


class CostTests(LiveCase):
    def test_a_turn_costs_what_the_total_grew(self):
        session = self.session()
        self.assertAlmostEqual(self.prompt(session, cost(0.1), cost(0.25)).cost, 0.25)
        self.assertAlmostEqual(self.prompt(session, cost(0.4)).cost, 0.15)
        self.assertIsNone(self.prompt(session, {"text": "no total"}).cost)
        self.assertIsNone(self.prompt(session, cost(0.3)).cost)  # smaller
        self.assertAlmostEqual(self.prompt(session, cost(1)).cost, 0.7)

    def test_unusable_totals(self):
        odd = [cost(value) for value in
               (-1, float("nan"), float("inf"), True, "1", None, [1], 10**400)]
        odd += [cost(1, "EUR"), cost(1, None)]
        odd += [{"notify": "session/update",
                 "params": {"update": {"sessionUpdate": "usage_update", "cost": value}}}
                for value in (1, [], "x", None)]
        self.assertIsNone(self.prompt(self.session(), *odd).cost)

    def test_the_cost_is_known_after_a_death(self):
        self.assertEqual(self.prompt(self.session(), cost(2), {"exit": 1}).cost, 2)


class QuotaTests(LiveCase):
    def test_a_snapshot(self):
        self.prompt(self.session(), quota(
            {"meterId": "five_hour", "usedPercent": 12, "resetsAt": "2026-12-25T06:10:00.000Z",
             "status": "ok"},
            {"meterId": "seven_day"},
        ))
        self.assertEqual(self.windows, [(
            QuotaWindow("plan", "five_hour", 12.0, datetime(2026, 12, 25, 6, 10, tzinfo=UTC)),
            QuotaWindow("plan", "seven_day", None, None),
        )])

    def test_odd_values_are_unknown_and_never_zero(self):
        percents = (-1, float("nan"), float("inf"), True, "3", None, [], 10**400)
        times = (1, None, "soon", "2026-12-25T06:10:00", "9999-12-31T23:59:59-23:00", [], "")
        meters = [{"meterId": f"p{n}", "usedPercent": value} for n, value in enumerate(percents)]
        meters += [{"meterId": f"t{n}", "resetsAt": value} for n, value in enumerate(times)]
        self.prompt(self.session(), quota(*meters))
        [windows] = self.windows
        self.assertEqual(len(windows), len(percents) + len(times))
        self.assertEqual({(w.used_percent, w.resets_at) for w in windows}, {(None, None)})

    def test_nothing_usable_is_an_empty_snapshot(self):
        odd = [3, None, [], "x", {}, {"pools": 1}, {"pools": [1]}, {"pools": [{"meters": 2}]},
               {"pools": [{"poolId": 1, "meters": [{"meterId": "a"}]}]},
               {"pools": [{"poolId": "a", "meters": [1, {}, {"meterId": ""}, {"meterId": 2}]}]}]
        steps = [{"notify": "quota/status_update", "params": value} for value in odd]
        result = self.prompt(self.session(), *steps)
        self.assertEqual(result.stop_reason, StopReason.FINISHED)
        self.assertEqual(self.windows, [()] * len(odd))

    def test_the_number_and_the_names_are_bounded(self):
        meters = [{"meterId": "m\ud800" + "x" * 1000}] * 2000
        self.prompt(self.session(), quota(*meters, pool="p" * 1000))
        [windows] = self.windows
        self.assertEqual(len(windows), 50)
        self.assertEqual((len(windows[0].pool), len(windows[0].meter)), (100, 100))
        windows[0].meter.encode()

    def test_it_comes_during_the_start_up_too(self):
        line = json.dumps({"method": "quota/status_update", "params": {"pools": []}})
        self.session(env=ENV | {"FAKE_STARTUP_LINE": line})
        self.assertEqual(self.windows, [()])


class PlanLimitTests(LiveCase):
    LIMIT = {"fail": {"code": -32003, "message": "limit"}}

    def test_the_plan_limit_and_another_prompt(self):
        session = self.session()
        self.assertEqual(self.prompt(session, self.LIMIT).stop_reason, StopReason.PLAN_LIMIT)
        self.assertEqual(self.prompt(session, {"text": "ok"}).text, "ok")

    def test_an_earlier_reason_wins(self):
        result = self.prompt(
            self.session(), {"ignore_cancel": True}, {"sleep": 0.5}, self.LIMIT, seconds=0.1
        )
        self.assertEqual(result.stop_reason, StopReason.TIME_LIMIT)
        result = self.prompt(self.session(), start("a", counts(20)), self.LIMIT, tokens=10)
        self.assertEqual(result.stop_reason, StopReason.TOKEN_LIMIT)

    def test_other_errors_are_protocol_errors(self):
        session = self.session()
        for error in ({"code": -32000, "message": "x"}, {"code": "-32003"}, [-32003],
                      "x", None, 3, {}, {"code": 10**30, "message": ["x"], "data": {"a": 1}}):
            with self.subTest(error):
                result = self.prompt(session, {"fail": error} if error is not None else
                                     {"raw": "junk"}, {"answer": {}})
                self.assertEqual(result.stop_reason, StopReason.PROTOCOL_ERROR)

    def test_an_error_that_is_a_list_alone(self):
        result = self.prompt(self.session(), {"fail": ["x"]})
        self.assertEqual(result.stop_reason, StopReason.PROTOCOL_ERROR)

    def test_a_refused_start_up_gives_no_text_of_the_worker(self):
        line = 'import sys, json; m = json.loads(input()); ' \
            'print(json.dumps({"id": m["id"], "error": ["hostile"]}), flush=True); input()'
        spec = WorkerSpec("r", self.root, "/", "m", Limits(minutes=1, turns=1, tokens=1))
        handlers = Handlers(self.permission, self.submit, lambda *a: None, lambda: False)
        with self.assertRaisesRegex(WorkerError, "refused initialize") as caught:
            AcpSession([sys.executable, "-c", line], ENV, spec, handlers, timings=QUICK)
        self.assertNotIn("hostile", str(caught.exception))


class Lost(Exception):
    pass


class FailingHandlerTests(LiveCase):
    def failing(self, wanted):
        def record(kind, data):
            if wanted(kind, data):
                raise Lost("the record is lost")

        return record

    def test_an_exception_from_record_comes_out_unchanged(self):
        cases = {
            "the prompt is sent": lambda kind, data: data.get("method") == "session/prompt",
            "a message arrives": lambda kind, data: data.get("method") == "session/update",
            "the cancel is sent": lambda kind, data: data.get("method") == "session/cancel",
            "the answer arrives": lambda kind, data: "stopReason" in str(data.get("result")),
        }
        for name, wanted in cases.items():
            with self.subTest(name), self.assertNoLogs("acp", level="DEBUG"):
                session = self.session(record=self.failing(wanted))
                pid = session._process.pid
                with self.assertRaisesRegex(Lost, "the record is lost"):
                    self.prompt(session, {"text": "a"}, seconds=0.3 if "cancel" in name else 10,
                                *([{"sleep": 20}] if "cancel" in name else []))
                session.close()
                self.assertFalse(alive(pid))
                self.assertTrue(session._loop.is_closed())

    def test_an_exception_from_record_in_the_constructor(self):
        for method in ("initialize", "session/set_mode"):
            with self.subTest(method), self.assertRaises(Lost):
                self.session(record=self.failing(
                    lambda kind, data, method=method: data.get("method") == method
                ))

    def test_a_signal_during_the_event_loop_comes_out_afterwards(self):
        def interrupt(signum, frame):
            raise Lost("signal")

        self.addCleanup(signal.signal, signal.SIGUSR1, signal.signal(signal.SIGUSR1, interrupt))

        def record(kind, data):  # called by the SDK, inside the event loop
            if data.get("method") == "session/prompt":
                signal.raise_signal(signal.SIGUSR1)
                self.records.append("after the signal")

        session = self.session(record=record)
        with self.assertRaisesRegex(Lost, "signal"):
            self.prompt(session)
        self.assertEqual(self.records, ["after the signal"])
        self.assertIs(signal.getsignal(signal.SIGUSR1), interrupt)

    def test_nothing_is_printed_and_nothing_is_left(self):
        script = CHILD.format(agent=AGENT, root=str(self.root))
        for how in ("record", "signal", "interrupt"):
            with self.subTest(how):
                done = subprocess.run(
                    [sys.executable, "-X", "dev", "-c", script, how], capture_output=True,
                    timeout=20, check=False,
                )
                self.assertEqual((done.returncode, done.stderr.decode()), (0, ""))
                self.assertEqual(done.stdout.decode().split(), ["raised", "1", "0"])


def mask():
    return signal.pthread_sigmask(signal.SIG_BLOCK, [])


class SignalTests(LiveCase):
    def handle(self, *numbers):
        """Install a handler that notes the signal and raises; return the notes."""
        seen = []

        def handler(number, frame):
            seen.append(number)
            raise Lost(number)

        for number in numbers:
            self.addCleanup(signal.signal, number, signal.signal(number, handler))
        return seen, handler

    def test_two_signals_in_one_step_are_both_handled(self):
        both = (signal.SIGINT, signal.SIGTERM)
        seen, handler = self.handle(*both)
        during = []

        def record(kind, data):  # called by the SDK, inside one step of the event loop
            if data.get("method") == "session/prompt":
                for number in both:
                    os.kill(os.getpid(), number)
                time.sleep(0.05)  # another thread would take them now
                during.append(list(seen))

        session = self.session(record=record)  # its two threads run
        before = mask()
        try:
            try:
                self.prompt(session)
            except Lost:
                pass
            for _ in range(1000):  # the second handler runs at once after the first
                pass
        except Lost:
            pass
        self.assertEqual(during, [[]])
        self.assertEqual(sorted(seen), sorted(both))
        self.assertEqual([signal.getsignal(number) for number in both], [handler] * 2)
        self.assertEqual(mask(), before)

    def test_a_signal_pending_just_before_the_step_leaves_the_mask(self):
        real, before = signal.pthread_sigmask, mask()
        self.addCleanup(real, signal.SIG_SETMASK, before)

        def pending(how, numbers):
            result = real(how, numbers)
            if how == signal.SIG_BLOCK and numbers:
                raise Lost("a handler ran in the blocking call, after the mask was set")
            return result

        with mock.patch.object(module.signal, "pthread_sigmask", pending), \
                self.assertRaises(Lost), module._signals_held():
            self.fail("the block is not entered")
        self.assertEqual(mask(), before)

    def test_the_worker_blocks_no_signal(self):
        session = self.session()
        status = Path(f"/proc/{session._process.pid}/status").read_text()
        [blocked] = [line.split()[1] for line in status.splitlines()
                     if line.startswith("SigBlk:")]
        self.assertEqual(int(blocked, 16), 0)


class InterruptedCloseTests(LiveCase):
    def stubborn(self, close_wait):
        """Return a session whose agent ignores SIGTERM, with a child in its group."""
        timings = Timings(start=10, cancel_grace=0.3, close_wait=close_wait, cancel_poll=0.02)
        session = self.session(timings=timings)
        [child] = self.notes({"child": 20}, session=session)
        self.prompt(session, {"ignore_sigterm": True}, {"ignore_cancel": True},
                    {"linger": 20}, seconds=0.3)
        self.addCleanup(self.kill, session._process.pid)
        return session, session._process.pid, child

    def kill(self, group):
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def assert_dead(self, *pids):
        deadline = time.monotonic() + 2
        while any(map(alive, pids)) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([pid for pid in pids if alive(pid)], [])

    def assert_released(self, session):
        self.assertFalse(session._reader.is_alive() or session._drainer.is_alive())
        self.assertTrue(session._loop.is_closed())
        self.assertTrue(session._process.stdout.closed)

    def test_a_signal_during_the_wait_still_kills_the_group(self):
        def interrupt(signum, frame):
            raise Lost("again")

        self.addCleanup(signal.signal, signal.SIGUSR1, signal.signal(signal.SIGUSR1, interrupt))
        session, pid, child = self.stubborn(close_wait=3)
        timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGUSR1))
        timer.start()
        self.addCleanup(timer.cancel)
        with self.assertRaises(Lost):
            session.close()
        self.assert_dead(pid, child)
        with self.assertRaises(WorkerError):
            self.prompt(session)
        session.close()
        self.assert_released(session)

    def test_a_close_that_did_not_finish_is_finished_by_the_next(self):
        session, pid, child = self.stubborn(close_wait=0.1)
        real = session._signal

        def interrupted(signum):
            if signum == signal.SIGKILL:
                session._signal = real
                raise Lost("before the kill")
            real(signum)

        session._signal = interrupted
        with self.assertRaises(Lost):
            session.close()
        self.assertTrue(alive(pid))
        with self.assertRaises(WorkerError):
            self.prompt(session)
        session.close()
        self.assert_dead(pid, child)
        self.assert_released(session)


class HalfBuiltTests(LiveCase):
    def check(self, patch, **kwargs):
        started = []
        popen = subprocess.Popen

        def start_process(*args, **options):
            started.append(popen(*args, **options))
            return started[-1]

        threads = threading.active_count()
        with mock.patch.object(module.subprocess, "Popen", start_process), patch, \
                self.assertRaises(OSError):
            self.session(**kwargs)
        [process] = started
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertIsNotNone(process.returncode)
        self.assertEqual(threading.active_count(), threads)
        self.assertTrue(process.stdout.closed and process.stderr.closed)

    def test_no_event_loop(self):
        self.check(mock.patch.object(module.asyncio, "new_event_loop", side_effect=OSError))

    def test_a_thread_that_does_not_start(self):
        real = threading.Thread.start
        for failing in ("_read_stdout", "_drain_stderr"):
            def start(thread, failing=failing):
                if failing in thread.name:
                    raise OSError("no more threads")
                real(thread)

            with self.subTest(failing):
                before = len(os.listdir("/proc/self/fd"))
                self.check(mock.patch.object(threading.Thread, "start", start),
                           stderr_path=self.root / "err.log")
                gc.collect()
                self.assertLessEqual(len(os.listdir("/proc/self/fd")), before)


class BoundaryTests(LiveCase):
    def test_a_secret_in_a_quota_name_is_redacted_also_where_it_is_cut(self):
        secret = "made-up-secret-value"
        session = self.session(secrets=[secret])
        self.prompt(session, quota({"meterId": "x" * 90 + secret}, pool=f"a {secret} b"))
        [[window]] = self.windows
        self.assertEqual(window.pool, "a [redacted] b")
        self.assertEqual(window.meter, ("x" * 90 + "[redacted]")[:100])

    def test_after_an_error_that_is_a_list_the_session_goes_on(self):
        session = self.session()
        with self.assertNoLogs("acp", level="DEBUG"):
            first = self.prompt(session, {"fail": ["x"]})
            second = self.prompt(session, {"text": "ok"})
        self.assertEqual(first.stop_reason, StopReason.PROTOCOL_ERROR)
        self.assertEqual((second.stop_reason, second.text), (StopReason.FINISHED, "ok"))

    def test_the_live_limit_at_its_exact_edge(self):
        result = self.prompt(
            self.session(), start("a", counts(6, 4)), {"sleep": 0.3}, {"text": "on"}, tokens=10
        )
        self.assertEqual((result.stop_reason, result.text), (StopReason.FINISHED, "on"))
        begin = time.monotonic()
        result = self.prompt(
            self.session(), start("a", counts(6, 5)), {"sleep": 20}, {"text": "on"}, tokens=10
        )
        self.assertLess(time.monotonic() - begin, 10)
        self.assertEqual((result.stop_reason, result.text), (StopReason.TOKEN_LIMIT, ""))


# Prompts, gets an exception out of it, closes; prints the threads and children that are left.
CHILD = """
import json, os, signal, sys, threading
from pathlib import Path
from botbattery.acp_worker import AcpSession, Timings
from botbattery.contract import Limits
from botbattery.worker import Handlers, WorkerSpec

how = sys.argv[1]

class Lost(Exception):
    pass

def record(kind, data):
    if how == "record" and data.get("method") == "session/update":
        raise Lost

def interrupt(signum, frame):
    raise KeyboardInterrupt if how == "interrupt" else Lost

signal.signal(signal.SIGALRM, interrupt)
handlers = Handlers(lambda *a: False, lambda a: {{}}, record, lambda: False)
spec = WorkerSpec("r", Path({root!r}), {root!r}, "m", Limits(minutes=1, turns=1, tokens=1))
session = AcpSession([sys.executable, {agent!r}], {{}}, spec, handlers,
                     timings=Timings(close_wait=0.2))
if how != "record":
    signal.setitimer(signal.ITIMER_REAL, 0.2)
steps = [{{"text": "a"}}] if how == "record" else [{{"sleep": 20}}]
try:
    session.prompt(json.dumps(steps), seconds=10, turns=5)
except (Lost, KeyboardInterrupt):
    print("raised")
session.close()
print(threading.active_count())
try:
    os.waitpid(-1, os.WNOHANG)
    print("a child")
except ChildProcessError:
    print(0)
"""


if __name__ == "__main__":
    unittest.main()
