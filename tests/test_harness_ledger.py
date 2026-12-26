"""Tests for the ledger of token use and `botbattery import`."""

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from botbattery import ledger
from botbattery.cli import main
from botbattery.store import Share, State, Store, StoreError, Verdict
from tools.usage_report import project_log_dir

SECRET = "sk-made-up-SECRET-4711"
SONNET = "claude-sonnet-5-6"
HAIKU = "claude-haiku-5-5"


def at(minute: int) -> str:
    return f"2026-12-26T09:{minute:02}:00Z"


def usage(input_=10, read=0, written=0, output=5, **split):
    result = {
        "input_tokens": input_, "cache_read_input_tokens": read,
        "cache_creation_input_tokens": written, "output_tokens": output,
    }
    if split:
        result["cache_creation"] = split
    return result


def said(key, minute=1, *blocks, model=SONNET, use=None):
    return {
        "type": "assistant", "timestamp": at(minute),
        "message": {"id": key, "model": model, "usage": use or usage(), "content": list(blocks)},
    }


def call(key, name="Read", **arguments):
    return {"type": "tool_use", "id": key, "name": name, "input": arguments}


def result(key, content="12345"):
    block = {"type": "tool_result", "tool_use_id": key, "content": content}
    return {"type": "user", "message": {"content": [block]}}


def sdk(event, key=None, minute=1):
    message = {"type": "stream_event", "event": event, "api_message_id": key}
    return at(minute), {"method": "_claude/sdkMessage", "params": {"message": message}}


def start(key, minute=1, model=SONNET, use=None):
    message = {"id": key, "model": model, "usage": use or usage()}
    return sdk({"type": "message_start", "message": message}, key, minute)


def delta(key, output):
    return sdk({"type": "message_delta", "usage": {"output_tokens": output}}, key)


def end(*models, minute=9):
    """The end of a turn; a model is (name, input, read, written, output)."""
    keys = ("inputTokens", "cachedInputTokens", "cachedWriteTokens", "outputTokens")
    sums = [{"model": m[0], "token_count": dict(zip(keys, m[1:]))} for m in models]
    meta = {"quota": {"model_usage": sums}}
    return at(minute), {"id": 1, "result": {"stopReason": "end_turn", "_meta": meta}}


def update(key, minute=1, kind="tool_call_update", name=None, **fields):
    value = {"sessionUpdate": kind, "toolCallId": key, **fields}
    if name:
        value["_meta"] = {"claudeCode": {"toolName": name}}
    return at(minute), {"method": "session/update", "params": {"update": value}}


class LedgerTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        self.repo = base / "repo"
        self.repo.mkdir()
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(base / "claude")})
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        subprocess.run(["git", "init", "-q"], check=True)
        for name in ("a.py", "b.py", "c.py"):
            (self.repo / name).write_text("x")
        (self.repo / ".gitignore").write_text(".botbattery/\n")
        subprocess.run(["git", "add", "-A"], check=True)
        self.logs = project_log_dir(str(self.repo))
        self.logs.mkdir(parents=True)
        self.data = self.repo / ".botbattery"
        self.database = self.data / "harness.db"

    def write(self, lines, name="s1", tail=""):
        path = self.logs / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(line) + "\n" for line in lines) + tail)
        return path

    def subagent(self, lines, name="agent-1", agent_type=None):
        path = self.write(lines, f"s1/subagents/{name}")
        if agent_type is not None:
            path.with_suffix(".meta.json").write_text(json.dumps({"agentType": agent_type}))

    def command(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["import", *args])
        return code, out.getvalue() + err.getvalue()

    def imported(self, *args):
        code, text = self.command(*(args or ("s1", "--package", "WP-1")))
        self.assertEqual(code, 0, text)
        return text

    def read(self, name, *args):
        with contextlib.closing(Store.open_readonly(self.database)) as store:
            return getattr(store, name)(*args)

    def everything(self):
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            tables = ("sources", "shares", "requests", "outputs")
            return {t: db.execute(f"SELECT * FROM {t} ORDER BY 1, 2, 3").fetchall()
                    for t in tables}


