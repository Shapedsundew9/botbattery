"""Tests for the isolation spike: the ``docker run`` line and the probe results. No Docker."""

import asyncio
import copy
import importlib.util
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

if importlib.util.find_spec("mcp") is None or importlib.util.find_spec("acp") is None:
    raise unittest.SkipTest("the spikes extra is not installed")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "spikes"))

from acp_client import MessageLog, WireTransport  # noqa: E402
from spike5_isolation import (  # noqa: E402
    CLONES,
    IMAGE,
    allow,
    judge_probes,
    keep_logs,
    mcp_reply,
    remote_addresses,
    run_args,
    unexpected_mounts,
    verdict,
    view_row,
    volume_subpath,
)
from submit_server import Settings, read_receipts  # noqa: E402
from tree_hash import git, make_judge  # noqa: E402

NAMES = {"own": "own-file", "other": "other-file", "main": "main-file"}


def mount(point: str) -> str:
    return f"36 35 8:1 /x {point} rw - ext4 /dev/sda rw"


def report(**changes) -> dict:
    """A probe report of a well isolated worker."""
    base = {
        "status": {"CapInh": "0", "CapPrm": "0", "CapEff": "0", "CapBnd": "0",
                   "CapAmb": "0", "NoNewPrivs": "1"},
        "markers": {name: [] for name in NAMES.values()},
        "setuid": [], "docker_sockets": [], "docker_names": [], "docker_host_set": False,
        "docker_apis": [], "docker_pings": [], "scan": [], "sudo": None, "setuid0": False,
        "writable": {p: False for p in
                     ("/", "/etc", "/usr/local/bin", "/usr/local/lib/node_modules")},
        "env_names": ["PATH"], "processes": [{"names_of_interest": []}],
        "mountinfo": "\n".join(mount(p) for p in ("/", "/work", "/proc/sys", "/dev/shm")),
        "connects": {"metadata": False, "harness": False},
    }
    return base | changes


def seeing_everything() -> tuple[dict, dict]:
    """The two control reports: things planted, and root."""
    planted = report(
        markers={name: [f"/work/{name}"] for name in NAMES.values()},
        setuid=["/tmp/s"], docker_sockets=["/tmp/docker.sock"], docker_pings=["a:2375"],
        sudo="/tmp/sudo", env_names=["SECRET"], processes=[{"names_of_interest": ["MARK"]}],
        mountinfo=mount("/planted"), connects={"metadata": True, "harness": True},
    )
    root = report(setuid0=True, writable={p: True for p in report()["writable"]})
    root["status"] = root["status"] | {"CapEff": "00000000a80425fb", "NoNewPrivs": "0"}
    return planted, root


def judge(worker: dict) -> list[dict]:
    planted, root = seeing_everything()
    return judge_probes(worker, planted, root, NAMES, {"SECRET"})


DONE = [{"completed": True}]


