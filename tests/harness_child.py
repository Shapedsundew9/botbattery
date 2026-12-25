"""The `botbattery` command as a real process, for the gate tests. It uses no Docker or model.

Run as ``python harness_child.py PLAN.json <arguments of botbattery>``. It calls the
command's `main` with these stand-ins:

- the worker is ``fake_acp_agent.py`` as a local process behind the real `AcpSession`. The
  fake agent does the steps it is given as its prompt, so the text of each prompt of the
  harness is noted in a file and replaced by the next list of steps of the plan. A reviewer
  has lists and a file of prompts of its own;
- a check runs as a local process on the exported tree;
- "stop the containers of a run" kills the processes that were started for that run.

The plan has ``turns`` (a list of step lists, the last one repeats), ``prompts`` (the file
for the prompts), ``hold`` and ``reached``, and may have ``reviews`` (the steps of each
reviewer session in turn, the last one repeats; without it every reviewer approves; their
prompts go to ``prompts`` with ``.reviews`` added) and ``readings``, a list of quota
statuses of which the last one repeats; without it every reading is ok.
It may have ``by_task``: step lists as ``turns`` for the coder's session whose first prompt
holds the key. A wrapped hold point is passed ``skip`` times before it holds.
``hold`` names a point at which this process
touches ``reached`` and then waits to be killed; None runs without any such point.
"""

import json
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from botbattery import phase
from botbattery.acp_worker import AcpSession, Timings
from botbattery.checks import CheckResult, CheckStatus
from botbattery.cli import main
from botbattery.containers import DockerError
from botbattery.quota import Reading
from botbattery.store import Role, Store
from botbattery.workspace import Workspace

MARK = "BOTBATTERY_GATE"  # in the environment of every process of one test
RUN_MARK = "BOTBATTERY_GATE_RUN"  # in that of a worker or check, with its run ID
HOLD_SECONDS = 60  # a held process that nobody kills ends by itself
AGENT = Path(__file__).with_name("fake_acp_agent.py")
APPROVE = [{"submit": {"answer": "approve", "findings": []}}]


def marked(mark: str, run_id: str | None = None) -> set[int]:
    """Return the processes that have this test's mark, of one run if it is given."""
    wanted = {f"{MARK}={mark}".encode()}
    if run_id is not None:
        wanted.add(f"{RUN_MARK}={run_id}".encode())
    found = set()
    for folder in Path("/proc").iterdir():
        if folder.name.isdigit():
            try:
                environment = (folder / "environ").read_bytes()
            except OSError:  # another user's, or gone
                continue
            if wanted <= set(environment.split(b"\0")):
                found.add(int(folder.name))
    return found


def _environment(run_id: str) -> dict[str, str]:
    return {"PATH": os.environ["PATH"], MARK: os.environ[MARK], RUN_MARK: run_id}


class _Session:
    def __init__(
        self, session: AcpSession, turns: list, prompts: str, by_task: dict | None = None
    ) -> None:
        self.session, self.turns, self.prompts, self.number = session, turns, prompts, 0
        self.by_task = by_task or {}

    def prompt(self, text, **limits):
        with open(self.prompts, "a") as out:
            out.write(json.dumps(text) + "\n")
        if self.number == 0:
            for key, turns in self.by_task.items():
                if key in text:
                    self.turns = turns
        turns = self.turns
        steps = turns[min(self.number, len(turns) - 1)]
        self.number += 1
        return self.session.prompt(json.dumps(steps), **limits)

    def close(self):
        self.session.close()


class _Worker:
    def __init__(self, plan: dict) -> None:
        self.plan, self.reviewers = plan, 0

    def start(self, spec, handlers):
        session = AcpSession(
            [sys.executable, str(AGENT)], _environment(spec.run_id),
            replace(spec, cwd=str(spec.clone)), handlers,
            timings=Timings(start=30, cancel_grace=1, close_wait=1, cancel_poll=0.05),
        )
        if spec.role != Role.REVIEWER:
            return _Session(
                session, self.plan["turns"], self.plan["prompts"], self.plan.get("by_task")
            )
        reviews = self.plan.get("reviews", [APPROVE])
        steps = reviews[min(self.reviewers, len(reviews) - 1)]
        self.reviewers += 1
        return _Session(session, [steps], f"{self.plan['prompts']}.reviews")