class SessionTests(LedgerTestCase):
    def test_figures_and_summary(self):
        use = usage(10, 20, 30, 40, ephemeral_1h_input_tokens=25)
        self.write([said("m1", 1, use=use), said("m2", 30)])
        text = self.imported("s1", "--package", "B", "A", "--package", "A", "--until", at(10))
        self.assertIn("imported session s1: 1 logs, 2 requests, $0.00; in the period 1 requests", text)
        first = self.read("requests", "s1")[0]
        self.assertEqual(
            (first.number, first.time, first.input, first.cache_read, first.write_5m,
             first.write_1h, first.output),
            (1, "2026-12-26T09:01:00.000000Z", 10, 20, 5, 25, 40),
        )
        self.assertEqual([s.package for s in self.read("shares")], ["A", "B"])

    def test_import_twice_and_after_the_log_grew(self):
        self.write([said("m1")])
        self.imported()
        tables = self.everything()
        self.imported()
        self.assertEqual(self.everything(), tables)
        self.write([said("m1"), said("m2", 2)])
        self.imported()
        self.assertEqual(len(self.read("requests", "s1")), 2)

    def test_periods(self):
        self.write([said("m1", 1), said("m2", 30)])
        self.imported("s1", "--package", "A", "--until", at(10))
        self.imported("s1", "--package", "B", "--until", at(10))
        self.imported("s1", "--package", "C", "--since", at(10))
        self.assertEqual([s.package for s in self.read("shares")], ["B", "C"])
        tables = self.everything()
        self.write([said("m1", 1), said("m2", 30), said("m3", 40)])
        code, text = self.command("s1", "--package", "D", "--since", at(5))
        self.assertEqual(code, 2)
        self.assertIn("the period overlaps the one from 0001-01-01T00:00:00.000000Z to "
                      "2026-12-26T09:10:00.000000Z of s1", text)
        self.assertEqual(self.everything(), tables)

    def test_no_request_in_the_period(self):
        self.write([said("m1")])
        code, text = self.command("s1", "--package", "A", "--since", at(50))
        self.assertEqual(code, 2)
        self.assertIn("is in the period", text)
        self.assertFalse(self.database.exists())

    def test_subagents_roles_and_a_shared_message(self):
        self.write([said("m1")])
        self.subagent([said("m1"), said("m2")], "agent-1", "implementer")
        self.subagent([said("m3")], "agent-2", "reviewer")
        self.subagent([said("m4")], "agent-3", "Explore")
        self.subagent([said("m5")], "agent-4")
        self.imported()
        self.assertEqual(
            [(s.id, s.kind, s.role, s.parent) for s in self.read("sources")],
            [("s1", "session", "lead", None),
             ("s1/agent-1", "subagent", "coder", "s1"),
             ("s1/agent-2", "subagent", "reviewer", "s1"),
             ("s1/agent-3", "subagent", "other", "s1"),
             ("s1/agent-4", "subagent", "other", "s1")],
        )
        self.assertEqual(len(self.read("requests", "s1/agent-1")), 1)
        self.assertEqual({s.source_id for s in self.read("shares")}, {"s1"})

    def test_a_gone_main_log_keeps_its_requests_and_outputs(self):
        main_log = self.write([said("m1", 1, call("t1", file_path="a.py")), result("t1"),
                               said("m2", 2)])
        self.subagent([said("m3", 3)])
        self.subagent([said("m4", 4)], "agent-2")
        self.imported()
        tables = self.everything()
        main_log.unlink()
        (self.logs / "s1/subagents/agent-2.jsonl").unlink()
        text = self.imported()
        self.assertEqual(self.everything(), tables)
        self.assertIn("1 logs, 4 requests", text)

    def replayed_logs(self):
        """A subagent whose log replays the start of the main log."""
        parent = [said("m1", 1, call("t1", file_path="a.py")), result("t1", "x" * 100),
                  said("m2", 2)]
        main_log = self.write(parent)
        self.subagent([*parent, said("m3", 3, call("t2", file_path="b.py")),
                       result("t2"), said("m4", 4)])
        return main_log

    def assert_replay_counted_once(self):
        self.assertEqual(len(self.read("requests", "s1")), 2)
        self.assertEqual(len(self.read("requests", "s1/agent-1")), 2)
        self.assertEqual([o.path for o in self.read("outputs", "s1")], ["a.py"])
        self.assertEqual(
            [(o.number, o.request, o.path) for o in self.read("outputs", "s1/agent-1")],
            [(1, 2, "b.py")])

    def test_replayed_results_are_not_stored_again(self):
        self.replayed_logs()
        self.imported()
        self.assert_replay_counted_once()

    def test_replayed_messages_of_a_gone_main_log(self):
        main_log = self.replayed_logs()
        self.imported()
        tables = self.everything()
        main_log.unlink()
        self.assertIn("4 requests", self.imported())
        self.assertEqual(self.everything(), tables)
        self.assert_replay_counted_once()

    def test_only_subagents(self):
        self.subagent([said("m3")])
        self.imported()
        self.assertEqual(self.read("requests", "s1"), [])
        self.assertEqual(len(self.read("sources")), 2)

    def test_no_logs(self):
        code, text = self.command("s1", "--package", "A")
        self.assertEqual(code, 2)
        self.assertIn(f"no session s1 in {self.logs}", text)

    def test_cut_last_line_and_deep_nesting(self):
        self.write([said("m1")], tail="[" * 100_000 + "\n" + '{"type": "assist')
        self.assertIn("unreadable lines: 2", self.imported())

    def test_unknown_model(self):
        self.write([said("m1", model="some-model")])
        self.assertIn("no price for some-model: 1 requests", self.imported())
        self.assertIsNone(self.read("requests", "s1")[0].cost)


