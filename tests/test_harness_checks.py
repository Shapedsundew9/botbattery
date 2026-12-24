"""Tests for tools.harness.checks, with a fake Docker client.

The class at the end uses real Docker and runs only with BOTBATTERY_DOCKER_TESTS=1.
"""

import base64
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from tools.harness import checks as module
from tools.harness.checks import (
    CheckResult,
    CheckStatus,
    ContainerCheckRunner,
    DockerError,
    cleanup,
    run_checks,
)
from tools.harness.contract import Check, Contract
from tools.harness.workspace import Workspace, git

TEST_TIMEOUT = 60
IMAGE = "botbattery-worker"
SPIKE_IMAGE = "botbattery-spike-worker"  # used where the worker image is not built
FAKE = r'''#!@PYTHON@
import json, os, signal, sys, time
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
with open(os.path.join(here, "log"), "a") as log:
    log.write(json.dumps({"args": args, "env": sorted(os.environ)}) + "\n")
mode = open(os.path.join(here, "mode")).read()
if args[0] != "run":
    if mode == "broken":
        sys.exit("Cannot connect to the Docker daemon")
    if args[0] == "kill":
        open(os.path.join(here, "killed"), "w").close()
    if args[0] == "ps" and mode == "found":
        print("abc\ndef")
    sys.exit(0)

def say(text):
    print(text, flush=True)

def start():
    say("botbattery-check-started")

def wait():
    for _ in range(1000):
        if os.path.exists(os.path.join(here, "killed")):
            os.remove(os.path.join(here, "killed"))
            say("stopped by kill")
            sys.exit(137)
        time.sleep(0.02)

if mode == "daemon":
    say("docker: Cannot connect to the Docker daemon at unix:///x. Is it running?")
    sys.exit(1)
if mode in ("exit125", "nomark"):
    say("docker: Error response from daemon: no such image")
    sys.exit(125 if mode == "exit125" else 0)
if mode == "hang":
    wait()
start()
if mode == "pass":
    sys.stdin.buffer.read()
    say("all good")
elif mode == "fail":
    say("AssertionError: boom")
    sys.exit(1)
elif mode.startswith("exit="):
    sys.exit(int(mode[5:]))
elif mode == "signalled":
    os.kill(os.getpid(), signal.SIGKILL)
elif mode in ("slow", "slow_once"):
    first = os.path.join(here, "first")
    if mode == "slow" or not os.path.exists(first):
        open(first, "w").close()
        say("working")
        wait()
    say("done in time")
elif mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    say("ignoring you")
    time.sleep(20)
elif mode == "inner_timeout":
    time.sleep(0.4)
    sys.exit(124)
elif mode == "endless":
    end = time.monotonic() + 20
    while time.monotonic() < end:
        sys.stdout.write("noise\n" * 1000)
elif mode == "loud":
    for number in range(20000):
        print("line", number)
    say("the FAIL at the end")
    sys.exit(3)
elif mode == "escapes":
    say("\x1b[31mred error\x1b[0m\x1b]0;title\x07 bell\x07\u202e")
    sys.exit(1)
'''


def stop_test(signum, frame):
    raise AssertionError(f"the test took over {TEST_TIMEOUT} s")


def check(timeout=5.0, command=("python3", "-m", "unittest"), env=None, name="unit"):
    # model_construct: the tests need limits below the one second a contract allows.
    return Check.model_construct(
        name=name, command=list(command), timeout_seconds=timeout, env=env or {}
    )


class Base(unittest.TestCase):
    def setUp(self):
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, stop_test))
        self.addCleanup(signal.alarm, 0)
        signal.alarm(TEST_TIMEOUT)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()