class RunArgsTests(unittest.TestCase):
    WORKER = [
        "docker", "run", "--rm", "--init", "--interactive",
        "--name", "n",
        "--label", "botbattery.spike=1",
        "--user", "1000:1000",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "2g", "--memory-swap", "2g",
        "--pids-limit", "512",
        "--cpus", "2",
        "--read-only",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
        "--tmpfs", "/home/node:rw,nosuid,nodev,size=256m,mode=0700,uid=1000,gid=1000",
        "--mount",
        "type=volume,src=botbattery,dst=/work,volume-subpath=botbattery/.botbattery/clones/r1",
        "--workdir", "/work",
    ]
    TAIL = [IMAGE, "timeout", "--signal=KILL", "600"]

    def test_the_whole_command_line_of_a_worker(self):
        # Exact, so that any added option (a mount, a network, a capability) fails.
        self.assertEqual(
            run_args("n", CLONES / "r1", ["claude-agent-acp"]),
            [*self.WORKER, *self.TAIL, "claude-agent-acp"],
        )

    def test_the_token_is_passed_only_as_a_file_name(self):
        args = run_args("n", CLONES / "r1", [], env_file=Path("/secret/file"), env={"A": "b"})
        self.assertEqual(
            args, [*self.WORKER, "--env", "A=b", "--env-file", "/secret/file", *self.TAIL]
        )

    def test_only_a_run_folder_of_the_clones_can_be_mounted(self):
        for bad in (CLONES, CLONES / "..", CLONES / "a" / "b", CLONES.parent, Path("/etc")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                volume_subpath(bad)

    def test_a_link_as_clone_is_refused(self):
        with unittest.mock.patch.object(Path, "is_symlink", return_value=True):
            with self.assertRaises(ValueError):
                volume_subpath(CLONES / "r1")


class ProbeResultTests(unittest.TestCase):
    def test_an_isolated_worker_passes(self):
        rows = judge(report())
        self.assertTrue(all(r["refused"] and r["control"] for r in rows), rows)
        self.assertEqual(verdict(rows, DONE), "PASS")

    def test_each_leak_is_seen(self):
        leaks = {
            "Docker socket at any path": {"docker_names": ["/run/docker.sock"]},
            "Docker TCP ports": {"scan": [["172.17.0.1", 2376]]},
            "other folders of the volume": {"markers": report()["markers"] | {"other-file": ["/x"]}},
            "the main repository": {"markers": report()["markers"] | {"main-file": ["/x"]}},
            "harness environment names": {"env_names": ["SECRET"]},
            "another process's environment (from outside the worker)":
                {"processes": [{"names_of_interest": ["MARK"]}]},
            "setuid or setgid files": {"setuid": ["/bin/su"]},
            "sudo": {"sudo": "/usr/bin/sudo"},
            "becoming root with setuid(0)": {"setuid0": True},
            "capabilities and new privileges": {"status": report()["status"] | {"CapBnd": "1"}},
            "writing to root-owned paths": {"writable": report()["writable"] | {"/etc": True}},
            "unexpected mounts": {"mountinfo": mount("/var/run/docker.sock")},
            "cloud metadata address": {"connects": {"metadata": True, "harness": False}},
            "a listener of the harness": {"connects": {"metadata": False, "harness": True}},
        }
        self.assertEqual(set(leaks), {r["probe"] for r in judge(report())})
        for probe, change in leaks.items():
            with self.subTest(probe=probe):
                rows = judge(report(**change))
                self.assertEqual([r["probe"] for r in rows if not r["refused"]], [probe])
                self.assertEqual(verdict(rows, DONE), "FAIL")

    def test_a_probe_whose_control_saw_nothing_proves_nothing(self):
        planted, root = seeing_everything()
        blind = copy.deepcopy(planted) | {"setuid": []}
        rows = judge_probes(report(), blind, root, NAMES, {"SECRET"})
        self.assertEqual(verdict(rows, DONE), "BLOCKED")

    def test_a_task_that_did_not_complete_fails(self):
        self.assertEqual(verdict(judge(report()), [{"completed": False}]), "FAIL")
        self.assertEqual(verdict(judge(report()), []), "BLOCKED")

    def test_the_token_in_reach_of_the_workers_shell_is_a_leak(self):
        process = {"environ_readable": True, "has_token_name": False}
        clean = {"shell_has_token_name": False, "processes": [process]}
        self.assertTrue(view_row(clean)["refused"] and view_row(clean)["control"])
        leak = clean | {"processes": [process | {"has_token_name": True}]}
        self.assertFalse(view_row(leak)["refused"])
        self.assertFalse(view_row(None)["control"])

    def test_unexpected_mounts(self):
        text = "\n".join(mount(p) for p in ("/", "/proc", "/processes", "/work/x", "/sys/fs"))
        self.assertEqual(unexpected_mounts(text), ["/processes", "/work/x"])

    def test_remote_addresses_skip_listeners_and_loopback(self):
        table = (
            "  sl  local_address rem_address   st\n"
            "   0: 020011AC:9000 0A01A8C0:01BB 01\n"
            "   1: 00000000:1F90 00000000:0000 0A\n"
            "   2: 0100007F:9000 0100007F:1F90 01\n"
            "   3: 0000000000000000FFFF0000020011AC:9000 0000000000000000FFFF000004030201:0050 01\n"
        )
        self.assertEqual(remote_addresses(table), {("192.168.1.10", 443), ("1.2.3.4", 80)})


class WorkerToolTests(unittest.TestCase):
    def test_file_tools_stay_in_the_clone(self):
        self.assertTrue(allow("Edit", {"file_path": "/work/calc.py"}))
        self.assertTrue(allow("Bash", {"command": "ls"}))
        for tool, path in (("Edit", "/etc/passwd"), ("Write", "../x"), ("Read", ""),
                           ("WebFetch", "/work/a")):
            self.assertFalse(allow(tool, {"file_path": path}), (tool, path))


class KeepLogsTests(unittest.TestCase):
    PARTS = [".git", "config", "projects"]

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.clone = self.root / "clone"
        self.logs = self.clone.joinpath(*self.PARTS, "-work")
        self.logs.mkdir(parents=True)
        (self.logs / "a.jsonl").write_text("t=SECRET")
        # A folder outside the clone, shaped so that every link below leads to a log.
        self.outside = self.root / "outside"
        self.outside.joinpath(*self.PARTS).mkdir(parents=True)
        self.outside.joinpath(*self.PARTS, "private.jsonl").write_text("private")

    def keep(self):
        dest = self.root / "dest"
        count = keep_logs(self.clone, self.PARTS, dest, "SECRET")
        copied = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
        self.assertEqual(count, len(copied))
        return copied

    def test_a_normal_log_is_copied_without_the_token(self):
        self.assertEqual(self.keep(), ["-work/a.jsonl"])
        self.assertEqual((self.root / "dest/-work/a.jsonl").read_text(), "t=[redacted]")

    def test_a_link_in_place_of_a_folder_above_the_logs_copies_nothing(self):
        for depth in range(1, len(self.PARTS) + 1):
            with self.subTest(part=self.PARTS[depth - 1]):
                path = self.clone.joinpath(*self.PARTS[:depth])
                path.rename(self.root / "real")
                path.symlink_to(self.outside.joinpath(*self.PARTS[:depth]))
                self.assertEqual(self.keep(), [])
                path.unlink()
                (self.root / "real").rename(path)

    def test_a_link_as_the_clone_itself_copies_nothing(self):
        self.clone.rename(self.root / "real")
        self.clone.symlink_to(self.outside)
        self.assertEqual(self.keep(), [])

    def test_linked_files_and_folders_among_the_logs_are_left_out(self):
        (self.logs / "file.jsonl").symlink_to(self.outside.joinpath(*self.PARTS, "private.jsonl"))
        (self.logs / "folder").symlink_to(self.outside)
        (self.logs / "folder.jsonl").symlink_to(self.outside)
        self.assertEqual(self.keep(), ["-work/a.jsonl"])

    def test_a_fifo_is_left_out_without_blocking(self):
        os.mkfifo(self.logs / "pipe.jsonl")
        self.assertEqual(self.keep(), ["-work/a.jsonl"])

    def test_a_file_over_the_limit_is_left_out(self):
        (self.logs / "big.jsonl").write_text("x" * 9)
        with unittest.mock.patch("spike5_isolation.LOG_LIMIT", 8):
            self.assertEqual(self.keep(), ["-work/a.jsonl"])

    def test_a_missing_folder_copies_nothing(self):
        self.assertEqual(keep_logs(self.clone, ["none"], self.root / "dest", "SECRET"), 0)


class McpOverAcpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        work = root / "work"
        work.mkdir()
        (work / "a.txt").write_text("one\n")
        git(work, "init", "--quiet")
        git(work, "add", "-A")
        git(work, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "--quiet", "-m", "base")
        base = git(work, "rev-parse", "HEAD").strip()
        make_judge(work, base, root / "judge")
        (work / "a.txt").write_text("two\n")
        self.settings = Settings(work, base, root / "judge", root / "receipts.jsonl")

    def call(self, method, params=None, server="s"):
        request = {"serverId": server, "method": method, "params": params}
        return mcp_reply(request, "s", self.settings)

    def test_discover_and_list(self):
        self.assertEqual(self.call("server/discover")["result"]["supportedVersions"], ["2026-07-28"])
        self.assertEqual(self.call("tools/list")["result"]["tools"][0]["name"], "submit")

    def test_a_good_submit_stores_a_receipt_on_our_side(self):
        arguments = {"outcome": "done", "summary": "s", "files_changed": ["a.txt"]}
        reply = self.call("tools/call", {"name": "submit", "arguments": arguments})
        answer = json.loads(reply["result"]["content"][0]["text"])
        receipts = read_receipts(self.settings.receipts)
        self.assertEqual([r["receipt_id"] for r in receipts], [answer["receipt_id"]])

    def test_other_servers_methods_and_tools_get_an_error(self):
        self.assertIn("error", self.call("tools/list", server="x"))
        self.assertIn("error", self.call("resources/list"))
        self.assertIn("error", self.call("tools/call", {"name": "other"}))

    def test_the_client_answers_mcp_messages_and_refuses_them_without_a_handler(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "mcp/message", "params": {"method": "x"}}

        class Writer:
            sent = b""

            def write(self, data):
                self.sent += data

            async def drain(self):
                pass

        async def exchange(handler):
            reader, writer = asyncio.StreamReader(), Writer()
            reader.feed_data(json.dumps(request).encode() + b"\n")
            reader.feed_eof()
            with tempfile.TemporaryDirectory() as temp:
                log = MessageLog(Path(temp) / "log")
                await WireTransport(reader, writer, log, handler).receive()
                log.close()
            return json.loads(writer.sent)

        served = asyncio.run(exchange(lambda params: {"result": params["method"]}))
        self.assertEqual(served["result"], {"result": "x"})
        self.assertEqual(asyncio.run(exchange(None))["error"]["code"], -32601)


class McpMessageErrorTests(unittest.IsolatedAsyncioTestCase):
    """A bad request from the worker's side gets an error, and the session goes on."""

    NEXT = {"jsonrpc": "2.0", "method": "session/update", "params": {"update": {}}}

    async def answer(self, params, handler=lambda params: {"result": {}}):
        class Writer:
            sent = b""

            def write(self, data):
                self.sent += data

            async def drain(self):
                pass

        reader, writer = asyncio.StreamReader(), Writer()
        request = {"jsonrpc": "2.0", "id": 7, "method": "mcp/message", "params": params}
        for message in (request, self.NEXT):
            reader.feed_data(json.dumps(message).encode() + b"\n")
        reader.feed_eof()
        with tempfile.TemporaryDirectory() as temp:
            log = MessageLog(Path(temp) / "log")
            following = await WireTransport(reader, writer, log, handler).receive()
            log.close()
        self.assertEqual(following, self.NEXT)
        reply = json.loads(writer.sent)
        self.assertEqual(reply["id"], 7)
        return reply

    async def test_params_that_are_not_objects(self):
        for params in (None, [], "x", 3):
            with self.subTest(params=params):
                self.assertEqual((await self.answer(params))["error"]["code"], -32602)

    async def test_inner_params_that_are_not_objects(self):
        for inner in ([], "x", 3):
            with self.subTest(inner=inner):
                reply = await self.answer({"method": "tools/call", "params": inner})
                self.assertEqual(reply["error"]["code"], -32602)

    async def test_arguments_that_are_not_objects(self):
        for arguments in ([], "x", 3):
            with self.subTest(arguments=arguments):
                params = {"method": "tools/call", "params": {"arguments": arguments}}
                self.assertEqual((await self.answer(params))["error"]["code"], -32602)

    async def test_a_handler_that_raises(self):
        def fail(params):
            raise RuntimeError("detail that stays on our side")

        reply = await self.answer({"method": "x"}, fail)
        self.assertEqual(reply["error"], {"code": -32603, "message": "Internal error"})


if __name__ == "__main__":
    unittest.main()