class OutputTests(LedgerTestCase):
    def outputs(self, lines):
        self.write(lines)
        self.imported()
        return self.read("outputs", "s1")

    def test_a_result_between_two_lines_of_one_message(self):
        (output,) = self.outputs([
            said("m1", 1, call("t1", file_path=f"{self.repo}/a.py")),
            result("t1", [{"type": "text", "text": "abc"}, {"type": "image"}]),
            said("m1", 1), said("m2", 2),
        ])
        self.assertEqual(
            (output.number, output.request, output.tool, output.characters, output.path,
             output.files),
            (1, 2, "Read", 3, "a.py", 1),
        )

    def test_a_result_nobody_read(self):
        synthetic = said("m2", model="<synthetic>")
        self.assertEqual(
            self.outputs([said("m1", 1, call("t1")), result("t1"), synthetic]), [])

    def test_numbers_after_a_request_that_was_left_out(self):
        (output,) = self.outputs([
            said("m0", use=usage(-1)), said("m1", 1, call("t1")), result("t1"),
            said("bad", use=usage(-1)), said("m2", 2),
        ])
        self.assertEqual(output.request, 2)

    def test_three_paths_in_a_command(self):
        command = "cat ./a.py /work/b.py 'c.py' a.py untracked.py"
        outputs = self.outputs([
            said("m1", 1, call("t1", "Bash", command=command)), result("t1", "x" * 11),
            said("m2"),
        ])
        self.assertEqual(
            [(o.part, o.characters, o.path, o.files) for o in outputs],
            [(1, 5, "a.py", 3), (2, 3, "b.py", 3), (3, 3, "c.py", 3)],
        )

    def test_an_untracked_path_and_an_unknown_call(self):
        outputs = self.outputs([
            said("m1", 1, call("t1", file_path="untracked.py")), result("t1"), result("t9"),
            said("m2"),
        ])
        self.assertEqual([(o.tool, o.path, o.files) for o in outputs],
                         [("Read", None, 0), ("other", None, 0)])

    def test_more_than_50_files(self):
        names = [f"f{n}" for n in range(51)]
        for name in names:
            (self.repo / name).write_text("x")
        subprocess.run(["git", "add", "-A"], check=True)
        (output,) = self.outputs([
            said("m1", 1, call("t1", "Bash", command=" ".join(names))), result("t1"), said("m2"),
        ])
        self.assertEqual((output.path, output.files), (None, 0))