class FakeCase(Base):
    def setUp(self):
        super().setUp()
        self.docker = self.root / "docker"
        self.docker.write_text(FAKE.replace("@PYTHON@", sys.executable))
        self.docker.chmod(0o755)
        self.tar = self.root / "tree.tar"
        self.tar.write_bytes(b"x" * 100)
        self.output = self.root / "out.log"
        for name, value in (("KILL_GRACE", 0.5), ("STOP_WAIT", 1.0)):
            patch = mock.patch.object(module, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.runner = ContainerCheckRunner("img", "run-1", docker=str(self.docker))

    def mode(self, mode):
        (self.root / "mode").write_text(mode)

    def run_check(self, mode, **kwargs):
        self.mode(mode)
        return self.runner.run(check(**kwargs), self.tar, self.output)

    def log(self):
        return [json.loads(line) for line in (self.root / "log").read_text().splitlines()]

    def commands(self):
        return [entry["args"][0] for entry in self.log()]


class RunnerTests(FakeCase):
    def test_a_passing_check(self):
        result = self.run_check("pass")
        self.assertEqual((result.status, result.exit_code), (CheckStatus.PASSED, 0))
        self.assertEqual(result.summary, "exit code 0\nall good")
        self.assertEqual((result.name, result.output_path), ("unit", self.output))
        self.assertIn("all good", self.output.read_text())
        self.assertEqual(self.commands(), ["run"])

    def test_the_exact_docker_run_arguments(self):
        with mock.patch.object(module.uuid, "uuid4", return_value=uuid.UUID(int=0)):
            self.mode("pass")
            self.runner.run(
                check(timeout=7, command=["pytest", "a b; rm"], env={"A": "1", "B": "x y"}),
                self.tar, self.output,
            )
        script = (
            "set -e; tar -x -f - -C /work; cd /work; "
            "find . -name __pycache__ -prune -exec rm -rf {} +; limit=$1; shift; "
            'echo botbattery-check-started >&2; exec timeout -k 5 "$limit" "$@"'
        )
        self.assertEqual(self.log()[0]["args"], [
            "run", "--rm", "--init", "--interactive", "--pull", "never",
            "--name", "botbattery-check-run-1-000000000000",
            "--label", "botbattery.run=1", "--label", "botbattery.run-id=run-1",
            "--user", "1000:1000",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--network", "none", "--read-only", "--log-driver", "none",
            "--tmpfs", "/work:rw,exec,nosuid,nodev,mode=1777,size=1g",
            "--tmpfs", "/tmp:rw,exec,nosuid,nodev,mode=1777,size=512m",
            "--tmpfs", "/home/check:rw,exec,nosuid,nodev,mode=1777,size=256m",
            "--memory", "2g", "--memory-swap", "2g", "--cpus", "2", "--pids-limit", "512",
            "--env", "HOME=/home/check", "--env", "PYTHONPYCACHEPREFIX=/tmp/pycache",
            "--env", "A=1", "--env", "B=x y",
            "--entrypoint", "sh", "img",
            "-c", script, "sh", "7", "pytest", "a b; rm",
        ])

    def test_the_client_gets_only_allowed_variables(self):
        with mock.patch.dict(os.environ, {"WORKER_TOKEN": "s", "DOCKER_HOST": "unix:///x"}):
            self.run_check("pass")
        names = set(self.log()[0]["env"]) - {"LC_CTYPE"}  # Python may add this one itself
        self.assertEqual(names, {"PATH", "DOCKER_HOST", "DOCKER_CONFIG"})

    def test_a_failing_check(self):
        result = self.run_check("fail")
        self.assertEqual((result.status, result.exit_code), (CheckStatus.FAILED, 1))
        self.assertEqual(result.summary, "exit code 1\nAssertionError: boom")

    def test_a_command_missing_in_the_image_is_a_failure(self):
        for code, text in ((127, "not found"), (126, "cannot be executed"), (125, "125")):
            with self.subTest(code=code):
                result = self.run_check(f"exit={code}")
                self.assertEqual(result.status, CheckStatus.FAILED)
                self.assertIn(text, result.summary)

    def test_docker_failures_are_errors(self):
        for mode, text in (
            ("exit125", "no such image"), ("daemon", "Cannot connect"), ("nomark", "did not"),
        ):
            with self.subTest(mode=mode):
                result = self.run_check(mode)
                self.assertEqual(result.status, CheckStatus.ERROR)
                self.assertIn(text, result.summary)

    def test_a_missing_docker_executable_is_an_error(self):
        runner = ContainerCheckRunner("img", "run-1", docker=str(self.root / "none"))
        result = runner.run(check(), self.tar, self.output)
        self.assertEqual((result.status, result.exit_code), (CheckStatus.ERROR, None))
        self.assertIn("could not be started", result.summary)

    def test_a_client_ended_by_a_signal_is_an_error(self):
        self.assertEqual(self.run_check("signalled").status, CheckStatus.ERROR)

    def test_our_time_limit_kills_the_container_by_name(self):
        result = self.run_check("slow", timeout=0.2)
        self.assertEqual((result.status, result.exit_code), (CheckStatus.TIMED_OUT, None))
        self.assertIn("working", result.summary)
        self.assertIn("stopped by kill", result.summary)
        run, kill, remove = [entry["args"] for entry in self.log()]
        name = run[run.index("--name") + 1]
        self.assertEqual(kill, ["kill", name])
        self.assertEqual(remove, ["rm", "--force", name])

    def test_a_hang_before_the_start_is_an_error(self):
        result = self.run_check("hang", timeout=0.2)
        self.assertEqual(result.status, CheckStatus.ERROR)
        self.assertEqual(self.commands(), ["run", "kill", "rm"])

    def test_the_containers_own_timeout(self):
        result = self.run_check("inner_timeout", timeout=0.3)
        self.assertEqual((result.status, result.exit_code), (CheckStatus.TIMED_OUT, 124))
        self.assertEqual(self.commands(), ["run"])

    def test_an_early_exit_124_is_a_failure(self):
        self.assertEqual(self.run_check("exit=124").status, CheckStatus.FAILED)

    def test_a_client_that_ignores_sigterm_is_still_ended(self):
        begin = time.monotonic()
        result = self.run_check("stubborn", timeout=0.2)
        self.assertEqual(result.status, CheckStatus.TIMED_OUT)
        self.assertLess(time.monotonic() - begin, 10)

    def test_endless_output_is_cut_and_still_times_out(self):
        with mock.patch.object(module, "MAX_OUTPUT", 200_000):
            result = self.run_check("endless", timeout=0.5)
        self.assertEqual(result.status, CheckStatus.TIMED_OUT)
        self.assertLess(self.output.stat().st_size, 200_100)
        self.assertIn("noise", result.summary)

    def test_long_output_keeps_its_end_and_the_exit_code(self):
        with mock.patch.object(module, "MAX_OUTPUT", 100_000):
            result = self.run_check("loud")
        self.assertEqual((result.status, result.exit_code), (CheckStatus.FAILED, 3))
        text = self.output.read_text()
        self.assertLess(len(text), 100_100)
        for part in ("line 0\n", "[... output cut ...]", "the FAIL at the end"):
            self.assertIn(part, text)
        self.assertIn("the FAIL at the end", result.summary)

    def test_the_summary_is_limited_and_clean(self):
        summary = self.run_check("escapes").summary
        self.assertEqual(summary, "exit code 1\nred error bell")

    def test_a_bad_run_id_is_refused(self):
        with self.assertRaises(DockerError):
            ContainerCheckRunner("img", "a b")


class SummaryTests(unittest.TestCase):
    def test_failure_lines_and_the_last_lines_within_the_limits(self):
        lines = ["Error: early"] + [f"ok {n}" for n in range(100)]
        summary = module._summarise("exit code 1", "\n".join(lines)).split("\n")
        self.assertEqual(summary[:3], ["exit code 1", "Error: early", "ok 70"])
        self.assertEqual(summary[-1], "ok 99")

        many = module._summarise("h", "\n".join("error " + "x" * 500 for _ in range(200)))
        self.assertLessEqual(len(many), 4000)
        self.assertLessEqual(len(many.split("\n")), 60)
        short = module._summarise("h", "\n".join("error" for _ in range(200)))
        self.assertEqual(len(short.split("\n")), 60)


class CleanupTests(FakeCase):
    def test_removes_the_containers_with_both_labels(self):
        self.mode("found")
        cleanup("run-1", docker=str(self.docker))
        self.assertEqual([entry["args"] for entry in self.log()], [
            ["ps", "--all", "--quiet", "--filter", "label=botbattery.run=1",
             "--filter", "label=botbattery.run-id=run-1"],
            ["rm", "--force", "abc", "def"],
        ])

    def test_nothing_to_remove(self):
        self.mode("none")
        cleanup("run-1", docker=str(self.docker))
        self.assertEqual(self.commands(), ["ps"])

    def test_failures_are_raised(self):
        self.mode("broken")
        with self.assertRaisesRegex(DockerError, "Cannot connect"):
            cleanup("run-1", docker=str(self.docker))
        with self.assertRaises(DockerError):
            cleanup("run-1", docker=str(self.root / "none"))
        with self.assertRaises(DockerError):
            cleanup("", docker=str(self.docker))


def make_workspace(root):
    repo = root / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("a\n")
    git(repo, "init", "--quiet", "--initial-branch=main")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "--quiet", "-m", "c")
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    return Workspace.create(repo, root / "data", "run-1", head)


