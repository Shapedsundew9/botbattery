"""Tests for botbattery.adapters.script, with a fake Docker client that runs the script.

The class at the end uses real Docker and runs only with BOTBATTERY_DOCKER_TESTS=1.
"""

import json
import os
import sys
import tempfile
import time
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock

from botbattery.adapters.script import ScriptWorker
from botbattery.containers import run_docker, stop
from botbattery.contract import Limits
from botbattery.worker import Handlers, StopReason, TurnResult, WorkerError, WorkerSpec
from botbattery.workspace import Workspace, git
from tests.test_harness_containers import IMAGE, REPO, Base, docker_ready

IMAGE_ID = "sha256:" + "a" * 64
INPUT = '{"version": 1, "task": "t", "prompt": "é\\n"}'
FAKE = r'''#!@PYTHON@
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
container = os.path.join(here, "container")
with open(os.path.join(here, "log"), "a") as log:
    log.write(json.dumps(args) + "\n")
def mode(name):
    return os.path.exists(os.path.join(here, name))
if args[0] == "image":
    if mode("no-image"):
        sys.exit("No such image")
    print("@ID@")
elif args[0] == "ps":
    if os.path.exists(container):
        print("abc")
elif args[0] == "rm":
    if mode("stuck"):
        sys.exit("cannot remove")
    os.unlink(container)
elif args[0] == "run":
    open(container, "w").close()
    with open(os.path.join(here, "pid"), "w") as out:
        out.write(str(os.getpid()))
    if mode("no-start"):
        sys.stderr.write("docker: no such mount\n")
        sys.exit(125)
    if mode("warning"):
        sys.stderr.write("WARNING: from Docker\n")
        sys.stderr.flush()
    start = args.index("sh")
    command = args[start:]
    command[-1] = command[-1].replace("/work", os.environ.get("PWD_OF_CLONE", "@CLONE@"), 1)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.chdir("@CLONE@")
    os.execvp("sh", command)
'''


class ScriptCase(Base):
    def setUp(self):
        super().setUp()
        self.fake = self.root / "fake"
        self.fake.mkdir()
        client = self.fake / "docker"
        client.write_text(
            FAKE.replace("@PYTHON@", sys.executable).replace("@ID@", IMAGE_ID)
            .replace("@CLONE@", str(self.clone))
        )
        client.chmod(0o755)
        self.docker = str(client)
        self.logs = self.root / "logs"
        self.temp = self.root / "temp"
        self.temp.mkdir()
        patch = mock.patch.object(tempfile, "tempdir", str(self.temp))
        patch.start()
        self.addCleanup(patch.stop)
        self.submitted, self.cancel = [], lambda: False
        self.answer = {"accepted": True}
        self.at_submit = []

    def mode(self, name):
        (self.fake / name).touch()

    def submit(self, arguments):
        self.submitted.append(arguments)
        self.at_submit.append(((self.fake / "container").exists(), self.alive()))
        return self.answer

    def alive(self):
        try:
            os.kill(int((self.fake / "pid").read_text()), 0)
        except ProcessLookupError:
            return False
        return True

    def start(self, source="", script="tools/measure.py"):
        (self.clone / "tools").mkdir(exist_ok=True)
        (self.clone / "tools" / "measure.py").write_text(source)
        worker = ScriptWorker(
            "img", docker=self.docker, mountinfo=self.mountinfo, log_folder=self.logs
        )
        spec = WorkerSpec(
            "run-1", self.clone, "/work", "", Limits(minutes=1, turns=1, tokens=1),
            idle_seconds=30, script=script,
        )
        handlers = Handlers(
            lambda name, tool_input: False, self.submit, lambda kind, data: None,
            lambda: self.cancel(),
        )
        session = worker.start(spec, handlers)
        self.addCleanup(session.close)
        return session

    def run_script(self, source, text=INPUT, seconds=30):
        return self.start(source).prompt(text, seconds=seconds, turns=1)

    def assert_nothing_left(self):
        self.assertFalse((self.fake / "container").exists())
        self.assertFalse(self.alive())
        self.assertEqual(list(self.temp.iterdir()), [])

    def assert_result(self, result, stop_reason, text=""):
        self.assertEqual(result, TurnResult(stop_reason, None, text, turns=1))
        self.assert_nothing_left()

    def assert_failed(self, source, text):
        self.assert_result(self.run_script(source), StopReason.FAILED, text)
        self.assertEqual(self.submitted, [])

    def log(self):
        return (self.logs / "run-1.stderr.log").read_bytes()

    def commands(self):
        return [json.loads(line) for line in (self.fake / "log").read_text().splitlines()]


