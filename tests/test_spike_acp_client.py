"""Tests for the parts of the spike client that make its results trustworthy."""

import asyncio
import contextlib
import importlib.util
import json
import os
import select
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if importlib.util.find_spec("acp") is None:
    raise unittest.SkipTest("the spikes extra (agent-client-protocol) is not installed")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "spikes"))

import acp_client  # noqa: E402
import spike1_tokens  # noqa: E402
from acp.schema import PermissionOption, ToolCallUpdate  # noqa: E402

from tools.usage_report import Request, total_of  # noqa: E402

FAKE_ADAPTER = """
import json, sys

def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

for line in sys.stdin:
    message = json.loads(line)
    result = {"initialize": {"protocolVersion": 1}, "session/new": {"sessionId": "s1"}}
    send({"id": message["id"], "result": result.get(message["method"], {})})
"""

# Starts a child in its own process group; the child inherits the ignored SIGTERM.
CHILD = """
import signal, subprocess, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
quiet = subprocess.DEVNULL
child = subprocess.Popen(
    [sys.executable, "-c", "import signal; signal.pause()"],
    stdin=quiet, stdout=quiet, stderr=quiet,
)
open("child.pid", "w").write(str(child.pid))
"""

LEAVING_ADAPTER = CHILD + FAKE_ADAPTER
STUBBORN_ADAPTER = LEAVING_ADAPTER + "signal.pause()\n"

# On a prompt it sends requests of its own and waits for all the answers.
ASKING_ADAPTER = FAKE_ADAPTER.replace(
    "    result = {",
    """    if message["method"] == "session/prompt":
        option = {"optionId": "no", "name": "No", "kind": "reject_once"}
        call = {"toolCallId": "t"}
        requests = {
            "terminal": ("terminal/create", {"sessionId": "s1", "command": "ls"}),
            "file": ("fs/read_text_file", {"sessionId": "s1", "path": "/x"}),
            "unknown": ("made/up", {}),
            "permission": (
                "session/request_permission",
                {"sessionId": "s1", "toolCall": call, "options": [option]},
            ),
        }
        for name, (method, params) in requests.items():
            send({"id": name, "method": method, "params": params})
        for _ in requests:
            sys.stdin.readline()
        send({"id": message["id"], "result": {"stopReason": "end_turn"}})
        continue
    result = {""",
)


def kill_if_running(descriptor):
    with contextlib.suppress(ProcessLookupError):
        signal.pidfd_send_signal(descriptor, signal.SIGKILL)


class EnvironmentTests(unittest.TestCase):
    def test_only_allowlisted_variables_are_passed_on(self):
        parent = {"PATH": "/bin", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "x", "SECRET": "y"}
        with mock.patch.dict(os.environ, parent, clear=True):
            env = acp_client.build_env(Path("/h"), Path("/c"), "tok")
        env.pop("CLAUDE_CODE_EXECUTABLE", None)
        self.assertEqual(
            env,
            {
                "PATH": "/bin",
                "LANG": "C.UTF-8",
                "HOME": "/h",
                "CLAUDE_CONFIG_DIR": "/c",
                "CLAUDE_CODE_OAUTH_TOKEN": "tok",
            },
        )

    def test_extra_env_adds_and_removes(self):
        env = acp_client.build_env(Path("/h"), Path("/c"), "tok", {"A": "1", "HOME": None})
        self.assertEqual(env["A"], "1")
        self.assertNotIn("HOME", env)

    def test_token_file_with_another_variable_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "token"
            path.write_text("OTHER=abc\n")
            with self.assertRaises(ValueError):
                acp_client.read_token(path)


