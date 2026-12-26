"""Show the harness with real containers: no model and no token.

Run ``.venv/bin/python scripts/m2_demo.py`` in the dev container. The worker is the fake
ACP agent of the tests in image `botbattery-worker`, and the checks run in the same image.
The fake agent does the steps it is given as its prompt, so each prompt of the harness is
replaced by the next list of steps of the demonstration, a reviewer's by one of its own.

The repository is a temporary one. The data folder has to be in the volume `botbattery`,
so that a worker may mount its clone; the demonstration has a database of its own there,
and removes at the end what it made. Exit code 0: every step went as expected.
"""

import argparse
import contextlib
import json
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from functools import partial
from pathlib import Path

from botbattery import containers
from botbattery.adapters import claude
from botbattery.checks import CheckStatus, ContainerCheckRunner
from botbattery.containers import ContainerWorker, DockerError, run_docker
from botbattery.contract import Check
from botbattery.engine import Built, Engine
from botbattery.quota import Reading
from botbattery.recorder import read_transcript
from botbattery.store import Role, State, Store
from botbattery.workspace import git, resolve_base

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "botbattery-worker"
AGENT = ROOT / "tests" / "fake_acp_agent.py"
BUILD = (
    "docker build --label botbattery.run=1 --tag botbattery-worker - < docker/worker.Dockerfile"
)
WAIT = 60  # seconds for one step that is waited for
MARKER = "about-to-be-killed"

CONTRACT = """version = 1
[limits]
minutes = 5
turns = 20
tokens = 100000
[[checks]]
name = "unit"
command = ["python3", "-m", "unittest", "-v"]
timeout_seconds = 60
"""
FILES = {
    ".harness/contracts/code.toml": CONTRACT,
    ".harness/project.toml": '[models]\ncoder = "fake"\nreviewer = "fake"\n',
    ".gitignore": "__pycache__/\n",
    "calc.py": "def add(a, b):\n    raise NotImplementedError\n",
    "test_calc.py": (
        "import unittest\n\nfrom calc import add\n\n\n"
        "class AddTests(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
    ),
}


def solve(content: str) -> list[dict]:
    """Return the steps of a turn that writes ``calc.py`` and submits it."""
    return [{"write": "calc.py", "content": content}, {"submit": {
        "outcome": "done", "summary": "add two numbers", "files_changed": ["calc.py"],
        "contract_version": 1,
    }}]


RIGHT = solve("def add(a, b):\n    return a + b\n")
WRONG = solve("def add(a, b):\n    return a - b\n")
APPROVE = [{"submit": {"answer": "approve", "findings": []}}]
OBJECT = [{"submit": {"answer": "changes", "findings": [{
    "severity": "should_fix", "file": "calc.py", "line": 1, "text": "add a docstring",
}]}}]
DOCUMENTED = solve('def add(a, b):\n    """Return the sum."""\n    return a + b\n')
# Writes half of the work, says so, and then stays, even when its input has ended.
HANG = [{"write": "calc.py", "content": "# half\n"}, {"tool_call": MARKER}, {"linger": 90}]


class ScriptedSession:
    """A session of a `ContainerWorker` whose prompts are replaced by scripted steps."""

    def __init__(self, session, turns: list[list[dict]], before=lambda: None) -> None:
        self.session, self.turns, self.before, self.number = session, turns, before, 0

    def prompt(self, text: str, **limits):
        """Give the worker the next steps in place of ``text``."""
        steps = self.turns[min(self.number, len(self.turns) - 1)]
        self.number += 1
        self.before()
        return self.session.prompt(json.dumps(steps), **limits)

    def close(self) -> None:
        """Stop the worker."""
        self.session.close()