def contract_of(*checks):
    return Contract.model_validate({
        "version": 1,
        "limits": {"minutes": 1, "turns": 1, "tokens": 1},
        "checks": list(checks),
    })


class Scripted:
    """A runner that gives prepared statuses and notes what it was given."""

    def __init__(self, *statuses):
        self.statuses = list(statuses)
        self.calls = []

    def run(self, check, tree_tar, output_path):
        self.calls.append((check.name, tree_tar.read_bytes()[:5], output_path.name))
        return CheckResult(check.name, self.statuses.pop(0), 0, 0.0, "", output_path)


class RunChecksTests(Base):
    def run_with(self, *statuses):
        ws = make_workspace(self.root)
        names = ("../one", "two")
        contract = contract_of(
            *({"name": n, "command": ["true"], "timeout_seconds": 1} for n in names)
        )
        runner = Scripted(*statuses)
        results = run_checks(runner, ws, ws.tree(), contract, self.root / "out")
        return runner, results

    def test_all_checks_run_in_order_on_the_tree(self):
        runner, results = self.run_with(CheckStatus.FAILED, CheckStatus.PASSED)
        self.assertEqual(runner.calls, [
            ("../one", b"a.txt", "check-1.log"), ("two", b"a.txt", "check-2.log"),
        ])
        self.assertEqual([r.status for r in results], ["failed", "passed"])
        self.assertEqual([r.attempts for r in results], [1, 1])
        self.assertEqual(list((self.root / "out").iterdir()), [])  # the tar is gone

    def test_a_timeout_is_run_once_more(self):
        runner, results = self.run_with("timed_out", "passed", "error")
        self.assertEqual([c[0] for c in runner.calls], ["../one", "../one", "two"])
        self.assertEqual([(r.status, r.attempts) for r in results],
                         [("passed", 2), ("error", 1)])

    def test_two_timeouts_stay_timed_out(self):
        runner, results = self.run_with("timed_out", "timed_out", "passed")
        self.assertEqual([(r.status, r.attempts) for r in results],
                         [("timed_out", 2), ("passed", 1)])
        self.assertEqual(len(runner.calls), 3)


