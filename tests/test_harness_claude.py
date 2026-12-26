"""Tests for botbattery.adapters.claude, and for the seam it plugs into."""

import json
import os
import re
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

from botbattery import cli, containers
from botbattery import engine as engine_module
from botbattery.acp_worker import AcpSession
from botbattery.adapters import claude
from botbattery.adapters.claude import SUBMIT_TOOL, ClaudeContainerWorker, decide
from botbattery.containers import ConfigFolder, ContainerWorker, worker_command
from botbattery.project import ProjectError
from botbattery.recorder import read_transcript
from botbattery.store import State
from botbattery.worker import Dialect, Handlers, LiveCounts, StopReason, Usage, WorkerError
from tests import test_harness_acp_worker as acp_tests
from tests import test_harness_cli as cli_tests
from tests import test_harness_containers as containers_tests
from tests import test_harness_engine as engine_tests
from tests import test_harness_phase as phase_tests

ROOT = "/work/repo"
SOURCES = Path(__file__).resolve().parent.parent / "src" / "botbattery"


def setUpModule():
    engine_tests.setUpModule()


def ask(tool, tool_input, *, in_container=True, root=ROOT):
    return decide(tool, tool_input, workspace_root=root, in_container=in_container)


def write(path):
    return ask("Write", {"file_path": path, "content": "x"})


class DecideTests(unittest.TestCase):
    def test_files_below_the_root_are_allowed(self):
        self.assertTrue(write("new.txt"))
        self.assertTrue(write("sub/deeper/new.txt"))
        self.assertTrue(write(f"{ROOT}/a b"))
        self.assertTrue(ask("Read", {"file_path": "a", "limit": 3}))
        self.assertTrue(ask("Edit", {"file_path": "a", "old_string": "a", "new_string": "b"}))

    def test_paths_outside_the_root_are_denied(self):
        for path in (
            "/work/repo-other/a", "/work", ROOT, "/etc/passwd", "//etc/passwd", ".", "..",
            "../outside/a", "sub/../../outside/a", "sub/../a", "~/a", "~root/a",
        ):
            with self.subTest(path=path):
                self.assertFalse(write(path))

    def test_odd_text_is_denied(self):
        for path in (
            "", " /etc/passwd", "\n/etc/passwd", "a ", "\ta", "\u00a0a", "a\nb", "a\rb",
            "a\x1bb", "a\x7fb", "a\0b",
        ):
            with self.subTest(path=path):
                self.assertFalse(write(path))

    def test_configuration_paths_are_denied_at_any_level_and_case(self):
        for path in (
            ".claude", ".claude/settings.json", "sub/.claude/skills/x/SKILL.md",
            ".CLAUDE/settings.json", ".mcp.json", "sub/.Mcp.Json", ".git", ".git/config",
            "sub/.GIT/hooks/pre-commit",
        ):
            with self.subTest(path=path):
                for tool_path in (path, f"{ROOT}/{path}"):
                    self.assertFalse(write(tool_path))
                    self.assertFalse(ask("Read", {"file_path": tool_path}))
                    self.assertFalse(ask("Grep", {"pattern": "x", "path": tool_path}))
        self.assertTrue(write(".gitignore"))

    def test_searching_below_the_root_is_allowed(self):
        self.assertTrue(ask("Glob", {"pattern": "**/*.{py,toml}"}))
        self.assertTrue(ask("Glob", {"pattern": "*.py", "path": ROOT}))
        self.assertTrue(ask("Grep", {"pattern": r"^/etc\.\./.*"}))
        self.assertTrue(ask("Grep", {"pattern": "x", "path": "src", "glob": "*.py"}))

    def test_searching_elsewhere_is_denied(self):
        for tool, tool_input in (
            ("Glob", {"pattern": "/etc/*"}),
            ("Glob", {"pattern": "../*"}),
            ("Glob", {"pattern": "{..,a}/*"}),
            ("Glob", {"pattern": "{/etc,a}/*"}),
            ("Glob", {"pattern": "a/{b,/etc}"}),
            ("Glob", {"pattern": ".git/**"}),
            ("Glob", {"pattern": "*", "path": "/etc"}),
            ("Glob", {"pattern": "*", "path": None}),
            ("Grep", {"pattern": "x", "path": "/"}),
            ("Grep", {"pattern": "x", "glob": "../*"}),
            ("Glob", {"path": "a"}),
            ("Grep", {"pattern": 1}),
        ):
            with self.subTest(tool=tool, tool_input=tool_input):
                self.assertFalse(ask(tool, tool_input))

    def test_patterns_that_could_escape_or_name_configuration_are_denied(self):
        for pattern in (
            "{,}/etc/*", "{a,}/etc/passwd", "{.,}./{.,}./etc/*", r"\.\./x", r"a\b",
            "{.git,x}/config", "{x,.claude}/*", ".{git,x}/*", ".[g]it/config", ".gi?/config",
            "sub/.cl*/x", "*.{git,x}/config", "{a,{b,c}}", "a{b", "a}b",
        ):
            with self.subTest(pattern=pattern):
                self.assertFalse(ask("Glob", {"pattern": pattern}))
                self.assertFalse(ask("Grep", {"pattern": "x", "glob": pattern}))

    def test_grep_glob_holds_one_pattern(self):
        for glob in ("x,.git/config", "x .git/config", "a .claude/**", "a,.mcp.json", "a /etc/*"):
            with self.subTest(glob=glob):
                self.assertFalse(ask("Grep", {"pattern": "x", "glob": glob}))

    def test_ordinary_patterns_are_allowed(self):
        for pattern in (
            "**/*.py", "src/*.{ts,tsx}", "*.{js,json}", "{src,tests}/**", ".gitignore",
            "test_[ab]?.py",
        ):
            with self.subTest(pattern=pattern):
                self.assertTrue(ask("Glob", {"pattern": pattern}))
                self.assertTrue(ask("Grep", {"pattern": "x", "glob": pattern}))

    def test_bash_only_in_a_container(self):
        self.assertTrue(ask("Bash", {"command": "ls"}))
        self.assertFalse(ask("Bash", {"command": "ls"}, in_container=False))
        self.assertFalse(ask("Bash", {"command": 1}))

    def test_the_submit_tool_is_allowed(self):
        self.assertTrue(ask(SUBMIT_TOOL, {"outcome": "done"}, in_container=False))

    def test_other_tools_are_denied(self):
        tool_input = {"file_path": "a", "content": "x", "command": "ls", "pattern": "a"}
        for tool in (
            "Monitor", "WebFetch", "WebSearch", "NotebookEdit", "EnterPlanMode", "Task",
            "mcp__x__y", f"{SUBMIT_TOOL}x", "write", "", "?",
        ):
            with self.subTest(tool=tool):
                self.assertFalse(ask(tool, tool_input))

    def test_unknown_shapes_are_denied(self):
        for tool_input in (
            None, "a", ["a"], {}, {"file_path": "a"}, {"file_path": 1, "content": "x"},
            {"path": "a", "content": "x"},
        ):
            with self.subTest(tool_input=tool_input):
                self.assertFalse(ask("Write", tool_input))
                if not isinstance(tool_input, dict):
                    self.assertFalse(ask(SUBMIT_TOOL, tool_input))
                    self.assertFalse(ask("Bash", tool_input))

    def test_an_exception_means_no(self):
        self.assertFalse(ask("Write", {"file_path": "a", "content": "x"}, root=None))
        self.assertFalse(ask(["Write"], {}))