class ScriptedWorker:
    """The fake agent in a container. ``reviews`` are the turns of reviewers in order."""

    def __init__(self, turns: list[list[dict]], reviews: list[list[dict]]) -> None:
        self.turns, self.reviews = turns, list(reviews)
        self.coder = ""  # the run ID of the coder
        self.seen: list[tuple[int, int]] = []  # containers running during each review
        self.worker = ContainerWorker(IMAGE, ["python3", "-c", AGENT.read_text()])

    def start(self, spec, handlers) -> ScriptedSession:
        """Start the container."""
        session = self.worker.start(spec, handlers)
        if spec.role != Role.REVIEWER:
            self.coder = spec.run_id
            return ScriptedSession(session, self.turns)
        steps = self.reviews.pop(0) if len(self.reviews) > 1 else self.reviews[0]

        def look() -> None:
            running = ("--filter", "status=running")
            self.seen.append((
                len(found_containers(self.coder, *running)),
                len(found_containers(spec.run_id, *running)),
            ))

        return ScriptedSession(session, [steps], look)


def run_harness(plan: dict, worker: ScriptedWorker | None = None) -> State:
    """Do what `botbattery run` does: recover, then run the task of the plan."""
    worker = worker or ScriptedWorker(plan["turns"], [APPROVE])
    with Store.open(Path(plan["database"])) as store:
        engine = Engine(
            store, Path(plan["repo"]), Path(plan["data"]),
            {"claude": Built(
                worker, lambda five_hour, week: Reading("ok", 100, 100), claude.decide
            )},
            partial(ContainerCheckRunner, IMAGE), stop_containers=containers.stop,
            log_parts={"claude": claude.LOG_PARTS},
        )
        engine.recover()
        return engine.run_task(plan["task"])


def expect(condition: bool, what: str) -> None:
    """Stop the demonstration if a step did not go as expected."""
    if not condition:
        raise AssertionError(what)


def found_containers(run_id: str, *more: str) -> list[str]:
    """Return the containers of a run, by their labels."""
    return run_docker(
        "docker", "ps", "--all", "--quiet", "--filter", f"label={containers.LABEL}",
        "--filter", f"label={containers.RUN_LABEL}={run_id}", *more,
    ).split()


def output(repo: Path, *args: str) -> str:
    """Return what Git says, without the final newline."""
    return git(repo, *args).decode().strip()