PRINT = "print('{\"outcome\": \"done\"}')\n"
NOT_OBJECT = "its standard output is not one JSON object"


class ScriptTests(ScriptCase):
    def test_the_whole_docker_run_command(self):
        session = self.start(PRINT)
        self.assertEqual(session.image, IMAGE_ID)
        self.assertEqual([args[0] for args in self.commands()], ["image"])
        session.prompt(INPUT, seconds=30, turns=1)
        (command,) = [args for args in self.commands() if args[0] == "run"]
        self.assertEqual(command, [
            "run", "--rm", "--init", "--interactive",
            "--name", "botbattery-worker-run-1",
            "--label", "botbattery.run=1", "--label", "botbattery.run-id=run-1",
            "--user", "1000:1000", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--memory", "2g", "--memory-swap", "2g",
            "--pids-limit", "512", "--cpus", "2", "--read-only",
            "--log-driver", "none",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
            "--tmpfs", "/home/worker:rw,nosuid,nodev,size=256m,mode=0700,uid=1000,gid=1000",
            "--network", "none",
            "--mount",
            "type=volume,src=botbattery,dst=/work,volume-subpath=repo/.botbattery/clones/run-1",
            "--workdir", "/work",
            "--env", "PYTHONDONTWRITEBYTECODE=1",
            IMAGE_ID, "timeout", "--signal=KILL", "90",
            "sh", "-c", 'echo botbattery-script-started >&2; exec python3 "$1"', "sh",
            "/work/tools/measure.py",
        ])

    def test_the_input_byte_for_byte(self):
        source = "import sys\nopen('got', 'wb').write(sys.stdin.buffer.read())\n" + PRINT
        self.run_script(source)
        self.assertEqual((self.clone / "got").read_bytes(), INPUT.encode())

    def test_accepted_is_submitted_after_the_container_has_ended(self):
        result = self.run_script("print(' \\n{\"outcome\": \"done\"}\\n ')")
        self.assert_result(result, StopReason.FINISHED)
        self.assertEqual(self.submitted, [{"outcome": "done"}])
        self.assertEqual(self.at_submit, [(False, False)])

    def test_refused_with_two_violations(self):
        self.answer = {"accepted": False, "violations": ["one", "two"]}
        self.assert_result(
            self.run_script(PRINT), StopReason.FAILED, "its submission was refused: one; two"
        )

    def test_blocked_is_a_submission_like_any_other(self):
        result = self.run_script("print('{\"outcome\": \"blocked\"}')")
        self.assert_result(result, StopReason.FINISHED)
        self.assertEqual(self.submitted, [{"outcome": "blocked"}])

    def test_exit_code_3_with_a_traceback(self):
        source = "import sys\ntry:\n    1 / 0\nexcept Exception:\n" \
            "    import traceback; traceback.print_exc()\nsys.exit(3)\n"
        result = self.run_script(source)
        self.assertEqual(result.stop_reason, StopReason.FAILED)
        self.assertTrue(result.text.startswith("exit code 3: Traceback"), result.text)
        self.assertTrue(result.text.endswith("ZeroDivisionError: division by zero"))
        self.assert_nothing_left()

    def test_exit_code_3_without_a_word(self):
        self.assert_failed("raise SystemExit(3)", "exit code 3, and nothing on standard error")

    def test_a_valid_submission_and_then_exit_code_1(self):
        self.assert_failed(
            PRINT + "raise SystemExit(1)", "exit code 1, and nothing on standard error"
        )

    def test_nothing_printed(self):
        self.assert_failed("print(' ')", "it printed nothing on standard output")

    def test_a_word_before_the_object(self):
        self.assert_failed("print('ok')\n" + PRINT, NOT_OBJECT)

    def test_two_objects(self):
        self.assert_failed(PRINT + PRINT, NOT_OBJECT)

    def test_a_list(self):
        self.assert_failed("print('[{}]')", NOT_OBJECT)

    def test_very_deep_nesting(self):
        self.assert_failed("print('[' * 100000)", NOT_OBJECT)

    def test_a_number_with_10000_digits(self):
        self.assert_failed("print('{\"n\": ' + '9' * 10000 + '}')", NOT_OBJECT)

    def test_bytes_that_are_not_utf_8(self):
        source = "import sys\nsys.stdout.buffer.write('{}'.encode('utf-16'))"
        self.assert_failed(source, NOT_OBJECT)

    def test_5_mib_on_standard_output(self):
        self.assert_failed(
            "import time\nprint('x' * (5 << 20), flush=True)\ntime.sleep(20)",
            "it printed over 4194304 bytes on standard output",
        )

    def test_5_mib_on_standard_error(self):
        source = "import sys\nsys.stderr.write('x' * (5 << 20) + '\\nthe end\\n')\nsys.exit(1)"
        result = self.run_script(source)
        self.assertTrue(result.text.endswith("x\nthe end"), result.text[-50:])
        self.assertEqual(len(result.text), len("exit code 1: ") + 1000)
        self.assertEqual(self.log(), b"x" * (1 << 20))

    def test_terminal_escapes_on_standard_error(self):
        source = "import sys\nsys.stderr.write('\\x1b[31mred\\x1b[0m\\x07\\n')\nsys.exit(1)"
        self.assert_failed(source, "exit code 1: red")

    def test_5_mib_of_input_to_a_script_that_never_reads(self):
        result = self.start(PRINT).prompt("x" * (5 << 20), seconds=30, turns=1)
        self.assert_result(result, StopReason.FINISHED)

    def test_one_that_hangs(self):
        result = self.run_script("import time\ntime.sleep(20)", seconds=1)
        self.assert_result(result, StopReason.TIME_LIMIT)

    def test_a_cancel(self):
        end = time.monotonic() + 0.5
        self.cancel = lambda: time.monotonic() > end
        result = self.run_script("import time\ntime.sleep(20)")
        self.assert_result(result, StopReason.CANCELLED)
        self.assertEqual(self.submitted, [])

    def test_docker_that_does_not_start_it(self):
        self.mode("no-start")
        with self.assertRaisesRegex(WorkerError, r"exit code 125\): docker: no such mount"):
            self.run_script(PRINT)
        self.assert_nothing_left()
        self.assertEqual(self.submitted, [])

    def test_a_warning_of_docker_before_the_start_line(self):
        self.mode("warning")
        source = "import sys\nsys.stderr.write('mine\\n')\nsys.exit(1)"
        self.assert_failed(source, "exit code 1: mine")
        self.assertEqual(self.log(), b"mine\n")

    def test_a_container_that_cannot_be_removed(self):
        self.mode("stuck")
        session = self.start(PRINT)
        with mock.patch("botbattery.containers._REMOVE_TRIES", 1), \
                self.assertRaisesRegex(WorkerError, "was not removed"):
            session.prompt(INPUT, seconds=30, turns=1)
        self.assertEqual(self.submitted, [])
        (self.fake / "stuck").unlink()

    def test_a_script_that_itself_exits_with_125(self):
        self.assert_failed("raise SystemExit(125)",
                           "exit code 125, and nothing on standard error")

    def test_an_image_that_is_missing(self):
        self.mode("no-image")
        with self.assertRaisesRegex(WorkerError, "No such image"):
            self.start(PRINT)
        self.assertEqual([args[0] for args in self.commands()], ["image"])

    def test_no_script(self):
        with self.assertRaisesRegex(WorkerError, "no script"):
            self.start(script=None)

    def test_a_second_prompt(self):
        session = self.start(PRINT)
        session.prompt(INPUT, seconds=30, turns=1)
        with self.assertRaisesRegex(WorkerError, "only once"):
            session.prompt(INPUT, seconds=30, turns=1)
        self.assertEqual(len(self.submitted), 1)

    def test_close_twice(self):
        session = self.start(PRINT)
        session.prompt(INPUT, seconds=30, turns=1)
        before = self.commands()
        session.close()
        session.close()
        self.assertEqual(self.commands(), before)


