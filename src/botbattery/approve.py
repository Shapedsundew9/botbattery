"""What a finished phase would bring into the user's branch, as text the user reads.

The user decides about a merge with this text, so nothing may be missing or hidden in it:
no configuration and no `.gitattributes` file may change what Git shows, and nothing is cut.
Also here: what `approve` must know about the user's repository before it asks and merges.
"""

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from botbattery.contract import matching
from botbattery.project import load_project
from botbattery.review import visible
from botbattery.store import Phase, PhaseState, Store
from botbattery.workspace import GIT_TIMEOUT, current_branch, git

MAX_PATHS = 500  # in one call of Git

# For the list of names and for the diff: both must see the same changes.
_COMPARE = ("--no-renames", "--ignore-submodules=none")
_PATCH = (*_COMPARE, "--no-ext-diff", "--no-textconv", "--no-color", "--text")


class ApproveError(Exception):
    """A phase cannot be shown or approved as asked."""


def finished_phase(store: Store, phase_id: str) -> Phase:
    """Return the phase. Raises UnknownPhase, or ApproveError if it is not accepted."""
    phase = store.phase(phase_id)
    if phase.state != PhaseState.ACCEPTED:
        raise ApproveError(f"phase {phase.id} is not finished: its state is {phase.state}")
    return phase


def describe(repo: Path, phase: Phase) -> str:
    """Return the commits and the whole diff of the phase, the changed tests first.

    It reads the stored commits, never the branch, which may have moved.
    """
    base, commit = phase.base_commit, phase.commit_id
    patterns = load_project(repo, base).tests
    changes = _changes(repo, base, commit)
    tests = set(matching(patterns, [path for _, path in changes]))
    changed_tests = [change for change in changes if change[1] in tests]
    others = [change for change in changes if change[1] not in tests]
    lines = [
        f"Phase {phase.id}: {_one_line(phase.title)}",
        f"Commit {commit} on {phase.branch}",
        f"Base {base}",
        "Commits:",
        *(f"  {_one_line(line)}" for line in _commits(repo, base, commit)),
        "Changed tests:",
        *_listed(changed_tests),
        "Other changed files:",
        *_listed(others),
    ]
    diffs = (
        _diff(repo, base, commit, [path for _, path in group])
        for group in (changed_tests, others)
    )
    # A line of the diff ends with "\n" alone: `visible` keeps it and escapes "\r".
    return visible("".join(f"{line}\n" for line in lines) + "".join(diffs))


def checked_out_branch(repo: Path) -> str:
    """Return the name of the branch that `HEAD` is on. Raises ApproveError if on none."""
    branch = current_branch(repo)
    if branch is None:
        raise ApproveError("HEAD is detached: check out the branch to merge into")
    return branch


def is_merged(repo: Path, commit: str) -> bool:
    """Say if ``commit`` is in the history of `HEAD`."""
    return not git(repo, "rev-list", "--max-count=1", commit, "^HEAD", "--")


def user_identity(repo: Path) -> dict[str, str]:
    """Return the variables that make a commit the user's. Raises ApproveError without them.

    Name and email are read as the user's own Git sees them, global configuration included.
    """
    values = {key: _user_config(repo, key) for key in ("user.name", "user.email")}
    if missing := [key for key, value in values.items() if not value.strip()]:
        commands = " and ".join(f'git config --global {key} "..."' for key in missing)
        raise ApproveError(
            f"Git has no {' and no '.join(missing)} for the merge commit: set with {commands}"
        )
    return {
        f"GIT_{role}_{field}": values[f"user.{field.lower()}"]
        for role in ("AUTHOR", "COMMITTER")
        for field in ("NAME", "EMAIL")
    }


def merge_message(phase: Phase) -> str:
    """Return the message of the commit that merges the phase."""
    return f"Merge phase {phase.id}: {_one_line(phase.title)}"


def _user_config(repo: Path, key: str) -> str:
    """Return the value of ``key``, or "" if it is not set."""
    env = {
        name: value for name, value in os.environ.items()
        if not name.startswith("GIT_") and name != "BOTBATTERY_WORKER_TOKEN"
    }
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), "config", "--get", key],
            env=env, capture_output=True, check=False, timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise ApproveError(f"git config --get {key} took over {GIT_TIMEOUT} s") from error
    if done.returncode == 1:  # not set
        return ""
    if done.returncode:
        message = done.stderr.decode(errors="replace").strip()
        raise ApproveError(f"git config --get {key} failed: {message}")
    return os.fsdecode(done.stdout).removesuffix("\n")


def _decode(data: bytes) -> str:
    return data.decode(errors="backslashreplace")


def _one_line(text: str) -> str:
    return visible(text.replace("\n", "\\n"))


def _commits(repo: Path, base: str, commit: str) -> list[str]:
    """Return the short ID and subject of each commit, oldest first."""
    out = git(repo, "rev-list", "--reverse", "--topo-order", "--no-commit-header",
              "--format=%h %s", f"{base}..{commit}", "--")
    # Not `splitlines`: a subject may hold other characters that end a line.
    return [_decode(line) for line in out.split(b"\n")[:-1]]


def _changes(repo: Path, base: str, commit: str) -> list[tuple[str, str]]:
    """Return the letter and the path of each change."""
    out = git(repo, "diff-tree", "-r", "-z", "--name-status", *_COMPARE, base, commit, "--")
    fields = out.split(b"\0")[:-1]
    return [
        (_decode(letter), os.fsdecode(path))
        for letter, path in zip(fields[::2], fields[1::2], strict=True)
    ]


def _listed(changes: list[tuple[str, str]]) -> list[str]:
    return [f"  {letter} {_one_line(path)}" for letter, path in changes] or ["  none"]


def _diff(repo: Path, base: str, commit: str, paths: Sequence[str]) -> str:
    """Return the diff of these paths. Without paths Git is not called: it would show all."""
    return "".join(
        _decode(git(repo, "--literal-pathspecs", "diff-tree", "-r", "-p", *_PATCH,
                    base, commit, "--", *paths[start:start + MAX_PATHS]))
        for start in range(0, len(paths), MAX_PATHS)
    )