class ArgumentTests(LedgerTestCase):
    """Each call would succeed, or fail otherwise, without the check of its argument."""

    def setUp(self):
        super().setUp()
        self.write([said("m1")])

    def assert_refused(self, message, *args):
        code, text = self.command(*args)
        self.assertEqual(code, 2, text)
        self.assertIn(message, text)
        self.assertFalse(self.database.exists())

    def test_neither_session_nor_runs(self):
        self.assert_refused("either a session or --runs")

    def test_session_and_runs(self):
        self.assert_refused("either a session or --runs", "s1", "--runs")

    def test_session_without_package(self):
        self.assert_refused("a session needs --package", "s1")

    def test_session_id_with_a_path(self):
        self.assert_refused("not a session ID", "../x", "--package", "A")

    def test_session_id_too_long(self):
        self.assert_refused("not a session ID", "s" * 101, "--package", "A")

    def test_bad_package_name(self):
        self.assert_refused("not a package name", "s1", "--package", "A", "b d")

    def test_package_name_too_long(self):
        self.assert_refused("not a package name", "s1", "--package", "p" * 101)

    def test_runs_with_package(self):
        self.assert_refused("--runs takes no", "--runs", "--package", "A")

    def test_runs_with_since(self):
        self.assert_refused("--runs takes no", "--runs", "--since", at(1))

    def test_runs_with_until(self):
        self.assert_refused("--runs takes no", "--runs", "--until", at(1))

    def test_unreadable_since(self):
        self.assert_refused("--since is not an ISO-8601 time", "s1", "--package", "A", "--since", "soon")

    def test_unreadable_until(self):
        self.assert_refused("--until is not an ISO-8601 time", "s1", "--package", "A", "--until", "soon")

    def test_since_before_year_one(self):
        self.assert_refused("--since is not an ISO-8601 time", "s1", "--package", "A", "--since", "0001-01-01T00:00:00+05:00")

    def test_empty_period(self):
        self.assert_refused("--since must be before --until", "s1", "--package", "A", "--since", at(2), "--until", at(2))

    def test_longest_names(self):
        session, package = "s" * 100, "p" * 100
        self.write([said("m1")], session)
        self.imported(session, "--package", package)
        self.assertEqual([x.package for x in self.read("shares")], [package])


class HostileTests(LedgerTestCase):
    def assert_too_large(self, path):
        code, text = self.command("s1", "--package", "A")
        self.assertEqual(code, 2)
        self.assertIn(f"{path}: too large to import", text)

    def test_too_many_bytes(self):
        path = self.write([said("m1")])
        with mock.patch.object(ledger, "MAX_BYTES", 10):
            self.assert_too_large(path)

    def test_too_many_lines(self):
        path = self.write([said("m1"), said("m2")])
        with mock.patch.object(ledger, "MAX_LINES", 1):
            self.assert_too_large(path)

    def test_a_link(self):
        target = self.write([said("m1")], "other")
        path = self.logs / "s1.jsonl"
        path.symlink_to(target)
        self.assert_too_large(path)

    def test_a_folder(self):
        path = self.logs / "s1.jsonl"
        path.mkdir()
        self.assert_too_large(path)

    def test_odd_types(self):
        odd = [
            [], 5, {"type": "assistant", "message": 3}, {"type": "user", "message": []},
            {"type": "user", "message": {"content": [1, {"type": "tool_result",
                                                         "tool_use_id": [], "content": 4}]}},
            said(["x"], model=[1], use={"input_tokens": "9", "cache_creation": 3}),
            {"type": "assistant", "message": {"id": "m", "usage": [], "content": {}},
             "timestamp": 7},
            said("m2", 2, {"type": "tool_use", "id": "t", "name": {}, "input": []}),
            result("t"), said("m3", 3),
        ]
        self.write(odd)
        text = self.imported()
        self.assertIn("requests left out: 1", text)
        self.assertEqual(self.read("requests", "s1")[0].input, 0)
        self.assertEqual([o.tool for o in self.read("outputs", "s1")], ["other", "other"])

    def test_counts_out_of_range_and_no_time(self):
        bad = said("m4")
        del bad["timestamp"]
        self.write([
            said("m1", use=usage(-1)), said("m2", use=usage(output=10**12 + 1)),
            said("m3", use=usage(written=0, ephemeral_5m_input_tokens=-2)), bad,
            said("m5", use=usage(10**12)),
        ])
        self.assertIn("requests left out: 4", self.imported())
        self.assertEqual(len(self.read("requests", "s1")), 1)

    def test_longest_model_and_tool_names(self):
        self.write([
            said("m1", 1, call("t1", "t" * 100), call("t2", "t" * 101), model="m" * 100),
            result("t1"), result("t2"), said("m2", 2, model="m" * 101),
        ])
        self.imported()
        self.assertEqual([r.model for r in self.read("requests", "s1")], ["m" * 100, "unknown"])
        self.assertEqual([o.tool for o in self.read("outputs", "s1")], ["t" * 100, "other"])

    def test_input_text_is_cut(self):
        filler = " " * (100_000 - len("a.py"))
        self.write([
            said("m1", 1, call("t1", "Bash", command=filler + "a.py b.py")), result("t1"),
            said("m2"),
        ])
        self.imported()
        self.assertEqual([o.path for o in self.read("outputs", "s1")], ["a.py"])

    def test_no_secret_is_stored_or_printed(self):
        self.write([
            said("m1", 1, call("t1", "Bash", command=f"echo {SECRET}"),
                 call("t2", f"my tool {SECRET}", file_path=f"/tmp/{SECRET}"),
                 model=f"model {SECRET}"),
            result("t1", SECRET), result("t2", SECRET), said("m2"),
        ], tail=f"not json {SECRET}\n")
        self.subagent([said("m3")], agent_type=SECRET)
        text = self.imported()
        self.assertFalse(SECRET in text)
        self.assertFalse(SECRET in repr(self.everything()))