class TimeoutRetryTests(FakeCase):
    """The retry through the real runner."""

    def results(self, mode):
        self.mode(mode)
        ws = make_workspace(self.root)
        contract = contract_of({"name": "n", "command": ["true"], "timeout_seconds": 1})
        with mock.patch.object(module, "KILL_GRACE", -0.5):
            return run_checks(self.runner, ws, ws.tree(), contract, self.root / "out")

    def test_one_timeout(self):
        [result] = self.results("slow_once")
        self.assertEqual((result.status, result.attempts), (CheckStatus.PASSED, 2))

    def test_two_timeouts(self):
        [result] = self.results("slow")
        self.assertEqual((result.status, result.attempts), (CheckStatus.TIMED_OUT, 2))


def docker_image():
    """Return the image for the Docker tests, or None if they are not to run."""
    if os.environ.get("BOTBATTERY_DOCKER_TESTS") != "1":
        return None
    for image in (IMAGE, SPIKE_IMAGE):
        inspect = ["docker", "image", "inspect", image]
        if subprocess.run(inspect, capture_output=True, timeout=30).returncode == 0:
            return image
    return None


DOCKER_IMAGE = docker_image()


@unittest.skipUnless(DOCKER_IMAGE, "needs BOTBATTERY_DOCKER_TESTS=1 and an image")
class DockerTests(Base):
    def run_in_docker(self, code, env=None, files=None):
        ws = make_workspace(self.root)
        for name, content in (files or {}).items():
            (ws.clone / name).parent.mkdir(exist_ok=True)
            (ws.clone / name).write_bytes(content)
        (ws.clone / "out").symlink_to("/etc")
        (ws.clone / "-odd name\n").write_text("x")
        contract = contract_of({
            "name": "real", "command": ["python3", "-c", code], "timeout_seconds": 60,
            "env": env or {},
        })
        run_id = f"test-{uuid.uuid4().hex[:8]}"
        self.addCleanup(cleanup, run_id)
        runner = ContainerCheckRunner(DOCKER_IMAGE, run_id)
        [result] = run_checks(runner, ws, ws.tree(), contract, self.root / "out")
        return result

    def test_a_passing_check_without_network(self):
        result = self.run_in_docker(
            "import os, socket\n"
            "assert open('a.txt').read() == 'a\\n'\n"
            "assert os.readlink('out') == '/etc' and os.path.exists('-odd name\\n')\n"
            "assert [n for _, n in socket.if_nameindex()] == ['lo']\n"
            "assert os.getuid() == 1000 and os.environ['GIVEN'] == 'yes'\n"
            "assert os.environ['HOME'] == '/home/check'\n"
            "for folder in ('.', '/tmp', os.environ['HOME']):\n"
            "    open(folder + '/w', 'w').close()\n"
            "assert not os.access('/usr', os.W_OK)\n",
            env={"GIVEN": "yes"},
        )
        self.assertEqual(result.status, CheckStatus.PASSED, result.summary)

    def test_planted_bytecode_does_not_hide_broken_source(self):
        # Bytecode of a good source, made by the image's Python, that is never compared.
        compile_good = (
            "import base64, py_compile, sys\n"
            "open('/tmp/calc.py', 'w').write('def add(a, b):\\n    return a + b\\n')\n"
            "py_compile.compile('/tmp/calc.py', cfile='/tmp/calc.pyc',\n"
            "    invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)\n"
            "data = open('/tmp/calc.pyc', 'rb').read()\n"
            "print(sys.implementation.cache_tag, base64.b64encode(data).decode())\n"
        )
        tag, data = subprocess.run(
            ["docker", "run", "--rm", "--label", "botbattery.run=1", "--network", "none",
             "--entrypoint", "python3", DOCKER_IMAGE, "-c", compile_good],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout.split()
        files = {
            "calc.py": b"def add(a, b):\n    return a - b\n",
            f"__pycache__/calc.{tag}.pyc": base64.b64decode(data),
        }
        script = "import calc\nassert calc.add(1, 1) == 2\n"
        # An empty variable is the same as a check that starts Python without it.
        result = self.run_in_docker(script, files=files, env={"PYTHONPYCACHEPREFIX": ""})
        self.assertEqual(result.status, CheckStatus.FAILED, result.summary)

    def test_a_failing_check(self):
        result = self.run_in_docker(
            "import socket\n"
            "socket.create_connection(('1.1.1.1', 53), timeout=5)\n"
        )
        self.assertEqual((result.status, result.exit_code), (CheckStatus.FAILED, 1))
        self.assertIn("Network is unreachable", result.summary)


if __name__ == "__main__":
    unittest.main()
