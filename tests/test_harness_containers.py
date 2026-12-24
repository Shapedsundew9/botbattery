"""Tests for tools.harness.containers, with a fake Docker client.

The class at the end uses real Docker and runs only with BOTBATTERY_DOCKER_TESTS=1.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from tools.harness import containers as module
from tools.harness.acp_worker import Timings
from tools.harness.containers import (
    ClaudeContainerWorker,
    ContainerWorker,
    DockerError,
    stop,
    volume_subpath,
    worker_command,
)
from tools.harness.contract import Limits
from tools.harness.permissions import worker_settings_file
from tools.harness.worker import Handlers, StopReason, WorkerError, WorkerSpec
from tools.harness.workspace import Workspace, git

TEST_TIMEOUT = 60
REPO = Path(__file__).resolve().parent.parent
AGENT = Path(__file__).with_name("fake_acp_agent.py")
IMAGE = "botbattery-worker"
QUICK = Timings(start=10, cancel_grace=0.3, close_wait=1, cancel_poll=0.02)
FAKE = r'''#!@PYTHON@
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
with open(os.path.join(here, "log"), "a") as log:
    log.write(json.dumps({"args": args, "env": sorted(os.environ)}) + "\n")
with open(os.path.join(here, "mode")) as source:
    mode = source.read()
if mode == "hang":
    time.sleep(20)
if args[0] == "run":
    if mode == "no-agent":
        sys.exit("cannot run")
    os.execv("@PYTHON@", ["python", "@AGENT@"])
if mode == "broken":
    sys.exit("Cannot connect to the Docker daemon")
if args[0] == "ps" and mode in ("found", "going"):
    print("abc")
    if mode == "going":
        open(os.path.join(here, "mode"), "w").write("")
if args[0] == "rm" and mode != "found":
    sys.exit("removal of container abc is already in progress")
'''


def stop_test(signum, frame):
    raise AssertionError(f"the test took over {TEST_TIMEOUT} s")


def handlers(submitted=None):
    return Handlers(
        lambda name, tool_input: False,
        lambda arguments: (submitted if submitted is not None else []).append(arguments)
        or {"accepted": True},
        lambda kind, data: None,
        lambda: False,
    )


def spec(clone, cwd=None, run_id="run-1"):
    return WorkerSpec(run_id, clone, cwd or str(clone), "m",
                      Limits(minutes=1, turns=1, tokens=1))


class Base(unittest.TestCase):
    def setUp(self):
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, stop_test))
        self.addCleanup(signal.alarm, 0)
        signal.alarm(TEST_TIMEOUT)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.volume = self.root / "volume"
        self.clone = self.volume / "repo" / ".botbattery" / "clones" / "run-1"
        (self.clone / ".git").mkdir(parents=True)
        self.mountinfo = self.root / "mountinfo"
        self.mount("/var/lib/docker/volumes/botbattery/_data")

    def mount(self, source):
        self.mountinfo.write_text(
            "1 0 0:1 / / rw - overlay overlay rw\n"
            f"2 1 252:1 {source} {self.volume} rw,relatime master:1 - ext4 /dev/x rw\n"
        )


class CommandTests(Base):
    def command(self, **kwargs):
        kwargs.setdefault("run_id", "run-1")
        kwargs.setdefault("clone", self.clone)
        kwargs.setdefault("image", "img")
        kwargs.setdefault("agent_command", ["agent", "--x"])
        return worker_command(seconds=60, mountinfo=self.mountinfo, **kwargs)

    def test_the_exact_docker_run_arguments(self):
        self.assertEqual(self.command(token_file=Path("/secret/token")), [
            "docker", "run", "--rm", "--init", "--interactive",
            "--name", "botbattery-worker-run-1",
            "--label", "botbattery.run=1", "--label", "botbattery.run-id=run-1",
            "--user", "1000:1000", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--memory", "2g", "--memory-swap", "2g",
            "--pids-limit", "512", "--cpus", "2", "--read-only",
            "--log-driver", "none",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
            "--tmpfs", "/home/worker:rw,nosuid,nodev,size=256m,mode=0700,uid=1000,gid=1000",
            "--mount",
            "type=volume,src=botbattery,dst=/work,volume-subpath=repo/.botbattery/clones/run-1",
            "--workdir", "/work",
            "--env", "CLAUDE_CONFIG_DIR=/work/.git/botbattery-claude",
            "--env-file", "/secret/token",
            "img", "timeout", "--signal=KILL", "60", "agent", "--x",
        ])
        self.assertNotIn("--env-file", self.command())

    def test_bad_names_are_refused(self):
        for bad in ({"run_id": "a b"}, {"run_id": ""}, {"image": "--privileged"},
                    {"volume": "/"}, {"agent_command": []},
                    {"token_file": Path("relative")}):
            with self.subTest(bad), self.assertRaises(DockerError):
                self.command(**bad)

    def test_a_subpath_of_the_volume_that_is_mounted_here(self):
        self.mount("/var/lib/docker/volumes/botbattery/_data/sub\\040dir")
        self.assertEqual(volume_subpath(self.clone, mountinfo=self.mountinfo),
                         "sub dir/repo/.botbattery/clones/run-1")

    def test_refused_clone_paths(self):
        clones = self.clone.parent
        (clones / "link").symlink_to(self.clone)
        for name in ("a,b", 'a"b', "a'b", "a\nb"):
            (clones / name).mkdir()
        elsewhere = self.volume / "clones" / "run-1"
        elsewhere.mkdir(parents=True)
        (self.volume / "other").symlink_to(self.volume / "repo")
        behind = self.volume / "other" / ".botbattery" / "clones" / "run-1"
        refused = [clones / "link", clones / "a,b", clones / 'a"b', clones / "a'b",
                   clones / "a\nb", clones / "none", elsewhere, behind, clones,
                   self.clone / "..", Path(".botbattery/clones/run-1")]
        for clone in refused:
            with self.subTest(str(clone)), self.assertRaises(DockerError):
                volume_subpath(clone, mountinfo=self.mountinfo)

    def test_a_clone_outside_the_volume_is_refused(self):
        for source in ("/var/lib/docker/volumes/other/_data", "/home/me"):
            self.mount(source)
            with self.subTest(source), self.assertRaisesRegex(DockerError, "not in the volume"):
                volume_subpath(self.clone, mountinfo=self.mountinfo)


class FakeCase(Base):
    def setUp(self):
        super().setUp()
        self.docker = self.root / "docker"
        self.docker.write_text(
            FAKE.replace("@PYTHON@", sys.executable).replace("@AGENT@", str(AGENT))
        )
        self.docker.chmod(0o755)
        self.mode("")

    def mode(self, mode):
        (self.root / "mode").write_text(mode)

    def log(self):
        path = self.root / "log"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def commands(self):
        return [entry["args"][0] for entry in self.log()]

    def options(self):
        return {"docker": str(self.docker), "mountinfo": self.mountinfo, "timings": QUICK}


class StopTests(FakeCase):
    def test_removes_by_both_labels(self):
        self.mode("found")
        stop("run-1", docker=str(self.docker))
        self.assertEqual([entry["args"] for entry in self.log()], [
            ["ps", "--all", "--quiet", "--filter", "label=botbattery.run=1",
             "--filter", "label=botbattery.run-id=run-1"],
            ["rm", "--force", "abc"],
        ])

    def test_a_container_that_is_already_going(self):
        self.mode("going")
        stop("run-1", docker=str(self.docker))
        self.assertEqual(self.commands(), ["ps", "rm", "ps"])

    def test_a_daemon_that_does_not_answer(self):
        self.mode("hang")
        with mock.patch.object(module, "_DOCKER_TIMEOUT", 0.3), \
                self.assertRaisesRegex(DockerError, "could not be run"):
            stop("run-1", docker=str(self.docker))


class ContainerWorkerTests(FakeCase):
    def worker(self, **kwargs):
        return ContainerWorker("img", ["agent"], log_folder=self.root / "logs",
                               **self.options(), **kwargs)

    def settings(self):
        return self.clone / ".git" / "botbattery-claude" / "settings.json"

    def test_a_turn_and_the_removal_of_the_container(self):
        session = self.worker().start(spec(self.clone), handlers())
        self.addCleanup(session.close)
        result = session.prompt('[{"text": "hi"}]', seconds=10, turns=5)
        self.assertEqual((result.stop_reason, result.text), (StopReason.FINISHED, "hi"))
        self.mode("found")
        session.close()
        session.close()
        self.assertEqual(self.commands(), ["image", "run", "ps", "rm"])
        for entry in self.log():
            self.assertEqual(set(entry["env"]) - {"LC_CTYPE"}, {"PATH", "DOCKER_CONFIG"})
        self.assertEqual(json.loads(self.settings().read_text()), worker_settings_file())
        self.assertTrue((self.root / "logs" / "run-1.stderr.log").exists())

    def test_a_failed_start_removes_the_container(self):
        self.mode("no-agent")
        with self.assertRaises(WorkerError):
            self.worker().start(spec(self.clone), handlers())
        self.assertEqual(self.commands(), ["image", "run", "ps"])

    def test_a_missing_image_is_not_run(self):
        self.mode("broken")
        with self.assertRaises(WorkerError):
            self.worker().start(spec(self.clone), handlers())
        self.assertEqual(self.commands(), ["image"])

    def test_planted_links_are_not_written_through(self):
        outside = self.root / "outside"
        outside.write_text("keep")
        self.settings().parent.mkdir()
        self.settings().symlink_to(outside)
        self.worker().start(spec(self.clone), handlers()).close()
        self.assertEqual(outside.read_text(), "keep")
        self.assertFalse(self.settings().is_symlink())

        shutil.rmtree(self.settings().parent)
        target = self.root / "folder"
        target.mkdir()
        self.settings().parent.symlink_to(target)
        with self.assertRaisesRegex(WorkerError, "settings"):
            self.worker().start(spec(self.clone), handlers())
        self.assertEqual(list(target.iterdir()), [])


class ClaudeWorkerTests(FakeCase):
    def setUp(self):
        super().setUp()
        self.token = self.root / "token"
        self.token.write_text("CLAUDE_CODE_OAUTH_TOKEN=made-up-value\n")
        self.token.chmod(0o600)

    def worker(self, risk=module.TOKEN_RISK):
        return ClaudeContainerWorker(
            "img", accept_token_risk=risk, token_file=self.token, **self.options()
        )

    def test_refused_before_the_token_file_is_opened(self):
        for risk in (None, "yes", module.TOKEN_RISK + " "):
            with self.subTest(risk), mock.patch.object(module.os, "open") as opened:
                with self.assertRaisesRegex(WorkerError, "accepted risk"):
                    self.worker(risk).start(spec(self.clone), handlers())
                opened.assert_not_called()
        self.assertFalse((self.root / "log").exists())

    def test_the_token_goes_in_by_file_only(self):
        session = self.worker().start(spec(self.clone), handlers())
        self.addCleanup(session.close)
        result = session.prompt('[{"text": "is made-up-value"}]', seconds=10, turns=5)
        self.assertEqual(result.text, "is [redacted]")
        [run] = [entry["args"] for entry in self.log() if entry["args"][0] == "run"]
        self.assertEqual(run[run.index("--env-file") + 1], str(self.token))
        self.assertEqual(run[-1], "claude-agent-acp")
        self.assertNotIn("made-up-value", " ".join(run))
        self.assertEqual(self.worker().secrets(), ["made-up-value"])

    def test_unusable_token_files(self):
        def refused():
            with self.assertRaises(WorkerError) as caught:
                self.worker().start(spec(self.clone), handlers())
            self.assertNotIn("made-up-value", str(caught.exception))

        self.token.chmod(0o640)
        refused()
        self.token.chmod(0o600)
        with mock.patch.object(module.os, "getuid", return_value=os.getuid() + 1):
            refused()
        self.token.write_text("OTHER=made-up-value\n")
        refused()
        self.token.write_text("CLAUDE_CODE_OAUTH_TOKEN=made-up-value\nMORE=1\n")
        refused()
        real = self.token.rename(self.root / "real")
        self.token.symlink_to(real)
        refused()
        self.token.unlink()
        self.token.mkdir(mode=0o600)
        refused()


def docker_ready():
    if os.environ.get("BOTBATTERY_DOCKER_TESTS") != "1":
        return False
    return subprocess.run(
        ["docker", "image", "inspect", IMAGE], capture_output=True, timeout=30
    ).returncode == 0


@unittest.skipUnless(docker_ready(), "needs BOTBATTERY_DOCKER_TESTS=1 and the image")
class DockerTests(unittest.TestCase):
    def test_a_full_turn_in_a_real_container(self):
        run_id = f"test-{uuid.uuid4().hex[:12]}"
        data = REPO / ".botbattery"
        for name in ("clones", "judges"):
            if not (data / name).exists():
                self.addCleanup(self.remove_empty, data / name)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name) / "repo"
        repo.mkdir()
        (repo / "a.txt").write_text("a\n")
        git(repo, "init", "--quiet", "--initial-branch=main")
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "--quiet", "-m", "c")
        head = git(repo, "rev-parse", "HEAD").decode().strip()
        work = Workspace.create(repo, data, run_id, head)
        self.addCleanup(lambda: (work.mark_saved(), work.remove()))
        self.addCleanup(stop, run_id)

        submitted = []
        worker = ContainerWorker(IMAGE, ["python3", "-c", AGENT.read_text()])
        session = worker.start(spec(work.clone, "/work", run_id), handlers(submitted))
        self.addCleanup(session.close)
        result = session.prompt(
            json.dumps([{"write": "new.txt", "content": "made"}, {"submit": {"n": 1}},
                        {"env": True}]),
            seconds=30, turns=10,
        )
        self.assertEqual(result.stop_reason, StopReason.FINISHED)
        self.assertEqual(submitted, [{"n": 1}])
        names = json.loads(result.text)[-1]
        self.assertIn("CLAUDE_CONFIG_DIR", names)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", names)
        self.assertEqual(work.changed_files(work.tree()), ["new.txt"])
        session.close()
        left = module.run_docker(
            "docker", "ps", "--all", "--quiet", "--filter", f"label=botbattery.run-id={run_id}"
        )
        self.assertEqual(left, "")

    def remove_empty(self, folder):
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()


if __name__ == "__main__":
    unittest.main()