class RunTests(LedgerTestCase):
    def run_of(self, task, events, end_as=Verdict.REJECTED, tail=""):
        self.data.mkdir(exist_ok=True)
        with contextlib.closing(Store.open(self.database)) as store:
            store.add_task(task, title="t", base_commit="abc", contract="c", prompt="p",
                           branch=f"b/{task}", limits={})
            store.transition(task, State.READY, State.PREPARING, "r")
            store.transition(task, State.PREPARING, State.WORKING, "r")
            run = store.runs(task)[0].id
            if end_as:
                store.end_run(run, end_as, "r")
        if events is not None:
            path = self.data / "runs" / run / "transcript.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("".join(
                json.dumps({"seq": n, "time": time, "kind": "acp.received", "data": data}) + "\n"
                for n, (time, data) in enumerate(events, 1)) + tail)
        return run

    def figures(self, run):
        return [(r.model, r.input, r.cache_read, r.write_5m, r.write_1h, r.output)
                for r in self.read("requests", run)]

    def test_no_database(self):
        self.assertEqual(self.imported("--runs"), "imported 0 runs: 0 requests, $0.00\n")
        self.assertFalse(self.database.exists())

    def test_requests_delta_extra_request_and_two_turns(self):
        use = usage(10, 20, 30, 1, ephemeral_1h_input_tokens=30)
        run = self.run_of("T1", [
            start("m1", use=use), delta("m1", 50),
            end((SONNET, 10, 20, 30, 50), (HAIKU, 7, 0, 3, 2)),
            start("m2"), delta("m2", 8), end((SONNET, 12, 0, 0, 4)),
        ])
        self.imported("--runs")
        self.assertEqual(self.figures(run), [
            (SONNET, 10, 20, 0, 30, 50), (HAIKU, 7, 0, 3, 0, 2),
            (SONNET, 10, 0, 0, 0, 8), (SONNET, 2, 0, 0, 0, 0),
        ])
        self.assertEqual(self.read("shares"), [Share(run, ledger.OPEN_START, ledger.OPEN_END, "T1")])
        self.assertEqual([(s.kind, s.role) for s in self.read("sources")], [("run", "coder")])

    def test_a_model_that_model_usage_does_not_have(self):
        run = self.run_of("T1", [start("m1"), end((HAIKU, 99, 0, 0, 9))])
        self.imported("--runs")
        self.assertEqual(len(self.figures(run)), 1)

    def test_no_stream_events(self):
        run = self.run_of("T1", [end((SONNET, 1, 2, 3, 4))])
        self.imported("--runs")
        self.assertEqual(self.figures(run), [(SONNET, 1, 2, 3, 0, 4)])

    def test_tool_calls(self):
        run = self.run_of("T1", [
            start("m1"),
            update("t1", kind="tool_call", name="Bash"),
            update("t1", rawInput={"command": "cat /work/a.py"}),
            update("t1", rawOutput=[{"type": "text", "text": "abcd"}]),
            update("t1", rawOutput="a later one is ignored"),
            start("m2"),
        ])
        self.imported("--runs")
        self.assertEqual(
            [(o.request, o.tool, o.characters, o.path) for o in self.read("outputs", run)],
            [(2, "Bash", 4, "a.py")])

    def test_killed_run_and_cut_line(self):
        run = self.run_of("T1", [start("m1")], Verdict.INTERRUPTED, tail='{"seq": 9')
        text = self.imported("--runs")
        self.assertIn("unreadable lines: 1", text)
        self.assertEqual(self.figures(run)[0][-1], 5)

    def test_failed_open_and_missing(self):
        failed = self.run_of("T1", [start("m1")], Verdict.REJECTED)
        running = self.run_of("T2", [start("m2")], None)
        missing = self.run_of("T3", None)
        text = self.imported("--runs")
        self.assertIn(f"{missing}: no transcript", text)
        self.assertIn("imported 1 runs: 1 requests", text)
        self.assertEqual([s.id for s in self.read("sources")], [failed])
        self.assertNotIn(running, text)

    def test_too_large(self):
        run = self.run_of("T1", [start("m1")])
        with mock.patch.object(ledger, "MAX_BYTES", 10):
            text = self.imported("--runs")
        self.assertIn(f"{run}/transcript.jsonl: too large to import", text)
        self.assertIn("imported 0 runs", text)

    def test_tokens_that_differ(self):
        run = self.run_of("T1", [start("m1")])
        self.assertIn(f"{run}: 15 tokens in the ledger, 0 in the usage table",
                      self.imported("--runs"))

    def test_odd_events(self):
        run = self.run_of("T1", [
            (at(1), []), (at(1), {"method": "_claude/sdkMessage", "params": 3}),
            sdk("x"), sdk({"type": "message_start", "message": {"id": []}}),
            delta([], 3), update([], rawOutput="x"), update("t", rawInput=4, rawOutput={}),
            (at(1), {"id": 1, "result": []}),
            (at(1), {"id": 1, "result": {"stopReason": 1, "_meta": []}}),
            end(([], 1), (SONNET, "9", None, 0, 0)), end((SONNET, -1, 0, 0, 0)),
            start("m1"), delta("m1", -1), start(SECRET, model=f"a {SECRET}"),
        ])
        text = self.imported("--runs")
        self.assertIn("requests left out: 2", text)
        self.assertEqual([f[0] for f in self.figures(run)], ["unknown"])
        self.assertFalse(SECRET in text or SECRET in repr(self.everything()))

    def test_a_kill_between_two_runs(self):
        self.run_of("T1", [start("m1")])
        self.run_of("T2", [start("m2")])
        real = Store.import_session
        calls = []

        def killed(store, *args):
            calls.append(None)
            if len(calls) == 2:
                raise RuntimeError("killed")
            real(store, *args)

        with mock.patch.object(Store, "import_session", killed):
            self.assertEqual(self.command("--runs")[0], 2)
        self.assertEqual(len(self.read("sources")), 1)
        self.imported("--runs")
        self.assertEqual(len(self.read("sources")), 2)


class StoreLedgerTests(LedgerTestCase):
    def test_touching_periods_and_unknown_sources(self):
        with contextlib.closing(Store.open(self.repo / "x.db")) as store:
            store.import_source(ledger.Source("s", "session", "lead", None), [], [])
            store.set_shares("s", at(1), at(2), ["A"])
            store.set_shares("s", at(2), at(3), ["B"])
            with self.assertRaises(StoreError):
                store.set_shares("s", at(1), at(3), ["C"])
            self.assertEqual([s.package for s in store.shares()], ["A", "B"])
            self.assertEqual((store.requests("no"), store.outputs("no")), ([], []))


if __name__ == "__main__":
    unittest.main()