class OptionTests(unittest.TestCase):
    def test_worker_options_are_those_of_step_7(self):
        self.assertEqual(claude.worker_options(), {
            "settingSources": [],
            "settings": {"permissions": {
                "ask": [
                    "Bash", "Write", "Edit", "NotebookEdit", "Monitor", "WebFetch",
                    "WebSearch", "mcp__botbattery__submit",
                ],
                "deny": ["EnterPlanMode", "EnterWorktree", "ExitWorktree"],
                "disableAutoMode": "disable",
                "disableBypassPermissionsMode": "disable",
            }},
            "tools": ["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
        })

    def test_the_settings_file_holds_the_disable_keys(self):
        self.assertEqual(claude.worker_settings_file(), {"permissions": {
            "disableAutoMode": "disable", "disableBypassPermissionsMode": "disable",
        }})


class ClaudeWorkerTests(containers_tests.FakeCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, {"BOTBATTERY_WORKER_TOKEN": " made-up-value\n"})
        patch.start()
        self.addCleanup(patch.stop)

    def arguments(self):
        return containers_tests.spec(self.clone), containers_tests.handlers()

    def worker(self, risk=claude.TOKEN_RISK):
        return ClaudeContainerWorker("img", accept_token_risk=risk, **self.options())

    def test_refused_before_the_token_is_read(self):
        for risk in (None, "yes", claude.TOKEN_RISK + " "):
            with self.subTest(risk), mock.patch.object(claude.os, "environ") as environ:
                with self.assertRaisesRegex(WorkerError, "accepted risk"):
                    self.worker(risk).start(*self.arguments())
                environ.get.assert_not_called()
        self.assertFalse((self.root / "log").exists())

    def test_the_token_is_in_the_environment_of_docker_run_only(self):
        records = []
        given = containers_tests.handlers()
        given = Handlers(given.permission, given.submit,
                         lambda kind, data: records.append((kind, data)), given.cancelled)
        session = self.worker().start(containers_tests.spec(self.clone), given)
        self.addCleanup(session.close)
        result = session.prompt('[{"env": true}]', seconds=10, turns=5)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", json.loads(result.text)[0])
        self.assertNotIn("BOTBATTERY_WORKER_TOKEN", json.loads(result.text)[0])
        self.mode("found")
        session.close()
        self.assertNotIn("made-up-value", json.dumps(records))
        for entry in self.log():
            command = entry["args"][0]
            self.assertEqual("CLAUDE_CODE_OAUTH_TOKEN" in entry["env"], command == "run")
            self.assertNotIn("BOTBATTERY_WORKER_TOKEN", entry["env"])
            self.assertNotIn("made-up-value", " ".join(entry["args"]))
        [run] = [entry["args"] for entry in self.log() if entry["args"][0] == "run"]
        self.assertEqual(run[run.index("CLAUDE_CODE_OAUTH_TOKEN") - 1], "--env")
        self.assertEqual(run[-1], "claude-agent-acp")
        folder = "CLAUDE_CONFIG_DIR=/work/.git/botbattery-claude"
        self.assertEqual(run[run.index(folder) - 1: run.index(folder) + 3],
                         ["--env", folder, "--env", "CLAUDE_CODE_OAUTH_TOKEN"])
        settings = self.clone / ".git" / "botbattery-claude" / "settings.json"
        self.assertEqual(json.loads(settings.read_text()), claude.worker_settings_file())

    def test_an_echoed_token_is_redacted(self):
        session = self.worker().start(*self.arguments())
        self.addCleanup(session.close)
        result = session.prompt('[{"text": "is made-up-value"}]', seconds=10, turns=5)
        self.assertEqual(result.text, "is [redacted]")
        self.assertEqual(self.worker().secrets(), ["made-up-value"])

    def test_unusable_tokens(self):
        for value in (None, "", "  \n", "made-up value", "made-up\tvalue", "made-up-valu\u00e9",
                      "made-up\x01value", "made-up\x7fvalue"):
            with self.subTest(repr(value)), mock.patch.dict(os.environ):
                os.environ.pop("BOTBATTERY_WORKER_TOKEN")
                if value is not None:
                    os.environ["BOTBATTERY_WORKER_TOKEN"] = value
                with self.assertRaisesRegex(WorkerError, "BOTBATTERY_WORKER_TOKEN") as caught:
                    self.worker().start(*self.arguments())
                self.assertNotIn("made-up", str(caught.exception))
        self.assertFalse((self.root / "log").exists())




def stream(kind, parent=None, **event):
    message = {"type": "stream_event", "parent_tool_use_id": parent,
               "event": {"type": kind, **event}}
    return {"sessionId": "s", "message": message}


class ClaudeDialectTests(unittest.TestCase):
    def test_the_tool_name_of_the_main_agent_and_of_a_subagent(self):
        def meta(name):
            return {"_meta": {"claudeCode": {"toolName": name}}}

        for call, expected in (
            ({"name": "Read"}, "Read"),
            (meta("Read"), "Read"),
            ({"name": "Read"} | meta("Read"), "Read"),
            ({"name": "Bash"} | meta("Read"), None),
            ({"name": 7}, None),
            ({"name": "Read"} | meta(7), None),
            (meta(["Read"]), None),
            ({}, None),
            ({"_meta": 3}, None),
            ([], None),
        ):
            with self.subTest(call=call):
                self.assertEqual(claude.DIALECT.tool_name(call), expected)

    def test_the_live_counts_of_a_start_a_delta_and_a_subagent(self):
        usage = {"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 3}
        start = stream("message_start", message={"id": "m", "usage": usage})
        self.assertEqual(claude.DIALECT.live_counts(start),
                         LiveCounts(None, True, "m", (1, 2, 3, None)))
        change = stream("message_delta", usage={"output_tokens": 9})
        self.assertEqual(claude.DIALECT.live_counts(change),
                         LiveCounts(None, False, None, (None, 9, None, None)))
        sub = stream("message_delta", parent="tool-1", usage={})
        self.assertEqual(claude.DIALECT.live_counts(sub).agent, "tool-1")

    def test_the_live_counts_of_another_type_and_of_hostile_input(self):
        other = stream("content_block_delta")
        for params in (
            other, [1], None, {}, {"message": 7}, {"message": {"type": "stream_event"}},
            {"message": {"type": 1, "event": {"type": "message_start"}}},
            {"message": {"type": "stream_event", "event": 5}},
            {"message": {"type": "stream_event", "event": {"type": [1]}}},
        ):
            with self.subTest(params=params):
                self.assertIsNone(claude.DIALECT.live_counts(params))
        odd = stream("message_start", parent=4, message={"id": 5, "usage": [1]})
        self.assertEqual(claude.DIALECT.live_counts(odd),
                         LiveCounts(None, True, None, (None, None, None, None)))


class PlainDialectTests(acp_tests.LiveCase):
    def session(self, **kwargs):
        kwargs.setdefault("dialect", Dialect())
        return super().session(**kwargs)

    def test_a_new_session_has_only_the_folder_and_the_server(self):
        [history] = self.notes({"history": True})
        self.assertEqual(sorted(history[1]["params"]), ["cwd", "mcpServers"])

    def test_a_tool_named_only_in_meta_is_refused(self):
        ask = {"meta_name": "Read", "input": {}}
        [outcome] = self.notes({"permission": ask})
        self.assertEqual((outcome["optionId"], self.asked), ("id-reject_once", []))

    def test_a_streamed_message_is_recorded_and_not_counted(self):
        result = self.prompt(self.session(), acp_tests.start("a", acp_tests.counts(5)))
        self.assertEqual((result.usage, result.turns, self.live), (Usage(), 0, []))
        self.assertIn("_claude/sdkMessage",
                      [data.get("method") for kind, data in self.records
                       if kind == "acp.received"])


def made_up_counts(params):
    return LiveCounts(*params["live"]) if "live" in params else None


class SessionLimitTests(acp_tests.LiveCase):
    def session(self, **kwargs):
        kwargs.setdefault("dialect", Dialect(live_method="x/live", live_counts=made_up_counts))
        return super().session(**kwargs)

    def step(self, agent, starts, message_id, *counts):
        live = [agent, starts, message_id, [*counts, *[None] * (4 - len(counts))]]
        return {"notify": "x/live", "params": {"sessionId": "fake-session", "live": live}}

    def test_a_long_id_is_cut(self):
        long, agent = "m" * 10_000, "a" * 10_000
        result = self.prompt(
            self.session(), self.step(agent + "1", True, long + "1", 1),
            self.step(None, True, long + "2", 3), self.step(agent + "2", False, None, 7),
        )
        self.assertEqual((result.usage, result.turns), (Usage(7), 1))

    def test_numbers_that_are_no_counts_are_not_taken(self):
        result = self.prompt(
            self.session(), self.step(None, True, "a", 5, 5),
            self.step(None, False, None, -1, True), self.step(7, True, 8, 100),
        )
        self.assertEqual(result.usage, Usage(5, 5))

    def test_more_messages_than_the_limit(self):
        steps = [self.step(f"p{n}", True, f"m{n}", None, 1) for n in range(50)]
        result = self.prompt(self.session(), *steps, {"sleep": 20}, turns=5)
        self.assertEqual(result.stop_reason, StopReason.TURN_LIMIT)
        self.assertEqual((result.turns, result.usage), (6, Usage(output=6)))


class SecretTests(containers_tests.FakeCase):
    VARIABLES = {"ONE": "1", "TWO": "2"}

    def arguments(self):
        return containers_tests.spec(self.clone), containers_tests.handlers()

    def test_two_variables_and_two_secret_names_in_the_given_order(self):
        command = worker_command(
            "run-1", self.clone, "img", ["agent"], seconds=5, mountinfo=self.mountinfo,
            variables=self.VARIABLES, secret_names=["KEY_B", "KEY_A"],
        )
        at = command.index("--workdir") + 2
        self.assertEqual(command[at:command.index("img")], [
            "--env", "ONE=1", "--env", "TWO=2", "--env", "KEY_B", "--env", "KEY_A",
        ])

    def test_the_value_of_a_secret_is_in_no_argument(self):
        worker = ContainerWorker("img", ["agent"], **self.options())
        secrets = {"KEY_A": "made-up-a", "KEY_B": "made-up-b"}
        worker._start(*self.arguments(), secrets).close()
        args = " ".join(arg for entry in self.log() for arg in entry["args"])
        self.assertFalse(any(value in args for value in secrets.values()))
        for entry in self.log():
            self.assertEqual({"KEY_A", "KEY_B"} <= set(entry["env"]), entry["args"][0] == "run")

    def test_a_plain_worker_has_no_variable_and_writes_no_file(self):
        worker = ContainerWorker("img", ["agent"], **self.options())
        worker.start(*self.arguments()).close()
        [run] = [e["args"] for e in self.log() if e["args"][0] == "run"]
        self.assertNotIn("--env", run)
        self.assertEqual(list((self.clone / ".git").iterdir()), [])


class ConfigFolderTests(containers_tests.FakeCase):
    def arguments(self):
        return containers_tests.spec(self.clone), containers_tests.handlers()

    def start(self):
        config = ConfigFolder("own", "OWN_DIR", {"a.json": "A", "b.toml": "B"})
        worker = ContainerWorker("img", ["agent"], config=config, **self.options())
        worker.start(*self.arguments()).close()

    def test_two_files_and_a_link_in_place_of_one(self):
        folder, outside = self.clone / ".git" / "own", self.root / "outside"
        outside.write_text("keep")
        folder.mkdir()
        (folder / "b.toml").symlink_to(outside)
        self.start()
        self.assertEqual([(folder / name).read_text() for name in ("a.json", "b.toml")],
                         ["A", "B"])
        self.assertFalse((folder / "b.toml").is_symlink())
        self.assertEqual(outside.read_text(), "keep")

    def test_a_link_in_place_of_the_folder(self):
        target = self.root / "folder"
        target.mkdir()
        (self.clone / ".git" / "own").symlink_to(target)
        with self.assertRaisesRegex(WorkerError, "settings file"):
            self.start()
        self.assertEqual(list(target.iterdir()), [])

    def test_bad_names(self):
        for bad in ("", ".", "..", "a/b", "/a"):
            for name, files in ((bad, {}), ("own", {bad: "x"})):
                with self.subTest(name=name, files=files), self.assertRaises(WorkerError):
                    ConfigFolder(name, "OWN_DIR", files)


def asking(allowed):
    """A reviewer or coder turn that asks for one permission and keeps the answer."""
    def ask_once(session):
        allowed.append(session.handlers.permission("made-tool", {}))

    return ask_once


class TwoKindsSeamTests(engine_tests.TwoKindsCase):
    PARTS = {"alpha": (".git", "a-logs"), "beta": (".git", "b-logs")}

    def setUp(self):
        self.judged, self.parts, self.deciding = [], dict(self.PARTS), True
        super().setUp()

    def built(self):
        def judge(kind):
            def decide(name, tool_input, **context):
                self.judged.append((kind, name, context))
                return kind == "alpha"

            return {"decide": decide} if self.deciding else {}

        return {kind: engine_module.Built(built.worker, built.read_quota, **judge(kind))
                for kind, built in super().built().items()}

    def restart(self):
        engine = super().restart()
        engine.log_parts = dict(self.parts)
        return engine

    def turns(self):
        """Both ask for a permission and write a log in the folder of each kind."""
        allowed = []

        def work(session):
            asking(allowed)(session)
            for _, folder in self.PARTS.values():
                session.write(f".git/{folder}/{folder}.jsonl", "x\n")

        def coder(number, session):
            work(session)
            engine_tests.good_turn(number, session)

        def reviewer(number, session):
            work(session)
            engine_tests.approve(number, session)

        self.worker.turn, self.beta.review = coder, reviewer
        return allowed

    def logs(self, run):
        return sorted(p.name for p in (self.data / "runs" / run.id / "logs").rglob("*.jsonl"))

    def records(self, run, kind):
        entries = read_transcript(self.data / "runs" / run.id / "transcript.jsonl")
        return [entry["data"] for entry in entries if entry["kind"] == kind]

    def test_each_role_is_judged_by_its_own_kind_and_logs_come_from_its_folder(self):
        allowed = self.turns()
        self.assertEqual(self.engine.run_task("t"), State.ACCEPTED)
        self.assertEqual(allowed, [True, False])
        context = {"workspace_root": "/work", "in_container": True}
        self.assertEqual(self.judged, [("alpha", "made-tool", context),
                                       ("beta", "made-tool", context)])
        coder, reviewer = self.store.runs("t")
        self.assertEqual((self.logs(coder), self.logs(reviewer)),
                         (["a-logs.jsonl"], ["b-logs.jsonl"]))

    def test_without_decide_all_is_refused(self):
        self.deciding = False
        self.restart()
        allowed = self.turns()
        self.engine.run_task("t")
        self.assertEqual(allowed, [False, False])

    def killed_in_working(self):
        def die(number, session):
            session.write(".git/a-logs/kept.jsonl", "x\n")
            raise engine_tests.Crash

        self.worker.turn = die
        with self.assertRaises(engine_tests.Crash):
            self.engine.run_task("t")
        return self.store.runs("t")[0]

    def test_recovery_copies_the_logs_of_a_kind_that_was_not_built(self):
        run = self.killed_in_working()
        self.kinds = ("beta",)
        self.restart().recover()
        self.assertEqual(self.logs(run), ["kept.jsonl"])

    def recover_without_logs(self, run, why):
        self.restart().recover()
        self.assertEqual(self.store.task("t").state, State.READY)
        self.assertEqual(self.engine.unrecovered, {})
        [record] = self.records(run, "logs")
        self.assertIn(why, record["skipped"])
        self.assertEqual(self.logs(run), [])

    def test_recovery_with_an_unreadable_project_file_skips_the_logs(self):
        run = self.killed_in_working()
        with mock.patch.object(engine_module, "load_project",
                               side_effect=ProjectError("cannot be read")):
            self.recover_without_logs(run, "cannot be read")

    def test_recovery_of_a_kind_without_log_parts_skips_the_logs(self):
        run = self.killed_in_working()
        del self.parts["alpha"]
        self.recover_without_logs(run, "'alpha'")

    def test_above_the_limit_extensions_are_dropped(self):
        def turn(number, session):
            session.handlers.record("acp.received", {"method": "_other/thing"})
            session.handlers.record("acp.received", {"method": "other/thing"})
            engine_tests.good_turn(number, session)

        self.worker.turn = turn
        with mock.patch.object(engine_module, "MAX_TRANSCRIPT_BYTES", 0):
            self.engine.run_task("t")
        run = self.store.runs("t")[0]
        self.assertEqual(self.records(run, "acp.received"), [{"method": "other/thing"}])


def made_up_kinds(test, beta, judged):
    """Two kinds with their own `decide` and `log_parts`."""
    def kind(name, worker):
        def decide(tool_name, tool_input, **context):
            judged.append(name)
            return True

        return cli.Kind(lambda *_: worker, test.quota, decide, (".git", f"{name}-logs"))

    return {"alpha": kind("alpha", test.worker), "beta": kind("beta", beta)}


def check_the_command(test, command, turn):
    test.commit_project(engine_tests.TWO_KINDS)
    beta, judged, allowed = engine_tests.Worker(), [], []

    def coder(number, session):
        asking(allowed)(session)
        session.write(".git/alpha-logs/made.jsonl", "x\n")
        turn(number, session)

    test.worker.turn = coder
    code, out, err = command(kinds=made_up_kinds(test, beta, judged))
    test.assertEqual(code, 0, out + err)
    test.assertTrue(allowed and all(allowed))
    test.assertEqual(set(judged), {"alpha"})
    test.assertTrue(list((test.data / "runs").glob("*/logs/made.jsonl")))


class RunCommandSeamTests(cli_tests.CliCase):
    def test_run_hands_on_decide_and_log_parts(self):
        check_the_command(self, self.run_command, engine_tests.good_turn)


class PhaseCommandSeamTests(phase_tests.PhaseCase):
    def test_phase_hands_on_decide_and_log_parts(self):
        check_the_command(self, self.phase_command, phase_tests.package_turn)


class NeutralWordsTests(unittest.TestCase):
    def test_the_modules_that_run_a_worker_name_no_vendor(self):
        words = re.compile("claude|anthropic|opus|sonnet|haiku", re.IGNORECASE)
        for name in ("worker", "acp_worker", "containers", "permissions", "engine"):
            lines = (SOURCES / f"{name}.py").read_text().splitlines()
            found = [f"{name}.py:{n}: {line}" for n, line in enumerate(lines, 1)
                     if words.search(line)]
            self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