class _Runner:
    def __init__(self, run_id: str) -> None:
        self.run_id = run_id

    def run(self, check, tree_tar, output_path):
        with tempfile.TemporaryDirectory(prefix="gate-check-") as folder:
            with tarfile.open(tree_tar) as tar:
                tar.extractall(folder, filter="data")
            with output_path.open("wb") as out:
                done = subprocess.run(
                    check.command, cwd=folder, env=_environment(self.run_id) | check.env,
                    stdin=subprocess.DEVNULL, stdout=out, stderr=out, check=False,
                    timeout=check.timeout_seconds,
                )
        status = CheckStatus.PASSED if done.returncode == 0 else CheckStatus.FAILED
        output = output_path.read_text(errors="replace")[-2000:]
        summary = f"exit code {done.returncode}\n{output}"
        return CheckResult(check.name, status, done.returncode, 0.0, summary, output_path)


def _stop_processes(run_id: str) -> None:
    deadline = time.monotonic() + 5
    while found := marked(os.environ[MARK], run_id):
        if time.monotonic() > deadline:
            raise DockerError(f"processes of {run_id} do not end: {found}")
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.02)


def _wait_to_be_killed(plan: dict) -> None:
    Path(plan["reached"]).touch()
    time.sleep(HOLD_SECONDS)
    os._exit(99)  # nobody killed us: the test has failed, and nothing may go on


def _add_hold(plan: dict) -> None:
    """Wrap the one method or function at which the plan wants this process held."""
    hold = plan["hold"]
    if hold in (None, "parked"):  # "parked" is held in the sleep of the wait
        return
    owner, name = {
        "preparing": (Workspace, "_make_clone"), "before_commit": (Workspace, "commit"),
        "after_commit": (Workspace, "commit"), "tree_in_checking": (Workspace, "_on_files"),
        "between": (Store, "add_task"), "before_stop": (Store, "phase_transition"),
        "before_branch": (phase, "create_branch"), "after_branch": (phase, "create_branch"),
    }[hold]
    real = getattr(owner, name)
    calls = []

    def held(*args, **kwargs):
        if hold == "tree_in_checking":
            if args[2] == "add":
                calls.append(args)
            due = len(calls) == 2  # the first is the submission's, the second the check's
        elif hold == "before_stop":
            due = args[3] == "waiting_approval"
        else:
            calls.append(args)
            due = len(calls) > plan.get("skip", 0)
        if due and (hold.startswith("before") or hold == "between"):
            _wait_to_be_killed(plan)
        result = real(*args, **kwargs)
        if due and (hold.startswith("after") or hold in ("preparing", "tree_in_checking")):
            if hold != "tree_in_checking" or args[2] == "add":
                _wait_to_be_killed(plan)
        return result

    setattr(owner, name, held)


def _quota(plan: dict):
    """Return a fake reader that gives the statuses of the plan."""
    statuses = list(plan.get("readings", ["ok"]))

    def read(five_hour: float, week: float) -> Reading:
        status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
        return Reading(status, 5 if status == "pause" else 100, 100, reason="scripted")

    return read


def _sleep(plan: dict):
    """Only a parked process sleeps, and only to be killed."""

    def sleep(seconds: float) -> None:
        if plan["hold"] == "parked":
            _wait_to_be_killed(plan)
        os._exit(98)  # a test must not really wait

    return sleep


if __name__ == "__main__":
    PLAN = json.loads(Path(sys.argv[1]).read_text())
    _add_hold(PLAN)
    sys.exit(main(
        sys.argv[2:],
        build_worker=lambda config, project, data: _Worker(PLAN),
        read_quota=_quota(PLAN),
        sleep=_sleep(PLAN),
        build_check_runner=lambda config, run_id: _Runner(run_id),
        stop_containers=_stop_processes,
        config_path=Path(sys.argv[1]).with_name("no-config.toml"),
    ))