@unittest.skipUnless(docker_ready(), "needs BOTBATTERY_DOCKER_TESTS=1 and the image")
class DockerTests(unittest.TestCase):
    def run_script(self, files):
        run_id = f"test-{uuid.uuid4().hex[:12]}"
        data = REPO / ".botbattery"
        for name in ("clones", "judges"):
            if not (data / name).exists():
                self.addCleanup(self.remove_empty, data / name)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name) / "repo"
        repo.mkdir()
        for name, content in files.items():
            (repo / name).write_text(content)
        git(repo, "init", "--quiet", "--initial-branch=main")
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "commit", "--quiet", "-m", "c")
        head = git(repo, "rev-parse", "HEAD").decode().strip()
        work = Workspace.create(repo, data, run_id, head)
        self.addCleanup(lambda: (work.mark_saved(), work.remove()))
        self.addCleanup(stop, run_id)
        submitted = []
        handlers = Handlers(
            lambda name, tool_input: False,
            lambda arguments: submitted.append(arguments) or {"accepted": True},
            lambda kind, data: None, lambda: False,
        )
        spec = WorkerSpec(run_id, work.clone, "/work", "",
                          Limits(minutes=1, turns=1, tokens=1), script="main.py")
        session = ScriptWorker(IMAGE).start(replace(spec, idle_seconds=10), handlers)
        self.addCleanup(session.close)
        result = session.prompt("{}", seconds=30, turns=1)
        self.assertEqual(result.stop_reason, StopReason.FINISHED, result.text)
        left = run_docker(
            "docker", "ps", "--all", "--quiet", "--filter", f"label=botbattery.run-id={run_id}"
        )
        self.assertEqual(left, "")
        return work, submitted[0]

    def remove_empty(self, folder):
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()

    def test_a_script_that_imports_a_neighbour_writes_and_submits(self):
        work, submitted = self.run_script({
            "near.py": "TEXT = 'made'\n",
            "main.py": "import near\nopen('new.txt', 'w').write(near.TEXT)\n"
                       "print('{\"n\": 1}')\n",
        })
        self.assertEqual(submitted, {"n": 1})
        self.assertEqual(work.changed_files(work.tree()), ["new.txt"])

    def test_there_is_no_network(self):
        _, submitted = self.run_script({"main.py": (
            "import json, socket\ntry:\n"
            "    socket.create_connection(('1.1.1.1', 443), 5)\n    found = True\n"
            "except OSError:\n    found = False\nprint(json.dumps({'found': found}))\n"
        )})
        self.assertEqual(submitted, {"found": False})

    def test_there_is_no_credential(self):
        _, submitted = self.run_script({
            "main.py": "import json, os\nprint(json.dumps({'names': sorted(os.environ)}))\n",
        })
        found = [name for name in submitted["names"]
                 if any(word in name for word in ("TOKEN", "KEY", "SECRET", "PASSWORD"))
                 and name != "GPG_KEY"]  # of the Python base image, a public fingerprint
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