class MessageLogTests(unittest.TestCase):
    def test_lines_are_flushed_redacted_and_kept_when_not_json(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "log.jsonl"
            log = acp_client.MessageLog(path, "s3cret")
            self.addCleanup(log.close)
            log.write("send", '{"a": "s3cret"}\n')
            log.write("recv", "not json s3cret\n")
            first, second = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual((first["dir"], first["message"]), ("send", {"a": "[redacted]"}))
        self.assertEqual(second["raw"], "not json [redacted]")
        self.assertLessEqual(first["t"], second["t"])


class PermissionTests(unittest.IsolatedAsyncioTestCase):
    async def ask(self, decide, session_id="s1", kinds=("allow_always", "allow_once", "reject_once")):
        client = acp_client.PermissionClient(decide)
        client.session_id = "s1"
        options = [PermissionOption(option_id=kind, name=kind, kind=kind) for kind in kinds]
        response = await client.request_permission(
            session_id, ToolCallUpdate(tool_call_id="t", kind="edit"), options
        )
        return getattr(response.outcome, "option_id", response.outcome.outcome)

    async def test_allow_picks_allow_once_not_the_first_option(self):
        self.assertEqual(await self.ask(lambda call: call["kind"] == "edit"), "allow_once")

    async def test_everything_else_is_denied(self):
        def broken(call):
            raise RuntimeError("boom")

        for decide in (None, broken, lambda call: False, lambda call: "allow"):
            self.assertEqual(await self.ask(decide), "reject_once")
        self.assertEqual(await self.ask(lambda call: True, session_id="other"), "reject_once")

    async def test_missing_option_kind_cancels(self):
        self.assertEqual(await self.ask(None, kinds=("allow_once",)), "cancelled")
        self.assertEqual(await self.ask(lambda call: True, kinds=("allow_always",)), "cancelled")


class OpenSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.log = self.root / "log.jsonl"
        patcher = mock.patch.object(acp_client, "STOP_TIMEOUT", 0.1)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open(self, script, **options):
        return acp_client.open_session(
            self.root,
            config_dir=self.root,
            log_path=self.log,
            command=(sys.executable, "-c", script),
            token="tok",
            **options,
        )

    def sent(self):
        records = map(json.loads, self.log.read_text().splitlines())
        return [record["message"] for record in records if record["dir"] == "send"]

    def watch(self, pid):
        """Return a descriptor that becomes readable when the process has ended."""
        descriptor = os.pidfd_open(pid)
        self.addCleanup(os.close, descriptor)
        # If the client fails to stop it, the test must.
        self.addCleanup(kill_if_running, descriptor)
        return descriptor

    async def run_and_watch(self, script, body_raises):
        """Open and leave a session; return watches on the adapter and its child."""
        watched = []
        async with asyncio.timeout(5):
            try:
                async with self.open(script) as session:
                    child = int((self.root / "child.pid").read_text())
                    watched += [self.watch(session.pid), self.watch(child)]
                    if body_raises:
                        raise RuntimeError("body")
            except RuntimeError:
                self.assertTrue(body_raises)
        return watched

    def assert_ended(self, descriptor, what):
        # Waits for the exit event; a signal already sent is delivered at once.
        self.assertTrue(select.select([descriptor], [], [], 1)[0], f"{what} is still running")

    async def test_stubborn_adapter_and_child_are_stopped_on_normal_exit(self):
        adapter, child = await self.run_and_watch(STUBBORN_ADAPTER, body_raises=False)
        self.assert_ended(adapter, "adapter")
        self.assert_ended(child, "child")

    async def test_stubborn_adapter_and_child_are_stopped_when_the_body_raises(self):
        adapter, child = await self.run_and_watch(STUBBORN_ADAPTER, body_raises=True)
        self.assert_ended(adapter, "adapter")
        self.assert_ended(child, "child")

    async def test_child_left_by_an_adapter_that_exits_is_stopped(self):
        adapter, child = await self.run_and_watch(LEAVING_ADAPTER, body_raises=False)
        self.assert_ended(adapter, "adapter")
        self.assert_ended(child, "child")

    async def test_setup_messages_are_logged_with_the_workspace_as_cwd(self):
        async with self.open(FAKE_ADAPTER):
            pass
        sent = self.sent()
        self.assertEqual(
            [message["method"] for message in sent],
            ["initialize", "session/new", "session/set_mode"],
        )
        self.assertEqual(sent[1]["params"]["cwd"], str(self.root))

    async def test_session_cwd_replaces_the_workspace_path(self):
        async with self.open(FAKE_ADAPTER, session_cwd="/work"):
            pass
        self.assertEqual(self.sent()[1]["params"]["cwd"], "/work")

    async def test_requests_we_do_not_implement_are_answered_method_not_found(self):
        async with asyncio.timeout(5):
            async with self.open(ASKING_ADAPTER) as session:
                await session.prompt("go")
        answers = {m["id"]: m for m in self.sent() if "method" not in m}
        for request_id in ("terminal", "file", "unknown"):
            self.assertNotIn("result", answers[request_id])
            self.assertEqual(answers[request_id]["error"]["code"], -32601)
        self.assertEqual(answers["permission"]["result"]["outcome"]["optionId"], "no")


class CompareTests(unittest.TestCase):
    totals = total_of([Request("claude-haiku-5-5", None, None, 1, 2, 3, 4, 5)])
    usage = {"inputTokens": 1, "cachedReadTokens": 2, "cachedWriteTokens": 7, "outputTokens": 5}

    def test_equal_counts_match_with_both_write_kinds_added(self):
        result = spike1_tokens.compare(self.usage, self.totals)
        self.assertTrue(all(field["match"] for field in result.values()))

    def test_different_or_missing_counts_do_not_match(self):
        result = spike1_tokens.compare(self.usage | {"outputTokens": 6}, self.totals)
        self.assertFalse(result["output"]["match"])
        self.assertTrue(result["input"]["match"])
        self.assertFalse(any(f["match"] for f in spike1_tokens.compare({}, self.totals).values()))


if __name__ == "__main__":
    unittest.main()