class Demo:
    """One demonstration: its repository, its database and the runs it has made."""

    def __init__(self, temp: Path, data: Path) -> None:
        self.temp, self.data, self.repo = temp, data, temp / "repo"
        self.database = data / f"demo-{uuid.uuid4().hex[:8]}.db"
        self.runs: list[str] = []
        self.children: list[subprocess.Popen] = []
        self.new_folders = [
            kind for kind in ("clones", "judges", "runs") if not (data / kind).exists()
        ]

    def make_repository(self) -> None:
        """Make the small project with its contract."""
        for name, content in FILES.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        git(self.repo, "init", "--quiet", "--initial-branch=main", "--template=")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=demo", "-c", "user.email=demo@example.invalid",
            "commit", "--quiet", "-m", "base")

    def plan(self, task: str, turns: list[list[dict]]) -> dict:
        """Add the task, if it is new, and return what a harness process needs."""
        with Store.open(self.database) as store:
            store.add_task(
                task, title="Add two numbers", base_commit=resolve_base(self.repo),
                contract="code", prompt="Make add(a, b) return the sum.",
                branch=f"botbattery/{task}", limits={},
            )
        return {
            "database": str(self.database), "repo": str(self.repo), "data": str(self.data),
            "task": task, "turns": turns,
        }

    def runs_of(self, task: str) -> list:
        """Return the coder's runs of a task and note the IDs of all runs for the end."""
        with Store.open_readonly(self.database) as store:
            runs = store.runs(task)
        self.runs += [run.id for run in runs if run.id not in self.runs]
        return [run for run in runs if run.role == Role.CODER]

    def events(self, run_id: str) -> list[dict]:
        """Return the transcript of a run."""
        return list(read_transcript(self.data / "runs" / run_id / "transcript.jsonl"))

    def commit_of(self, task: str) -> str:
        """Return the one commit on the task's branch."""
        commits = output(self.repo, "rev-list", f"main..botbattery/{task}").split()
        expect(len(commits) == 1, f"{len(commits)} commits on botbattery/{task}")
        return commits[0]

    def repaired(self) -> None:
        """A task that is refused first and accepted after its one repair."""
        state = run_harness(self.plan("repair", [WRONG, RIGHT]))
        (run,) = self.runs_of("repair")
        checks = [e["data"]["status"] for e in self.events(run.id) if e["kind"] == "check"]
        expect(state == State.ACCEPTED and run.check_repairs == 1, f"state {state}")
        expect(checks == ["failed", "passed"], f"checks {checks}")
        commit = self.commit_of("repair")
        trailers = output(self.repo, "log", "-1", "--format=%(trailers)", commit)
        expect(f"Botbattery-Run: {run.id}" in trailers, f"trailers {trailers!r}")
        print(f"1. refused, repaired, accepted: botbattery/repair {commit[:12]}; "
              + "; ".join(trailers.splitlines()), flush=True)

    def reviewed(self) -> None:
        """A first reviewer asks for changes, a second one approves."""
        plan = self.plan("review", [RIGHT, DOCUMENTED])
        worker = ScriptedWorker(plan["turns"], [OBJECT, APPROVE])
        state = run_harness(plan, worker)
        (run,) = self.runs_of("review")
        expect(state == State.ACCEPTED and run.review_repairs == 1, f"state {state}")
        expect(worker.seen == [(1, 1), (1, 1)], f"containers during reviews: {worker.seen}")
        left = [c for run_id in self.runs for c in found_containers(run_id)]
        expect(not left, f"containers left: {left}")
        commit = self.commit_of("review")
        print(f"2. reviewed, changed, approved: {commit[:12]}; the coder's container ran "
              "while each reviewer's ran, both are gone", flush=True)

    def start_child(self, plan: dict) -> subprocess.Popen:
        """Start a harness as a process of its own."""
        path = self.temp / "plan.json"
        path.write_text(json.dumps(plan))
        with (self.temp / "child.log").open("ab") as log:
            child = subprocess.Popen(
                [sys.executable, __file__, "--child", str(path)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )
        self.children.append(child)
        return child

    def working(self, child: subprocess.Popen) -> str:
        """Wait until the child's worker is in its turn and return the run's ID."""
        deadline = time.monotonic() + WAIT
        while True:
            expect(child.poll() is None, "the harness ended before it could be killed: "
                   + (self.temp / "child.log").read_text()[-500:])
            expect(time.monotonic() < deadline, "the worker did not reach its turn")
            runs = self.runs_of("killed")
            if runs and MARKER in json.dumps(self.events_if_any(runs[0].id)):
                return runs[0].id
            time.sleep(0.1)

    def events_if_any(self, run_id: str) -> list[dict]:
        """Return the transcript of a run, which may not be there yet."""
        try:
            return self.events(run_id)
        except FileNotFoundError:
            return []

    def killed(self) -> None:
        """SIGKILL a harness while its worker's container runs, then start it again."""
        child = self.start_child(self.plan("killed", [HANG]))
        run_id = self.working(child)
        child.send_signal(signal.SIGKILL)
        expect(child.wait(WAIT) == -signal.SIGKILL, "the harness was not killed")
        with Store.open_readonly(self.database) as store:
            state = store.task("killed").state
        left = found_containers(run_id, "--filter", "status=running")
        expect(state == State.WORKING and len(left) == 1, f"{state}, {len(left)} containers")
        print(f"3. harness killed with SIGKILL: task {state}, its container still runs",
              flush=True)

        again = self.start_child(self.plan("killed", [RIGHT]))
        expect(again.wait(WAIT) == 0, (self.temp / "child.log").read_text()[-500:])
        first, second = self.runs_of("killed")
        with Store.open_readonly(self.database) as store:
            state = store.task("killed").state
        expect(first.id == run_id and state == State.ACCEPTED, f"state {state}")
        expect(not found_containers(run_id), "the leftover container is still there")
        commit = self.commit_of("killed")
        trailed = output(self.repo, "log", "--all", "--format=%H",
                         f"--grep=^Botbattery-Run: {second.id}$")
        expect(trailed == commit, f"commits of the run: {trailed!r}")
        print(f"   started again: leftover container gone, {state}, one commit {commit[:12]}",
              flush=True)

    def no_network(self) -> None:
        """A check that tries to connect must fail."""
        run_id = f"demo-net-{uuid.uuid4().hex[:8]}"
        self.runs.append(run_id)
        connect = "import socket; socket.create_connection(('192.0.2.1', 80), timeout=5)"
        check = Check(name="connect", command=["python3", "-c", connect], timeout_seconds=30)
        empty = self.temp / "empty.tar"
        with tarfile.open(empty, "w"):
            pass
        result = ContainerCheckRunner(IMAGE, run_id).run(check, empty, self.temp / "net.log")
        unreachable = "Network is unreachable" in result.summary
        expect(result.status == CheckStatus.FAILED and unreachable, result.summary[-500:])
        print("4. a check that tries to connect fails: Network is unreachable", flush=True)

    def what_is_left(self) -> None:
        """No container, clone or judge of the demonstration's runs may be left."""
        found = [c for run_id in self.runs for c in found_containers(run_id)]
        clones, judges = (
            [run_id for run_id in self.runs if (self.data / kind / run_id).exists()]
            for kind in ("clones", "judges")
        )
        expect(not (found or clones or judges), f"left: {found}, {clones}, {judges}")
        print(f"5. left of {len(self.runs)} runs: containers by label: none, clones: none, "
              "judges: none", flush=True)

    def clean_up(self) -> None:
        """Remove what the demonstration made, by run ID, and its database."""
        for child in self.children:
            child.kill()
            child.wait()
        if self.database.exists():
            for task in ("repair", "review", "killed"):
                self.runs_of(task)
        for run_id in self.runs:
            try:
                containers.stop(run_id)
            except DockerError as error:
                print(f"not removed: {error}", file=sys.stderr)
            for kind in ("clones", "judges", "runs"):
                folder = self.data / kind / run_id
                if folder.is_dir():
                    shutil.rmtree(folder)
        for suffix in ("", "-wal", "-shm", ".lock"):
            Path(f"{self.database}{suffix}").unlink(missing_ok=True)
        for kind in self.new_folders:
            with contextlib.suppress(OSError):  # not there, or in use by another
                (self.data / kind).rmdir()


def interrupt(signum: int, frame: object) -> None:
    """Treat a signal as Ctrl-C, so that the clean-up runs."""
    raise KeyboardInterrupt


def main() -> int:
    """Run the demonstration.

    Return 0, 1 if a step failed, 2 if it cannot start, 130 if it was interrupted.
    """
    parser = argparse.ArgumentParser(description="Show the harness with real containers.")
    parser.add_argument("--data", type=Path, default=ROOT / ".botbattery",
                        help="data folder, in the volume botbattery")
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        return 0 if run_harness(json.loads(args.child.read_text())) == State.ACCEPTED else 1
    try:
        run_docker("docker", "image", "inspect", "--format", "{{.Id}}", IMAGE)
    except DockerError as error:
        print(f"the image {IMAGE} is missing ({error})\nbuild it with: {BUILD}", file=sys.stderr)
        return 2
    signal.signal(signal.SIGTERM, interrupt)
    try:
        return demonstrate(args.data.resolve())
    except KeyboardInterrupt:
        print("interrupted; cleaned up", file=sys.stderr)
        return 130


def demonstrate(data: Path) -> int:
    """Do all steps in a temporary folder, then clean up. Return 0 or 1."""
    begin = time.monotonic()
    data.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="m2-demo-") as temp:
        demo = Demo(Path(temp), data)
        try:
            demo.make_repository()
            demo.repaired()
            demo.reviewed()
            demo.killed()
            demo.no_network()
            demo.what_is_left()
        except Exception as error:
            print(f"FAILED: {error}", file=sys.stderr)
            return 1
        finally:
            for signum in (signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, signal.SIG_IGN)  # a second one must not stop this
            demo.clean_up()
    print(f"all steps as expected, {time.monotonic() - begin:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
